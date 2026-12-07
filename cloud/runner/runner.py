"""Scans, marks and emails on AWS: EventBridge Scheduler starts this Lambda (replaces the GitHub Actions runner).

    event {"mode": "10:30" | "13:25" | "check" | "report" | "probe"}      (template.yaml sets the schedules)

Users: every site user who saved settings (DynamoDB row, log at logs/<email>.sql), the pilot from Parameter
Store if the pilot has no row yet, and the autonomous account (logs/auto.sql, $250,000 Reg-T, no email), a
shadow trader that takes every new proposal and closes on the exit signal (autopilot.py).

  10:30   scan each user (skips a slot already logged today), autopilot, take-profit check
  13:25   replies, take-profit check and close-out, scan, mark, broker marks, autopilot, daily paper-book email
  check   take-profit check for every user with taken positions (every 30 minutes, 6:30 to 13:15 PT)
  report  weekly report email (Fridays)
  actions answers tapped on the site (email buttons, spx_quant/actions.py); the site starts this right after a tap
  samples test emails to the pilot, subjects marked [TEST]: the morning proposal and the end-of-day scan with the
          take-profit question from the recorded Sep 28 session; the Monday outlook, the Friday close, the daily
          P/L and the weekly report from a copy of the real log; nothing is saved
  probe   feed check only: no logs, no email

A lock object (lock/run, conditional put) keeps two runs off the same logs: a scan waits for it, a check skips.
Every run first records the answers queued under actions/<email>/ (`reply ID TEXT --source site`, the same
path as an email reply) and deletes them once the log is saved. Each log is loaded, worked on in /tmp and
written back; the bucket keeps old versions. With PARALLEL=true
nothing is sent and logs are written under parallel/<date>/<mode>/ instead, for the side-by-side check
against the old runner (compare.py).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import autopilot
import brokermarks
import daily
import logdoc
import replies
from spx_quant import clock, profile as prof, store

ROOT = Path(__file__).resolve().parent
AUTO = "auto"
LOCK, LOCK_TTL, LOCK_WAIT = "lock/run", 900, 600
_s3 = _ssm = None


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def params(prefix: str) -> dict:
    global _ssm
    import boto3
    _ssm = _ssm or boto3.client("ssm")
    got = _ssm.get_parameters_by_path(Path=prefix, WithDecryption=True)["Parameters"]
    return {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in got}


def secrets() -> None:
    """Mail and tastytrade credentials into the environment the engine reads (notify.py, data/tastytrade.py)."""
    mail, tasty, act = params("/stormglass/smtp"), params("/stormglass/tastytrade"), params("/stormglass/actions")
    os.environ.update({"SPX_QUANT_SMTP_HOST": "smtp.gmail.com", "SPX_QUANT_SMTP_PORT": "587",
                       "SPX_QUANT_SMTP_USER": mail.get("user", ""), "SPX_QUANT_SMTP_PASSWORD": mail.get("password", ""),
                       "TASTYTRADE_CLIENT_SECRET": tasty.get("client_secret", ""),
                       "TASTYTRADE_REFRESH_TOKEN": tasty.get("refresh_token", ""),
                       "STORMGLASS_ACTION_KEY": act.get("key", ""),
                       "SPX_QUANT_HOME": "/tmp/sg", "TASTYTRADE_CACHE_DIR": "/tmp/tastytrade"})


def site_rows() -> list[dict]:
    import boto3
    table, out, page = boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"]), [], {}
    while True:
        got = table.scan(ConsistentRead=True, **page)
        out += got["Items"]
        if "LastEvaluatedKey" not in got:
            return out
        page = {"ExclusiveStartKey": got["LastEvaluatedKey"]}


def users() -> list[dict]:
    """[{key, profile, email}]: site users with saved settings, the pilot's fallback profile, then the autonomous account."""
    out = []
    for row in site_rows():
        if row.get("net_liq") is None:
            continue
        email, on = row["email"].lower(), row.get("alerts", True)
        try:
            p = prof.validate(float(row["net_liq"]), row.get("margin_type"), float(row.get("bp_cap_pct", prof.DEFAULT_BP_CAP)),
                              float(row["delta_theta_limit"]) if row.get("delta_theta_limit") is not None else None,
                              "email" if on else "none", email if on else "",
                              float(row.get("max_worst_case_pct", prof.DEFAULT_MAX_WORST_CASE)))
        except ValueError as e:
            print(f"{email}: saved settings rejected ({e}); skipped")
            continue
        out.append({"key": email, "profile": p, "email": email if on else None})
    pilot = params("/stormglass/pilot")
    if pilot.get("email") and pilot["email"].lower() not in {u["key"] for u in out}:
        e = pilot["email"].lower()
        out.append({"key": e, "email": e, "profile": prof.validate(float(pilot["net_liq"]), pilot.get("margin", "portfolio"),
                                                                     prof.DEFAULT_BP_CAP, None, "email", e)})
    out.append({"key": AUTO, "email": None, "profile": prof.validate(250000.0, "reg_t", prof.DEFAULT_BP_CAP, None, "none", "")})
    return out


