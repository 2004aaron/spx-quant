"""CLI: python -m spx_quant [--profile P] [--db D] [--params F] <command>

  profile set --net-liq N --margin reg_t|portfolio [--bp-cap 0.08] [--dt-limit N]
              [--notify none|email|discord|gmail] [--email-to ADDR] [--max-worst-case 0.05]
  profile show
  regime                                        VIX term structure -> regime and gate
  scan    [--slot HH:MM] [--no-send] [--replay FILE [--now ISO]]
  mark    [--replay FILE [--now ISO]]           daily marking job
  log     [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--kind K] [--full]
  kr      a1|a2|a3|b1|b2|b3|rc1|rc2|rc3|s1 [--from D] [--to D] [--plant] [--broker CSV]
  notify-test                                   send a test message on the profile's channel
  outbox                                        queued Gmail messages as JSON (the scheduled task sends them)
  delivered ID [--ref MSG_ID | --failed ERROR]  record the result of one Gmail send
  decide ID accepted|declined|modified|closed [--contracts N] [--reason TEXT] [--source S] [--ref R]
  reply ID TEXT [--ref R]                       record a decision from an email reply's text
  show ID                                       one alert with its deliveries, decisions and marks
  report [--end YYYY-MM-DD] [--days 7] [--out FILE]   weekly report (US-11, US-12)
  digest monday|eod [--date D] [--book taken|paper] [--out FILE] [--html FILE] [--send]
                                                Monday outlook, or the end-of-day take-profit check (taken book)
  tp      check|presume|pending                 take-profit GTC watch: log a price check, close unanswered touches
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from . import __version__, clock, decisions, digest, kr, mark, notify, outbox, pipeline, report, store
from . import takeprofit as tp
from . import profile as prof
from .data import cboe, tastytrade
from .params import DEFAULT_PATH as PARAMS_PATH, load_params
from .regime import advisories, classify, gate


def _source(a, params):
    if getattr(a, "replay", None):
        return cboe.ReplaySource(a.replay, clock.parse_utc(a.now) if a.now else None)
    if tastytrade.available():
        return tastytrade.TastytradeSource(params, params.feed["timeout_seconds"])
    return cboe.LiveSource(params.feed["timeout_seconds"])


def _profile(a):
    try:
        p = prof.load(a.profile)
    except prof.ProfileError as e:
        sys.exit(f"profile at {a.profile} is invalid: {e}")
    if p is None:
        sys.exit(f"no profile at {a.profile}; run: python -m spx_quant profile set --net-liq N --margin reg_t|portfolio")
    return p


def _profile_or_none(a):
    try:
        return prof.load(a.profile)
    except prof.ProfileError as e:
        print(f"saved profile at {a.profile} is invalid: {e}")
        return None


def cmd_profile(a, params) -> int:
    if a.action == "show":
        p = _profile_or_none(a)
        print(p if p else "no profile saved; run: python -m spx_quant profile set --net-liq N --margin reg_t|portfolio")
        return 0
    try:
        p = prof.validate(a.net_liq, a.margin, a.bp_cap, a.dt_limit, a.notify, a.email_to, a.max_worst_case,
                          a.book_bp_cap, a.book_worst_case)
    except prof.ProfileError as e:
        prev = _profile_or_none(a)
        print(f"rejected: {e}")
        print(f"previous profile unchanged: {prev}" if prev else "no profile saved")
        return 2
    print(f"saved {prof.save(p, a.profile)}\n{p}")
    return 0


def cmd_regime(a, params) -> int:
    src = _source(a, params)
    curve, stale = cboe.fetch_curve(src, params.feed["stale_after_minutes"])
    r = classify(curve.values, params, asof=curve.asof)
    print(r)
    for s in curve.notes:
        print(f"  note: {s}")
    ok, reasons = gate(r, params)
    print("gate: GO" if ok and not stale else "gate: STAND DOWN\n  " + "\n  ".join(reasons + stale))
    for n in advisories(r, params):
        print(f"  note: {n}")
    return 0


def cmd_probe(a, params) -> int:
    """Fetch and check every configured chain plus the VIX curve; exit 1 if any check fails."""
    src, f, bad = _source(a, params), params.feed, 0
    print(f"source: {src.name}")
    for t in f.get("tickers", ["_SPX"]):
        chain, res = cboe.fetch_chain(src, t, f["stale_after_minutes"], f.get("min_rows", 1))
        print(f"{t}: spot {chain.spot:,.2f}\n{res}" if chain else f"{t}:\n{res}")
        bad += not res.ok
    curve, stale = cboe.fetch_curve(src, f["stale_after_minutes"])
    print("curve: " + "  ".join(f"{k} {v}" for k, v in curve.values.items()))
    for n in curve.notes + stale:
        print(f"  note: {n}")
    if hasattr(src, "computed"):
        from .trend import fetch_text
        for days, name in ((30, "VIX"), (93, "VIX3M")):
            try:
                v, info, _ = src.computed(days)
                print(f"check: {name} by Cboe's method from SPX options {v:.2f}")
                for t in ("near", "far"):
                    print(f"       {t} {info[t]}: vol {info[t + '_vol']}, F {info[t + '_forward']}, K0 {info[t + '_k0']}, "
                          f"strikes {info[t + '_lo']:g}-{info[t + '_hi']:g} ({info[t + '_strikes']} used of "
                          f"{info[t + '_quoted']} quotes, {info[t + '_zero_bids']} zero bids)")
            except Exception as e:
                print(f"check: {name} not computed: {e}")
            try:
                last = fetch_text(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv").strip().splitlines()[-1]
                print(f"       Cboe's published {name}, last close: {last}")
            except Exception as e:
                print(f"       Cboe's published {name} not reachable: {e}")
    return 1 if bad or stale else 0


def cmd_scan(a, params) -> int:
    p = _profile(a)
    conn = store.connect(a.db)
    rec = pipeline.scan(conn, _source(a, params), p, params, a.slot, send=not a.no_send)
    if rec.alert is None:
        print(f"{rec.result.outcome}: {'; '.join(rec.result.reasons)}")
        return 0
    print(rec.alert["text"])
    print(f"\nlogged {rec.alert['alert_id']} to {a.db}; delivery: {rec.delivery or 'not sent (--no-send)'}")
    return 0


def cmd_mark(a, params) -> int:
    conn = store.connect(a.db)
    rows = mark.run(conn, _source(a, params), params)
    for r in rows:
        tail = f"  SETTLED ({r['basis']})" if r["settled"] else (f"  exit signal: {r['exit_signal']}" if r.get("exit_signal") else "")
        pct = f"{r['pnl_pct_credit']:.1%} of credit" if r.get("pnl_pct_credit") is not None else "no credit"
        print(f"{r['alert_id']}  {r['market_date']}  DTE {r['dte']}  P/L ${r['pnl']:,.2f} ({pct}){tail}")
    print(f"{len(rows)} position(s) marked")
    return 0


def cmd_log(a, params) -> int:
    conn = store.connect(a.db)
    start = date.fromisoformat(a.start) if a.start else date(2000, 1, 1)
    end = date.fromisoformat(a.end) if a.end else date(2100, 1, 1)
    rows = store.alerts_between(conn, start, end, a.kind)
    for r in rows:
        if a.full:
            print(r["text"] + "\n" + "-" * 72)
        else:
            print(f"{r['alert_id']}  {clock.fmt(clock.parse_utc(r['created_ts']))}  {r['kind']:<10} {r['subject']}")
    print(f"{len(rows)} alert(s)")
    return 0


def cmd_kr(a, params) -> int:
    conn = store.connect(a.db) if a.which != "a3" else None
    start = date.fromisoformat(a.start) if a.start else None
    end = date.fromisoformat(a.end) if a.end else None
    text, passed = kr.run(a.which, conn, params, start, end, plant=a.plant, broker=a.broker)
    print(text)
    return 0 if passed else 1


def cmd_notify_test(a, params) -> int:
    p = _profile(a)
    try:
        ch = notify.channel_for(p)
        if ch is None and p.notify_channel == "gmail":
            print("gmail: alerts are queued in the log and sent by the scheduled task's Gmail connector; "
                  "see `outbox` and `delivered`")
            return 0
        if ch is None:
            print("profile notify channel is 'none'")
            return 1
        ch.send("[StormGlass] test message", f"Test from spx-quant {__version__} at {clock.fmt(clock.now_utc())}.")
    except Exception as e:
        print(f"failed: {type(e).__name__}: {e}")
        return 1
    print(f"sent via {ch.name}")
    return 0


def cmd_outbox(a, params) -> int:
    print(json.dumps(outbox.pending(store.connect(a.db), params), indent=1))
    return 0


def cmd_delivered(a, params) -> int:
    try:
        r = outbox.record(store.connect(a.db), params, a.alert_id, clock.now_utc(), ref=a.ref, error=a.failed)
    except outbox.OutboxError as e:
        print(f"rejected: {e}")
        return 2
    print(f"{a.alert_id}: {r}")
    return 0


def _decide(a, decision, contracts, reason, source, ref, price=None) -> int:
    try:
        r = decisions.record(store.connect(a.db), a.alert_id, decision, clock.now_utc(), reason or "", contracts, source, ref, price)
    except decisions.DecisionError as e:
        print(f"rejected: {e}")
        return 2
    print(f"{a.alert_id}: {decision} {r}" if r == "recorded" else f"{a.alert_id}: this reply was already recorded")
    return 0


def cmd_decide(a, params) -> int:
    return _decide(a, a.decision, a.contracts, a.reason, a.source, a.ref, a.price)


def cmd_reply(a, params) -> int:
    try:
        r = tp.answer(store.connect(a.db), a.alert_id, a.text, clock.now_utc(), a.ref, a.source)
    except decisions.DecisionError as e:
        print(f"rejected: {e}")
        return 2
    if r is not None:
        print(f"{a.alert_id}: take-profit answer {r}")
        return 0
    parsed = decisions.parse_reply(a.text)
    if parsed is None:
        print("rejected: the reply does not start with accepted, declined, modified, closed, filled or not filled; nothing stored")
        return 2
    return _decide(a, parsed[0], parsed[1], a.text.strip()[:200], a.source, a.ref, decisions.parse_price(a.text))


def cmd_tp(a, params) -> int:
    conn = store.connect(a.db)
    now = clock.now_utc()
    if a.action == "check":
        rows = tp.check(conn, _source(a, params), params)
        for r in rows:
            print(f"{r['alert_id']}  close {r['cost']:.2f}  limit {r['limit_price']:.2f}{'  TOUCHED' if r['hit'] else ''}")
        print(f"{len(rows)} position(s) checked, {sum(r['hit'] for r in rows)} at the take-profit limit")
    elif a.action == "presume":
        closed = tp.presume(conn, now)
        print("\n".join(f"{x}: no answer in {tp.PRESUME_DAYS} trading days, closed at the limit" for x in closed)
              or "no unanswered touches old enough to close")
    else:
        for t in tp.pending(conn, now):
            print(f"{t.aid}  limit {t.limit:.2f}  low {t.low['cost']:.2f} on {t.low['market_date']}  presumed filled {t.presume_on()}")
    return 0


def cmd_show(a, params) -> int:
    conn = store.connect(a.db)
    al = store.get_alert(conn, a.alert_id)
    if al is None:
        print(f"no logged alert with id {a.alert_id!r}")
        return 1
    print(al["text"] + "\n" + "-" * 72)
    for d in store.rows(conn, "SELECT * FROM delivery WHERE alert_id = ? ORDER BY id", (a.alert_id,)):
        when = clock.fmt(clock.parse_utc(d["delivered_ts"] or d["sent_ts"])) if (d["delivered_ts"] or d["sent_ts"]) else ""
        print(f"delivery  {d['channel']:<8} {d['status']:<10} attempt {d['attempt']}  {when}  {d['error'] or ''}".rstrip())
    for f in decisions.history(conn, a.alert_id):
        size = f" x{f['contracts']}" if f["contracts"] else ""
        print(f"decision  {f['decision']}{size}  {clock.fmt(clock.parse_utc(f['received_ts']))}  via {f['source']}  {f['reason'] or ''}".rstrip())
    for m in store.marks_for(conn, a.alert_id):
        print(f"mark      {m['market_date']}  P/L ${m['pnl']:,.2f}{'  SETTLED' if m['settled'] else ''}")
    return 0


def cmd_report(a, params) -> int:
    end = date.fromisoformat(a.end) if a.end else clock.market_date(clock.now_utc())
    conn = store.connect(a.db)
    text = report.weekly(conn, params, end, a.days)
    if a.html:
        Path(a.html).write_text(digest.weekly(conn, params, end, a.days)[2], encoding="utf-8")
        print(f"wrote {a.html}")
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out}")
    else:
        print(text, end="")
    return 0


def cmd_digest(a, params) -> int:
    conn = store.connect(a.db)
    asof = date.fromisoformat(a.date) if a.date else clock.market_date(clock.now_utc())
    message = digest.build(a.which, conn, asof, a.book)
    if message is None:
        print(f"{a.which} digest for {asof.isoformat()}: nothing open or waiting, nothing to send")
        return 0
    for path, body in ((a.out, message[1]), (a.html, message[2])):
        if path:
            Path(path).write_text(body, encoding="utf-8")
            print(f"wrote {path}")
    if a.send:
        status = digest.send(conn, _profile(a), params, a.which, asof, message)
        print(f"{message[0]}\n{a.which} digest for {asof.isoformat()}: {status.replace('_', ' ')}")
        return 0 if status in ("sent", "already_sent") else 1
    if not (a.out or a.html):
        print(message[0] + "\n\n" + message[1], end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="spx_quant", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"spx-quant {__version__}")
    ap.add_argument("--profile", type=Path, default=Path(os.environ.get("SPX_QUANT_PROFILE", prof.DEFAULT_PATH)))
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("SPX_QUANT_DB", store.DEFAULT_PATH)))
    ap.add_argument("--params", type=Path, default=PARAMS_PATH)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("profile")
    p.add_argument("action", choices=["set", "show"])
    p.add_argument("--net-liq", type=float)
    p.add_argument("--margin", choices=prof.MARGIN_TYPES)
    p.add_argument("--bp-cap", type=float, default=0.08)
    p.add_argument("--dt-limit", type=float, default=None,
                   help="delta:theta limit 1:N in SPY deltas (default by tier: 2 under $1M, 7 at $1M+)")
    p.add_argument("--notify", choices=prof.CHANNELS, default="none")
    p.add_argument("--email-to", default="")
    p.add_argument("--max-worst-case", type=float, default=prof.DEFAULT_MAX_WORST_CASE,
                   help="largest stress-test loss allowed per proposal, as a fraction of net liq (default 0.05)")
    p.add_argument("--book-bp-cap", type=float, default=None,
                   help="most buying power the positions taken may hold together, as a fraction of net liq (default 0.5)")
    p.add_argument("--book-worst-case", type=float, default=None,
                   help="most the positions taken may lose together in the stress test, as a fraction of net liq (default 0.3)")
    p.set_defaults(fn=cmd_profile)

    def replayable(q):
        q.add_argument("--replay", help="recorded .json.gz session instead of the live feed")
        q.add_argument("--now", help="ISO time to evaluate a replay at (default: when it was recorded)")

    q = sub.add_parser("regime")
    replayable(q)
    q.set_defaults(fn=cmd_regime)

    q = sub.add_parser("probe")
    replayable(q)
    q.set_defaults(fn=cmd_probe)

    q = sub.add_parser("scan")
    q.add_argument("--slot", help="scheduled slot in Pacific time, e.g. 10:30")
    q.add_argument("--no-send", action="store_true")
    replayable(q)
    q.set_defaults(fn=cmd_scan)

    q = sub.add_parser("mark")
    replayable(q)
    q.set_defaults(fn=cmd_mark)

    q = sub.add_parser("log")
    q.add_argument("--from", dest="start")
    q.add_argument("--to", dest="end")
    q.add_argument("--kind", choices=["proposal", "stand_down", "no_advice"])
    q.add_argument("--full", action="store_true")
    q.set_defaults(fn=cmd_log)

    q = sub.add_parser("kr")
    q.add_argument("which", choices=kr.CHECKS)
    q.add_argument("--from", dest="start")
    q.add_argument("--to", dest="end")
    q.add_argument("--plant", action="store_true", help="A-KR2: plant one bad row per check in a copy of the log")
    q.add_argument("--broker", help="RC-KR2: CSV of broker marks (alert_id,market_date,broker_pnl)")
    q.set_defaults(fn=cmd_kr)

    sub.add_parser("notify-test").set_defaults(fn=cmd_notify_test)

    sub.add_parser("outbox").set_defaults(fn=cmd_outbox)
    q = sub.add_parser("delivered")
    q.add_argument("alert_id")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--ref", help="Gmail message id of the sent alert")
    g.add_argument("--failed", metavar="ERROR", help="the send failed with this error")
    q.set_defaults(fn=cmd_delivered)

    q = sub.add_parser("decide")
    q.add_argument("alert_id")
    q.add_argument("decision", choices=decisions.DECISIONS)
    q.add_argument("--contracts", type=int, help="size actually taken (required for modified)")
    q.add_argument("--reason", default="")
    q.add_argument("--source", default="cli", choices=["cli", "email", "site"])
    q.add_argument("--ref", help="id of the email reply, so it is never counted twice")
    q.add_argument("--price", type=float, help="per share for the whole order: fill credit, or cost to close")
    q.set_defaults(fn=cmd_decide)

    q = sub.add_parser("reply")
    q.add_argument("alert_id")
    q.add_argument("text", help="the reply's text; its first word is the decision")
    q.add_argument("--ref", help="id of the email reply")
    q.add_argument("--source", default="email", choices=["email", "site"], help="site: a button tapped in an email")
    q.set_defaults(fn=cmd_reply)

    q = sub.add_parser("tp")
    q.add_argument("action", choices=["check", "presume", "pending"])
    replayable(q)
    q.set_defaults(fn=cmd_tp)

    q = sub.add_parser("show")
    q.add_argument("alert_id")
    q.set_defaults(fn=cmd_show)

    q = sub.add_parser("report")
    q.add_argument("--end", help="last market date of the week (default: today)")
    q.add_argument("--days", type=int, default=7)
    q.add_argument("--out")
    q.add_argument("--html", help="write the report's email card here")
    q.set_defaults(fn=cmd_report)

    q = sub.add_parser("digest")
    q.add_argument("which", choices=digest.KINDS)
    q.add_argument("--date", help="digest date, YYYY-MM-DD (default: today's market date)")
    q.add_argument("--book", choices=digest.BOOKS, default="taken",
                   help="taken: what you accepted or modified; paper: every proposal at full size")
    q.add_argument("--out", help="write the plain-text body here")
    q.add_argument("--html", help="write the HTML body here")
    q.add_argument("--send", action="store_true", help="email it on the profile's email channel, once per date")
    q.set_defaults(fn=cmd_digest)

    a = ap.parse_args(argv)
    if a.cmd == "profile" and a.action == "set" and (a.net_liq is None or a.margin is None):
        ap.error("profile set requires --net-liq and --margin")
    return a.fn(a, load_params(a.params))


if __name__ == "__main__":
    sys.exit(main())
