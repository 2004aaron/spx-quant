"""Shadow log A, the frictionless benchmark: what the engine would have advised each day, and what happened.

SPX, one lot, mid fills, no account. handler.py runs it after the close on tastytrade quotes (until
2026-11-19 it read Cboe's delayed-quote CDN, which started refusing requests on 2026-11-20).

Rules v2 (docs/results/rules-v2.md, approved 2026-10-20), mirrored from the engine's config/params.toml:

  * expiry nearest 60 DTE, inside 45 to 75
  * naked put (16 delta) when the SPX 50-day SMA is above the 200-day; missing
    or stale history counts as not up. Otherwise a delta-matched 16-delta
    strangle. The iron condor is gone.
  * a structure whose natural fill gives up more than 25% of its mid credit is
    rejected, and the next one is tried
  * one exit: take profit at 50% of the credit. No loss stop, no 21-DTE exit,
    no tested-strike exit. Positions left at expiry settle at intrinsic value.

The engine's expected-value, probability-of-profit and sizing checks are not
reproduced here: this is a one-lot, mid-fill benchmark with no account.

Each run does two things:

  1. MARK   every open position against today's board; close it at the profit
            target, or settle it once it has expired.
  2. OPEN   today's advised structure. The regime gate is recorded, not obeyed.

State lives in one JSONL file. Append only. Every line carries the inputs that
produced it, so a bad call can be diagnosed later instead of reconstructed.
Positions opened before 2026-11-18 were opened under the old rules (45 DTE
strangles) and are now managed under v2.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

OCC = re.compile(r"^(?P<root>[A-Z]+)(?P<y>\d{2})(?P<m>\d{2})(?P<d>\d{2})(?P<cp>[CP])(?P<strike>\d{8})$")
SOURCE = None   # spx_quant.data.tastytrade.TastytradeSource, set by handler.py

RULES = "v2"
TARGET_DELTA = 0.16
TARGET_DTE = 60
DTE_WINDOW = (45, 75)
PROFIT_TARGET = 0.50
MAX_FILL_COST = 0.25
DELTA_TOL = 0.04           # reject a leg more than this far from its target delta
FAST_SMA, SLOW_SMA, MAX_TREND_AGE = 50, 200, 5
MULTIPLIER = 100


def board(ticker: str = "_SPX") -> tuple[float, list[dict], str]:
    """Spot and parsed option rows (Cboe's payload shape, which the tastytrade source copies)."""
    raw = SOURCE.chain_payload(ticker)
    data = raw["data"]
    spot = float(data.get("current_price") or data.get("close"))
    asof = raw.get("timestamp", datetime.now(timezone.utc).isoformat())
    rows = []
    for o in data["options"]:
        m = OCC.match(o["option"])
        if not m:
            continue
        bid, ask = float(o.get("bid") or 0), float(o.get("ask") or 0)
        exp = date(2000 + int(m["y"]), int(m["m"]), int(m["d"]))
        rows.append({
            "sym": o["option"], "exp": exp.isoformat(), "right": m["cp"],
            "strike": int(m["strike"]) / 1000.0,
            "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
            "iv": float(o.get("iv") or 0), "delta": float(o.get("delta") or 0),
            "oi": int(o.get("open_interest") or 0), "vol": int(o.get("volume") or 0),
        })
    return spot, rows, asof


def vix_curve() -> dict[str, float]:
    out = {}
    for name, tick in (("vix9d", "VIX9D"), ("vix", "VIX"), ("vix3m", "VIX3M")):
        try:
            d = SOURCE.quote_payload(tick)["data"]
            out[name] = float(d.get("current_price") or d.get("close"))
        except Exception:
            pass
    return out


def regime_read(curve: dict) -> dict:
    """Mirrors spx_quant/regime.py thresholds."""
    front, back, spot = curve.get("vix9d"), curve.get("vix3m"), curve.get("vix")
    if not (front and back and spot):
        return {"regime": "unknown", "bucket": "unknown", "gate_ok": None, "slope": None}
    slope = (back - front) / front
    regime = "contango" if slope >= 0.05 else ("backwardation" if slope <= -0.01 else "flat")
    bucket = ("crushed" if spot < 13 else "low" if spot < 16 else "normal" if spot < 20
              else "elevated" if spot < 28 else "high" if spot < 40 else "panic")
    ok = regime != "backwardation" and bucket not in ("crushed", "panic")
    return {"regime": regime, "bucket": bucket, "gate_ok": ok, "slope": round(slope, 4),
            "vix": spot, "vix9d": front, "vix3m": back}


def trend_read(text: str | None, today: date) -> dict:
    """50-day vs 200-day SMA of the SPX close, as spx_quant/trend.py classifies it."""
    if text is None:
        return {"state": "unknown", "reason": "price history unavailable"}
    closes = []
    for row in csv.reader(io.StringIO(text)):
        try:
            closes.append((datetime.strptime(row[0].strip(), "%m/%d/%Y").date(), float(row[-1])))
        except (ValueError, IndexError):
            continue
    closes = sorted(c for c in closes if c[0] <= today)
    if len(closes) < SLOW_SMA:
        return {"state": "unknown", "reason": f"{len(closes)} daily closes, {SLOW_SMA} needed"}
    asof, close = closes[-1]
    if (today - asof).days > MAX_TREND_AGE:
        return {"state": "unknown", "asof": asof.isoformat(), "reason": f"last close {(today - asof).days} days old"}
    px = [c for _, c in closes]
    fast, slow = sum(px[-FAST_SMA:]) / FAST_SMA, sum(px[-SLOW_SMA:]) / SLOW_SMA
    return {"state": "up" if fast > slow else "down", "fast": round(fast, 2), "slow": round(slow, 2),
            "close": close, "asof": asof.isoformat()}


def history_text() -> str | None:
    try:
        return SOURCE.history_text()
    except Exception:
        return None


def dte(exp: str, today: date) -> int:
    return (date.fromisoformat(exp) - today).days


def liquid(rows: list[dict]) -> list[dict]:
    """Liquidity filter runs BEFORE strike selection, never after."""
    out = []
    for r in rows:
        if r["bid"] <= 0 or r["ask"] <= 0 or r["mid"] < 0.30:
            continue
        if (r["ask"] - r["bid"]) / r["mid"] <= 0.25 and (r["oi"] >= 50 or r["vol"] >= 25):
            out.append(r)
    return out


def nearest(rows: list[dict], target: float) -> dict | None:
    return min(rows, key=lambda r: (abs(abs(r["delta"]) - target), r["strike"])) if rows else None


def build(strategy: str, rows: list[dict], today: date) -> dict | None:
    """First expiration nearest 60 DTE on which the structure builds and passes the fill guard.

    The strangle's call is matched to the put's delta: a 16-delta put against a
    10-delta call is a long-delta bet financed by skew, not a neutral position.
    """
    cands = [r for r in liquid(rows) if DTE_WINDOW[0] <= dte(r["exp"], today) <= DTE_WINDOW[1] and r["delta"]]
    for exp in sorted({r["exp"] for r in cands}, key=lambda e: (abs(dte(e, today) - TARGET_DTE), e)):
        leg = [r for r in cands if r["exp"] == exp]
        put = nearest([r for r in leg if r["right"] == "P"], TARGET_DELTA)
        call = nearest([r for r in leg if r["right"] == "C"], abs(put["delta"])) if put and strategy == "strangle" else None
        if not put or (strategy == "strangle" and not call):
            continue
        if abs(abs(put["delta"]) - TARGET_DELTA) > DELTA_TOL or (call and abs(abs(call["delta"]) - abs(put["delta"])) > DELTA_TOL):
            continue
        legs = [put] + ([call] if call else [])
        mid = sum(r["mid"] for r in legs)
        fill_cost = (mid - sum(r["bid"] for r in legs)) / mid
        if fill_cost > MAX_FILL_COST:
            continue
        t = {"strategy": strategy, "exp": exp, "dte": dte(exp, today),
             "put": put["sym"], "put_k": put["strike"], "put_d": put["delta"], "put_px": put["mid"], "put_iv": put["iv"],
             "credit": round(mid * MULTIPLIER, 2), "fill_cost": round(fill_cost, 4),
             "net_delta": round(sum(r["delta"] for r in legs) * MULTIPLIER, 2),
             "position_delta": round(-sum(r["delta"] for r in legs) * MULTIPLIER, 2)}
        if call:
            t.update(call=call["sym"], call_k=call["strike"], call_d=call["delta"], call_px=call["mid"], call_iv=call["iv"])
        return t
    return None


def pick(rows: list[dict], today: date, tr: dict) -> dict | None:
    """Naked put first in an uptrend (engine trend.prefer_up), else the strangle."""
    for s in (["naked_put", "strangle"] if tr["state"] == "up" else ["strangle"]):
        t = build(s, rows, today)
        if t:
            return t
    return None


def intrinsic(t: dict, spot: float) -> float:
    v = max(t["put_k"] - spot, 0.0)
    if t.get("call"):
        v += max(spot - t["call_k"], 0.0)
    return v * MULTIPLIER


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def append(path: Path, rec: dict) -> None:
    with path.open("a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")


def legs_open(entries: list[dict]) -> list[str]:
    closed = {e["id"] for e in entries if e["kind"] == "close"}
    return [s for e in entries if e["kind"] == "open" and e["id"] not in closed
            for s in (e["trade"]["put"], e["trade"].get("call")) if s]


def mark(entries: list[dict], rows: list[dict], spot: float, today: date) -> list[dict]:
    """Mark every open position; the 50% profit target is the only exit, expiry settles."""
    by_sym = {r["sym"]: r for r in rows}
    closed = {e["id"] for e in entries if e["kind"] == "close"}
    events = []
    for e in entries:
        if e["kind"] != "open" or e["id"] in closed:
            continue
        t = e["trade"]
        credit, d = t["credit"], dte(t["exp"], today)
        if d < 0:
            pnl = credit - intrinsic(t, spot)
            events.append({"id": e["id"], "mark": round(credit - pnl, 2), "pnl": round(pnl, 2),
                           "pnl_pct_credit": round(pnl / credit, 4), "dte": d,
                           "close": f"expired, settled at intrinsic (index {spot:,.2f})"})
            continue
        legs = [by_sym.get(t["put"])] + ([by_sym.get(t["call"])] if t.get("call") else [])
        if not all(legs) or any(r["bid"] <= 0 and r["ask"] <= 0 for r in legs):
            continue
        cost = sum(r["mid"] for r in legs) * MULTIPLIER
        pnl = credit - cost
        reason = f"profit target ({pnl/credit:.0%} of credit)" if pnl >= PROFIT_TARGET * credit else None
        events.append({"id": e["id"], "mark": round(cost, 2), "pnl": round(pnl, 2),
                       "pnl_pct_credit": round(pnl / credit, 4) if credit else None, "dte": d, "close": reason})
    return events


def report(entries: list[dict]) -> str:
    opens = {e["id"]: e for e in entries if e["kind"] == "open"}
    closes = [e for e in entries if e["kind"] == "close"]
    closed = {c["id"] for c in closes}
    last = {}
    for m in entries:
        if m["kind"] == "mark" and m["id"] not in closed:
            last[m["id"]] = m
    out = [f"Shadow log (rules {RULES}): {len(opens)} opened, {len(closes)} closed, "
           f"{len(opens) - len(closed)} open, unrealised ${sum(v['pnl'] for v in last.values()):,.0f}"]
    if closes:
        pnl = [c["pnl"] for c in closes]
        out.append(f"Closed P/L  total ${sum(pnl):,.0f}   win rate {sum(p > 0 for p in pnl)/len(pnl):.0%}   "
                   f"best ${max(pnl):,.0f}   worst ${min(pnl):,.0f}")
    groups: dict[str, list[float]] = {}
    for c in closes:
        o = opens.get(c["id"], {})
        k = f"{o.get('rules', 'v1')} {o.get('trade', {}).get('strategy', 'strangle')}"
        groups.setdefault(k, []).append(c["pnl"])
    for k, v in sorted(groups.items()):
        out.append(f"  {k:<18} n={len(v):<4} total ${sum(v):>10,.0f}  avg ${sum(v)/len(v):>8,.0f}")
    return "\n".join(out)


def run(path: Path, today: date, ticker: str = "_SPX") -> str:
    entries, out = load(path), []
    SOURCE.want(legs_open(entries))
    spot, rows, asof = board(ticker)
    reg = regime_read(vix_curve())
    tr = trend_read(history_text(), today)

    for ev in mark(entries, rows, spot, today):
        append(path, {"kind": "mark", "date": today.isoformat(), "asof": asof, **ev})
        if ev["close"]:
            append(path, {"kind": "close", "date": today.isoformat(), "id": ev["id"],
                          "pnl": ev["pnl"], "reason": ev["close"]})
            out.append(f"  CLOSE {ev['id']}  ${ev['pnl']:+,.0f}  {ev['close']}")

    if any(e["kind"] == "open" and e["date"] == today.isoformat() for e in entries):
        out.append("  already logged an entry today")
    else:
        trade = pick(rows, today, tr)
        if not trade:
            append(path, {"kind": "skip", "date": today.isoformat(), "asof": asof, "rules": RULES,
                          "spot": spot, "regime": reg, "trend": tr, "why": "no candidate cleared filters"})
            out.append("  SKIP - nothing cleared the filters")
        else:
            rec = {"kind": "open", "id": f"{today.isoformat()}-{trade['exp']}", "date": today.isoformat(),
                   "asof": asof, "rules": RULES, "spot": spot, "regime": reg, "trend": tr, "trade": trade}
            append(path, rec)
            legs = f"{trade['put_k']:.0f}P" + (f"/{trade['call_k']:.0f}C" if trade.get("call") else "")
            out.append(f"  OPEN {rec['id']}  {trade['strategy']} {legs} {trade['dte']}d  credit ${trade['credit']:,.0f}  "
                       f"position delta {trade['position_delta']:+.1f}  gate_ok={reg['gate_ok']}")

    out.append(f"  SPX {spot:,.2f} | {reg['regime']} | VIX {reg.get('vix')} | trend {tr['state']}")
    return "\n".join(out)
