"""Scheduled digest emails: EventBridge Scheduler starts this Lambda.

    event {"kind": "monday" | "friday"}   (template.yaml sets the schedules and the time zone)

For every user on the settings site with that email switched on, it loads their log copy from the
private bucket (logs/<email>.sql), builds the digest with spx_quant.digest and sends it. A marker
at sent/<kind>/<date>/<email> keeps a retried or repeated start from sending twice.
"""
from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

import logdoc
from spx_quant import clock, digest, notify, store

_smtp: dict | None = None


def s3():
    import boto3
    return boto3.client("s3")


def smtp_channel(to: str):
    global _smtp
    if _smtp is None:
        import boto3
        prefix = os.environ.get("SMTP_PARAM", "/stormglass/smtp")
        got = boto3.client("ssm").get_parameters(Names=[f"{prefix}/user", f"{prefix}/password"], WithDecryption=True)
        _smtp = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in got["Parameters"]}
    return notify.EmailChannel(to, {"SPX_QUANT_SMTP_HOST": "smtp.gmail.com", "SPX_QUANT_SMTP_USER": _smtp["user"],
                                    "SPX_QUANT_SMTP_PASSWORD": _smtp["password"]})


def users(kind: str, problems: list | None = None) -> list[dict]:
    """Site rows with this email switched on, plus the pilot while it has no row. A pilot address that cannot be
    read goes into `problems` (the site users still get theirs); without that list it raises."""
    import boto3
    table, out, page = boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"]), [], {}
    while True:
        got = table.scan(ConsistentRead=True, **page)
        out += got["Items"]
        if "LastEvaluatedKey" not in got:
            break
        page = {"ExclusiveStartKey": got["LastEvaluatedKey"]}
    got = sorted(({"email": i["email"], "book": i.get("digest_book", "paper")} for i in out if i.get(f"{kind}_email", True)),
                 key=lambda u: u["email"])
    try:
        pilot = pilot_email()   # the pilot gets the digests before saving settings on the site, as from the runner
    except Exception as e:
        if problems is None:
            raise
        pilot = ""
        problems.append(f"pilot email: {type(e).__name__}: {e}"[:300])
    if pilot and all(pilot != i["email"].lower() for i in out):
        got.append({"email": pilot, "book": "paper", "pilot": True})
    return got


def pilot_email() -> str:
    """'' when no pilot is set. Anything else raises: read as "no pilot", a missing permission left the pilot
    without the December 4 and 7 digests while every run reported success."""
    import boto3
    from botocore.exceptions import ClientError
    try:
        return boto3.client("ssm").get_parameter(Name="/stormglass/pilot/email", WithDecryption=True)["Parameter"]["Value"].strip().lower()
    except ClientError as e:
        if e.response["Error"]["Code"] == "ParameterNotFound":
            return ""
        raise


def exists(key: str) -> bool:
    from botocore.exceptions import ClientError
    try:
        s3().head_object(Bucket=os.environ["LOG_BUCKET"], Key=key)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def send_one(kind: str, day: str, email: str, book: str, channel=smtp_channel) -> str:
    marker = f"sent/{kind}/{day}/{email}"
    if exists(marker):
        return "already_sent"
    if not exists(f"logs/{email}.sql"):
        return "no_log"
    with tempfile.TemporaryDirectory() as tmp:
        src, db = Path(tmp) / "log.sql", Path(tmp) / "log.db"
        s3().download_file(os.environ["LOG_BUCKET"], f"logs/{email}.sql", str(src))
        logdoc.load(str(src), str(db))
        conn = store.connect(db)
        os.environ["STORMGLASS_USER"] = email   # the buttons open the site as this user (spx_quant/actions.py)
        try:
            message = digest.build(kind, conn, date.fromisoformat(day), book)
        finally:
            os.environ.pop("STORMGLASS_USER", None)
            conn.close()
    channel(email).send(*message)
    s3().put_object(Bucket=os.environ["LOG_BUCKET"], Key=marker, Body=b"")
    return "sent"


def action_key() -> str:
    """The key that signs the site buttons; without it they fall back to writing an email."""
    import boto3
    return boto3.client("ssm").get_parameter(Name=os.environ.get("ACTION_PARAM", "/stormglass/actions/key"),
                                             WithDecryption=True)["Parameter"]["Value"]


def handler(event, context, channel=smtp_channel):
    kind = (event or {}).get("kind", "monday")
    if kind not in digest.KINDS:
        return {"kind": kind, "error": "not built by this engine version"}
    day = (event or {}).get("day") or clock.market_date(clock.now_utc()).isoformat()
    out = {"kind": kind, "date": day, "sent": 0, "already_sent": 0, "no_log": 0, "failed": []}
    if "STORMGLASS_ACTION_KEY" not in os.environ:
        try:
            os.environ["STORMGLASS_ACTION_KEY"] = action_key()
        except Exception as e:
            out["failed"].append(f"button key: {type(e).__name__}: {e}"[:300])
    for u in users(kind, out["failed"]):
        try:
            got = send_one(kind, day, u["email"], u["book"], channel)
            out[got] += 1
            if got == "no_log" and u.get("pilot"):
                out["failed"].append(f"{u['email']}: no log at logs/{u['email']}.sql")
        except Exception as e:   # one user's failure never stops the others
            out["failed"].append(f"{u['email']}: {type(e).__name__}: {e}"[:300])
    if not (out["sent"] or out["already_sent"]):
        print("nobody was sent this digest: no site row has it switched on with a log, and no pilot address is set")
    print(out)
    if out["failed"]:
        raise RuntimeError(f"{len(out['failed'])} digest sends failed: {out['failed']}")
    return out
