"""Daily P/L email for the paper book: every StormGlass proposal taken in full, closed at its exit signal.

    daily.main(DB, TO, dry)      (runner.py, after the 13:25 mark)

The paper book is the pilot log's advisor book with the rules applied: each distinct proposal is
held from its entry and closed at the first daily mark that flags an exit (the 50% profit target),
realizing that mark's P/L. Marks are mids of closing quotes, so real fills would be somewhat worse.
Sends once per market date; the send is recorded as a `daily_pl` event in the log.
"""
from __future__ import annotations

from datetime import date

from spx_quant import store, report

START = date(2026, 10, 8)


def book(conn, d: date):
    pos = [p for p in report.positions(conn, d) if not p.repeat]
    rows, realized, unrealized, wins, losses = [], 0.0, 0.0, 0, 0
    for p in pos:
        marks = [m for m in store.marks_for(conn, p.alert_id) if m["market_date"] <= d.isoformat()]
        exit_ = next((m for m in marks if m["exit_signal"] or m["settled"]), None)
        if exit_:
            realized += exit_["pnl"]
            wins += exit_["pnl"] > 0
            losses += exit_["pnl"] <= 0
            rows.append((p, exit_["pnl"], f"closed {exit_['market_date'][5:]}"))
        elif marks:
            unrealized += marks[-1]["pnl"]
            rows.append((p, marks[-1]["pnl"], "open"))
    return rows, realized, unrealized, wins, losses


def body(conn, d: date) -> tuple[str, str]:
    dates = [r[0] for r in conn.execute("SELECT DISTINCT market_date FROM mark WHERE market_date <= ? ORDER BY 1",
                                        (d.isoformat(),))]
    rows, real, unreal, wins, losses = book(conn, d)
    total = real + unreal
    prev = date.fromisoformat(dates[-2]) if len(dates) > 1 else None
    change = total - sum(book(conn, prev)[1:3]) if prev else total
    credit = sum(p.credit for p, _, s in rows if s == "open")
    m = lambda v: f"-${-v:,.0f}" if v < 0 else f"${v:,.0f}"
    open_n = sum(s == "open" for _, _, s in rows)
    lines = [
        f"STORMGLASS | PAPER BOOK | {d.isoformat()} | trading day {len(dates)} since {START.isoformat()}",
        "Every proposal taken in full on the $150,000 profile, closed at the 50% profit target.",
        "",
        f"  Total P/L      {m(total)}   (today {'+' if change >= 0 else ''}{m(change)})",
        f"  Realized       {m(real)}   ({wins} win{'s' * (wins != 1)}, {losses} loss{'es' * (losses != 1)})",
        f"  Unrealized     {m(unreal)}   on {open_n} open position{'s' * (open_n != 1)} ({m(credit)} credit open)",
        "",
        "POSITIONS",
        f"  {'alert':<24} {'structure':<14} {'lots':>4} {'credit':>8} {'P/L':>7}  status",
    ]
    for p, pnl, status in rows:
        s = f"{p.alert['strategy'].replace('_', ' ')} {p.alert['ticker'].lstrip('_')}"
        lines.append(f"  {p.alert_id:<24} {s:<14} {p.contracts:>4} {m(p.credit):>8} {m(pnl):>7}  {status}")
    lines += ["", "Paper P/L from the engine's closing mid marks, not money earned. No orders are placed."]
    return f"[StormGlass] Paper book {d.isoformat()}: {m(total)} (today {'+' if change >= 0 else ''}{m(change)})", "\n".join(lines)


def main(db: str, to: str, dry: bool) -> str:
    conn = store.connect(db)
    last = conn.execute("SELECT MAX(market_date) FROM mark").fetchone()[0]
    if not last:
        return "daily P/L: no marks yet"
    if not dry and conn.execute("SELECT 1 FROM event WHERE kind = 'daily_pl' AND detail = ?", (last,)).fetchone():
        return f"daily P/L for {last} already sent"
    subject, text = body(conn, date.fromisoformat(last))
    if dry:
        return subject + "\n\n" + text
    from spx_quant.notify import EmailChannel
    EmailChannel(to).send(subject, text)
    conn.execute("INSERT INTO event (ts, kind, detail) VALUES (datetime('now'), 'daily_pl', ?)", (last,))
    conn.commit()
    conn.close()
    return f"daily P/L for {last} emailed: {subject}"