def lock(wait: bool) -> bool:
    from botocore.exceptions import ClientError
    end = time.time() + (LOCK_WAIT if wait else 0)
    while True:
        try:
            s3().put_object(Bucket=os.environ["LOG_BUCKET"], Key=LOCK, Body=str(time.time()).encode(), IfNoneMatch="*")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] not in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise
            held = s3().head_object(Bucket=os.environ["LOG_BUCKET"], Key=LOCK)["LastModified"]
            if (datetime.now(timezone.utc) - held).total_seconds() > LOCK_TTL:
                s3().delete_object(Bucket=os.environ["LOG_BUCKET"], Key=LOCK)
                continue
        if time.time() >= end:
            return False
        time.sleep(10)


def unlock() -> None:
    s3().delete_object(Bucket=os.environ["LOG_BUCKET"], Key=LOCK)


def load(key: str, db: Path) -> str:
    from botocore.exceptions import ClientError
    src = db.with_suffix(".sql")
    try:
        s3().download_file(os.environ["LOG_BUCKET"], f"logs/{key}.sql", str(src))
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey"):
            raise
        return "no log yet: fresh start"
    return logdoc.load(str(src), str(db))


def save(key: str, db: Path, dest: str) -> str:
    out = db.with_suffix(".out.sql")
    counts = logdoc.dump(str(db), str(out))
    s3().upload_file(str(out), os.environ["LOG_BUCKET"], dest)
    return counts


class User:
    def __init__(self, n: int, u: dict, work: Path, parallel: bool):
        self.key, self.email, self.auto, self.lines = u["key"], None if parallel else u["email"], u["key"] == AUTO, []
        self.problems, self.rc = [], 0   # anything here fails the run after the logs are saved, which emails the pilot
        self.db, self.profile = work / f"u{n}.db", work / f"u{n}.json"
        p = u["profile"] if self.email else replace(u["profile"], notify_channel="none", email_to="")
        prof.save(p, self.profile)

    def say(self, text: str) -> None:
        self.lines += [f"[{self.key}] {x}" for x in str(text).strip().splitlines() if x.strip()]

    def sg(self, *args: str) -> str:
        env = {**os.environ, "STORMGLASS_USER": self.key if self.email else ""}   # the email buttons name this user
        r = subprocess.run([sys.executable, "-m", "spx_quant", "--profile", str(self.profile), "--db", str(self.db), *args],
                           cwd=ROOT, capture_output=True, text=True, timeout=600, env=env)
        out, self.rc = (r.stdout + r.stderr).strip(), r.returncode
        self.say(out if not r.returncode else f"{out}\n{args[0]} exited with {r.returncode}")
        if r.returncode and args[0] != "reply":   # a rejected tap is handled where it is read
            self.problems.append(f"{' '.join(args[:3])} exited with {r.returncode}: {out.splitlines()[-1] if out else ''}"[:300])
        return out

    def logged(self, day: str, slot: str) -> bool:
        conn = store.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM scan WHERE market_date=? AND slot=? AND outcome != 'error'",
                                (day, slot)).fetchone()[0] > 0   # a crashed scan is tried again
        finally:
            conn.close()

    def step(self, name: str, fn, *args) -> None:
        try:
            self.say(fn(*args))
        except Exception as e:   # one step's failure never stops the run or the save, but fails it at the end
            self.say(f"{name} failed: {type(e).__name__}: {e}")
            self.problems.append(f"{name}: {type(e).__name__}: {e}"[:300])


def sent_report(u: "User", day: str) -> str:
    conn = store.connect(u.db)
    store.event(conn, clock.now_utc(), "weekly_report", day)
    conn.close()
    return "report emailed"


def queued(key: str) -> list[tuple[str, dict]]:
    got = s3().list_objects_v2(Bucket=os.environ["LOG_BUCKET"], Prefix=f"actions/{key}/").get("Contents", [])
    out = [(o["Key"], json.loads(s3().get_object(Bucket=os.environ["LOG_BUCKET"], Key=o["Key"])["Body"].read())) for o in got]
    return sorted(out, key=lambda x: x[1].get("at", ""))


