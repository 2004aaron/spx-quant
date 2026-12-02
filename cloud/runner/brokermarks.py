"""Pull tastytrade's closing mark for every open StormGlass position into the log (RC-KR2).

    brokermarks.main(DB)      (runner.py, after the 13:25 mark; tastytrade secrets in the environment)
    python cloud/runner/brokermarks.py DB OUT.csv      (export for `spx_quant kr rc2 --broker`)

Run after the daily mark. For each proposal the engine marked today (not settled, not a NO
CHANGE repeat), it asks tastytrade's market-data API for each leg's `mark`, computes the
position's P/L the broker's way (credit minus marks x 100 x contracts) and stores one row per
position per day in the `broker_mark` table, which travels with the log. OUT.csv, if
given, gets every row as alert_id,market_date,broker_pnl for `spx_quant kr rc2 --broker`.
Read-only: market data only, no account or order endpoints. Without the two secrets it does nothing.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = "https://api.tastyworks.com"
UA = {"User-Agent": "stormglass/1.0"}
TABLE = """CREATE TABLE IF NOT EXISTS broker_mark (
  id INTEGER PRIMARY KEY, alert_id TEXT NOT NULL, market_date TEXT NOT NULL, ts TEXT NOT NULL,
  leg_marks TEXT NOT NULL, broker_pnl REAL NOT NULL, source TEXT NOT NULL, UNIQUE (alert_id, market_date))"""


def occ(sym: str) -> str:
    """XSP261231P00703000 -> 'XSP   261231P00703000' (root padded to six characters)."""
    return f"{sym[:-15]:<6}{sym[-15:]}"


def call(req: urllib.request.Request) -> dict:
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def token(secret: str, refresh: str) -> str:
    body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh, "client_secret": secret}).encode()
    return call(urllib.request.Request(f"{API}/oauth/token", body, {**UA, "Content-Type": "application/x-www-form-urlencoded"}))["access_token"]


def marks(tok: str, syms: list[str]) -> dict[str, float]:
    out = {}
    for i in range(0, len(syms), 100):
        q = urllib.parse.urlencode({"equity-option": ",".join(occ(s) for s in syms[i:i + 100])})
        data = call(urllib.request.Request(f"{API}/market-data/by-type?{q}", headers={**UA, "Authorization": f"Bearer {tok}"}))
        for it in data.get("data", {}).get("items", []):
            m = it.get("mark")
            if m not in (None, ""):
                out[it["symbol"].replace(" ", "")] = float(m)
    return out


def main(db: str, out: str | None = None) -> str:
    c = sqlite3.connect(db)
    c.execute(TABLE)
    log = []
    secret, refresh = os.environ.get("TASTYTRADE_CLIENT_SECRET"), os.environ.get("TASTYTRADE_REFRESH_TOKEN")
    if secret and refresh:
        day = c.execute("SELECT MAX(market_date) FROM mark").fetchone()[0]
        open_ = c.execute(
            "SELECT a.alert_id, a.legs, a.contracts, a.credit FROM alert a JOIN mark m ON m.alert_id = a.alert_id "
            "WHERE m.market_date = ? AND m.settled = 0 AND a.repeat_of IS NULL "
            "AND a.alert_id NOT IN (SELECT alert_id FROM broker_mark WHERE market_date = ?) GROUP BY a.alert_id",
            (day, day)).fetchall()
        legs = {aid: json.loads(lg) for aid, lg, *_ in open_}
        got = marks(token(secret, refresh), sorted({l["sym"] for ls in legs.values() for l in ls})) if open_ else {}
        n = 0
        for aid, _, contracts, credit in open_:
            per = {l["sym"]: got.get(l["sym"]) for l in legs[aid]}
            if None in per.values():
                log.append(f"{aid}: no tastytrade mark for {[s for s, v in per.items() if v is None]}; skipped")
                continue
            pnl = round(credit - sum(per[l["sym"]] * 100 * abs(l["qty"]) * contracts for l in legs[aid]), 2)
            c.execute("INSERT OR IGNORE INTO broker_mark (alert_id, market_date, ts, leg_marks, broker_pnl, source) "
                      "VALUES (?, ?, ?, ?, ?, 'tastytrade')",
                      (aid, day, datetime.now(timezone.utc).isoformat(), json.dumps(per), pnl))
            n += 1
        c.commit()
        log.append(f"broker marks: {n} of {len(open_)} open positions recorded for {day}")
    else:
        log.append("no tastytrade secrets; broker marks skipped")
    if out:
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["alert_id", "market_date", "broker_pnl"])
            w.writerows(c.execute("SELECT alert_id, market_date, broker_pnl FROM broker_mark ORDER BY market_date, alert_id"))
    c.close()
    return "\n".join(log)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(main(*sys.argv[1:]))
