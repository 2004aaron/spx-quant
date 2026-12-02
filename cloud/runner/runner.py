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
  samples test emails to the pilot, subjects marked [TEST]: a proposal and a take-profit question from the recorded
          Sep 28 session, the Monday outlook and the Friday close from a copy of the real log; nothing is saved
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
        self.db, self.profile = work / f"u{n}.db", work / f"u{n}.json"
        p = u["profile"] if self.email else replace(u["profile"], notify_channel="none", email_to="")
        prof.save(p, self.profile)

    def say(self, text: str) -> None:
        self.lines += [f"[{self.key}] {x}" for x in str(text).strip().splitlines() if x.strip()]

    def sg(self, *args: str) -> str:
        env = {**os.environ, "STORMGLASS_USER": self.key if self.email else ""}   # the email buttons name this user
        r = subprocess.run([sys.executable, "-m", "spx_quant", "--profile", str(self.profile), "--db", str(self.db), *args],
                           cwd=ROOT, capture_output=True, text=True, timeout=600, env=env)
        out = (r.stdout + r.stderr).strip()
        self.say(out if not r.returncode else f"{out}\n{args[0]} exited with {r.returncode}")
        return out

    def logged(self, day: str, slot: str) -> bool:
        conn = store.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM scan WHERE market_date=? AND slot=?", (day, slot)).fetchone()[0] > 0
        finally:
            conn.close()

    def step(self, name: str, fn, *args) -> None:
        try:
            self.say(fn(*args))
        except Exception as e:   # one step's failure never stops the run or the save
            self.say(f"{name} failed: {type(e).__name__}: {e}")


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
        for _, t in taps[u.key]:
            u.sg("reply", t["alert_id"], t["text"], "--ref", t["ref"], "--source", "site")
    humans = [u for u in people if not u.auto]
    scan = lambda u: u.sg("scan", "--slot", mode, *([] if u.email else ["--no-send"]))
    if mode == "actions":
        pass
    elif mode == "check":
        for u in humans:
            u.sg("tp", "check")
    elif mode == "report":
        for u in humans:
            out = work / f"{u.key}-report.txt"
            u.sg("report", "--out", str(out))
            if u.email and out.exists():
                from spx_quant.notify import EmailChannel
                u.step("report", lambda: EmailChannel(u.email).send(f"[StormGlass] Weekly report, week ending {day}",
                                                                    out.read_text(encoding="utf-8")) or "report emailed")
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
    if failed:
        raise RuntimeError(f"logs not saved for {failed}")
    return {"mode": mode, "date": day, "users": len(people), "saved": saved}


SESSION = ROOT / "sample-session.json.gz"   # tests/data/cboe-2026-09-28-close.json.gz, copied in by the deploy


def samples() -> dict:
    from datetime import timedelta
    from spx_quant import decisions, digest, notify, takeprofit as tp
    u = next(x for x in users() if x["email"])
    work = Path(tempfile.mkdtemp())
    real, fake = User(0, u, work, False), User(1, u, work, False)
    os.environ["STORMGLASS_USER"] = real.key   # the buttons in what this process builds name the pilot
    mail, sent = notify.EmailChannel(real.email), []
    fake.sg("scan", "--slot", "13:25", "--replay", str(SESSION), "--now", "2026-09-28T20:25:00+00:00", "--no-send")
    conn = store.connect(fake.db)
    a = conn.execute("SELECT alert_id, subject, text, html FROM alert WHERE kind = 'proposal' LIMIT 1").fetchone()
    mail.send(f"[TEST] {a[1]}", a[2], a[3])
    sent.append(a[1])
    now = clock.now_utc()
    decisions.record(conn, a[0], "accepted", now, "sample", source="cli", ref="sample")
    al = store.get_alert(conn, a[0])
    lim = tp.limit_price(al, decisions.fill_price(conn, a[0]))
    hit = now + timedelta(seconds=1)
    store.insert(conn, "tp_check", alert_id=a[0], market_date=clock.market_date(hit).isoformat(), ts=hit, quote_ts=hit,
                 cost=round(lim - 0.10, 2), limit_price=lim, hit=1)
    conn.commit()
    time.sleep(2)
    messages = [digest.eod(conn, clock.market_date(clock.now_utc()), reply_to=os.environ["SPX_QUANT_SMTP_USER"])]
    conn.close()
    real.say(load(real.key, real.db))
    conn, today = store.connect(real.db), clock.market_date(clock.now_utc())
    friday = today - timedelta(days=(today.weekday() - 4) % 7)
    messages += [digest.monday(conn, today, "paper"), digest.build("friday", conn, friday, "paper")]
    conn.close()
    for m in messages:
        if m:
            mail.send(f"[TEST] {m[0]}", m[1], m[2])
            sent.append(m[0])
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
        return {"mode": mode, "skipped": "locked"}
    try:
        return run(mode, parallel)
    finally:
        unlock()