def run(mode: str, parallel: bool) -> dict:
    now = clock.now_utc()
    day, pt = clock.market_date(now).isoformat(), clock.to_local("PT", now)
    work = Path(tempfile.mkdtemp())
    people = [User(n, u, work, parallel) for n, u in enumerate(users())]
    taps = {u.key: [] if parallel or u.auto else queued(u.key) for u in people}
    if mode == "actions":
        people = [u for u in people if taps[u.key]]
    for u in people:
        u.say(load(u.key, u.db))
        for k, t in taps[u.key]:
            out = u.sg("reply", t["alert_id"], t["text"], "--ref", t["ref"], "--source", "site")
            if u.rc:   # kept under rejected/ so a bad tap is neither lost nor retried every run
                s3().copy_object(Bucket=os.environ["LOG_BUCKET"], Key=f"rejected/{k}", CopySource={"Bucket": os.environ["LOG_BUCKET"], "Key": k})
                u.problems.append(f"site answer {t['text']!r} for {t['alert_id']} rejected: {out.splitlines()[-1] if out else u.rc}"[:300])
    humans = [u for u in people if not u.auto]
    def scan(u):
        u.sg("scan", "--slot", mode, *([] if u.email else ["--no-send"]))
        if u.rc and not u.logged(day, mode):   # one more try a minute later: a feed hiccup should not cost the slot
            time.sleep(60)
            u.sg("scan", "--slot", mode, *([] if u.email else ["--no-send"]))
            if not u.rc:
                u.problems.append(f"the {mode} scan failed once and worked on the second try")
    if mode == "actions":
        pass
    elif mode == "check":
        for u in humans:
            u.sg("tp", "check")
    elif mode == "report":
        for u in humans:
            out, card = work / f"{u.key}-report.txt", work / f"{u.key}-report.html"
            u.sg("report", "--out", str(out), "--html", str(card))
            if u.email and out.exists():
                from spx_quant.notify import EmailChannel
                html = card.read_text(encoding="utf-8") if card.exists() else None
                u.step("report", lambda: EmailChannel(u.email).send(f"[StormGlass] Weekly report, week ending {day}",
                                                                    out.read_text(encoding="utf-8"), html) or sent_report(u, day))
            elif u.email:
                u.problems.append("weekly report: no report file was written")
    else:
        todo = [u for u in people if not u.logged(day, mode)]
        for u in set(people) - set(todo):
            u.say(f"the {mode} scan for {day} is already logged")
        if mode == "13:25":   # replies and a last check first, so the end-of-day alert asks about fresh touches
            for u in humans:
                if u.email:
                    u.step("replies", replies.main, str(u.profile), str(u.db))
                if u in todo:
                    u.sg("tp", "check"), u.sg("tp", "presume")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(scan, todo))
        if mode == "13:25":
            for u in people:
                u.sg("mark")
            for u in humans:
                u.step("broker marks", brokermarks.main, str(u.db))
                u.sg("tp", "check"), u.sg("tp", "presume")
                if u.email:
                    u.step("daily", daily.main, str(u.db), u.email, False)
        else:
            for u in humans:
                u.sg("tp", "check")
        for u in people:
            if u.auto:
                u.step("autopilot", autopilot.main, str(u.profile), str(u.db))
    saved = {}
    for u in people:
        dest = f"parallel/{day}/{mode}/{u.key}.sql" if parallel else f"logs/{u.key}.sql"
        try:
            u.say(save(u.key, u.db, dest))
            saved[u.key] = dest
            for k, _ in taps[u.key]:
                s3().delete_object(Bucket=os.environ["LOG_BUCKET"], Key=k)
        except Exception as e:
            u.say(f"save failed: {type(e).__name__}: {e}")
    lines = [f"engine {os.environ.get('ENGINE_COMMIT', '?')}, mode {mode}, {day} {pt:%H:%M} PT, parallel={parallel}"]
    lines += [x for u in people for x in u.lines]
    if parallel:
        s3().put_object(Bucket=os.environ["LOG_BUCKET"], Key=f"parallel/{day}/{mode}/run.txt", Body="\n".join(lines).encode())
    print("\n".join(lines))
    failed = [u.key for u in people if u.key not in saved]
    problems = [f"{u.key}: {p}" for u in people for p in u.problems] + [f"{k}: log not saved" for k in failed]
    if problems:   # the failure destination (alarm.py) emails these to the pilot
        raise RuntimeError(f"{mode} run on {day}: " + "; ".join(problems))
    return {"mode": mode, "date": day, "users": len(people), "saved": saved}


SESSION = ROOT / "sample-session.json.gz"   # tests/data/cboe-2026-09-28-close.json.gz, copied in by the deploy


def samples() -> dict:
    """Six [TEST] emails, each built by the code that builds the real one."""
    from datetime import timedelta
    from spx_quant import decisions, digest, notify, params as prm, takeprofit as tp
    u = next(x for x in users() if x["email"])
    work = Path(tempfile.mkdtemp())
    real, fake = User(0, u, work, False), User(1, u, work, False)
    os.environ["STORMGLASS_USER"] = real.key   # the buttons in what this process builds name the pilot
    mail, sent = notify.EmailChannel(real.email), []

    def post(subject, text, html):
        mail.send(f"[TEST] {subject}", text, html)
        sent.append(subject)

    # 1. the morning proposal, then 2. the end-of-day scan with the take-profit question on top: the first
    # proposal is accepted and its limit touched before the second scan runs
    replay = ("--replay", str(SESSION), "--no-send")
    fake.sg("scan", "--slot", "13:25", "--now", "2026-09-28T20:25:00+00:00", *replay)
    conn = store.connect(fake.db)
    a = store.rows(conn, "SELECT alert_id, created_ts, subject, text, html FROM alert WHERE kind = 'proposal' ORDER BY id LIMIT 1")[0]
    post(a["subject"], a["text"], a["html"])
    at = clock.parse_utc(a["created_ts"])
    decisions.record(conn, a["alert_id"], "accepted", at, "sample", source="cli", ref="sample")
    lim = tp.limit_price(store.get_alert(conn, a["alert_id"]), decisions.fill_price(conn, a["alert_id"]))
    store.insert(conn, "tp_check", alert_id=a["alert_id"], market_date=clock.market_date(at).isoformat(), ts=at, quote_ts=at,
                 cost=round(lim - 0.10, 2), limit_price=lim, hit=1)
    conn.commit()
    conn.close()
    fake.sg("scan", "--slot", "13:25", "--now", "2026-09-28T20:35:00+00:00", *replay)
    conn = store.connect(fake.db)
    b = store.rows(conn, "SELECT subject, text, html FROM alert ORDER BY id DESC LIMIT 1")[0]
    conn.close()
    post(b["subject"], b["text"], b["html"])

    # 3 to 6. the Monday outlook, the Friday close, the daily P/L and the weekly report, from a copy of the real log
    real.say(load(real.key, real.db))
    conn, today = store.connect(real.db), clock.market_date(clock.now_utc())
    friday = today - timedelta(days=(today.weekday() - 4) % 7)
    messages = [digest.monday(conn, today, "paper"), digest.build("friday", conn, friday, "paper")]
    last = conn.execute("SELECT MAX(market_date) FROM mark").fetchone()[0]
    if last:
        from datetime import date
        messages.append(daily.body(conn, date.fromisoformat(last)))
    messages.append(digest.weekly(conn, prm.load_params(), friday))
    conn.close()
    for m in messages:
        if m:
            post(*m)
    print("\n".join(real.lines + fake.lines + [f"sent: {x}" for x in sent]))
    return {"mode": "samples", "to": real.key, "sent": sent}


def handler(event, context):
    mode = (event or {}).get("mode", "probe")
    secrets()
    if mode == "probe":
        r = subprocess.run([sys.executable, "-m", "spx_quant", "probe"], cwd=ROOT, capture_output=True, text=True, timeout=300)
        print(r.stdout + r.stderr)
        return {"mode": mode, "ok": r.returncode == 0, "output": (r.stdout + r.stderr)[-4000:]}
    if mode == "samples":
        try:
            return samples()
        finally:
            os.environ.pop("STORMGLASS_USER", None)
    if mode not in ("10:30", "13:25", "check", "report", "actions"):
        raise ValueError(f"unknown mode {mode}")
    hm = clock.to_local("PT", clock.now_utc()).strftime("%H:%M")
    if mode == "check" and not ("06:30" <= hm <= "13:15" and clock.trading_day(clock.market_date(clock.now_utc()))):
        return {"mode": mode, "skipped": f"outside market hours ({hm} PT)"}
    parallel = os.environ.get("PARALLEL", "").lower() == "true"
    if not lock(wait=mode != "check"):   # a tap that finds the lock taken waits; the run holding it records it anyway
        print(f"{mode}: another run holds the logs; skipped")
        if mode in ("10:30", "13:25", "report"):
            raise RuntimeError(f"the {mode} run was skipped: another run held the logs for {LOCK_WAIT // 60} minutes")
        return {"mode": mode, "skipped": "locked"}
    try:
        return run(mode, parallel)
    finally:
        unlock()
