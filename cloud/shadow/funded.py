"""Shadow log B, the funded account: the same signals as benchmark.py run through a real, finite account.

The benchmark logs 1 lot per signal at mid price with no account: what the signals were worth before
execution and capital got in the way. This one runs them through a $150,000 account and answers the
different question: what would actually have landed in the account. handler.py runs it after the
close on tastytrade quotes (until 2026-11-19 it read Cboe's delayed-quote CDN).

Signals follow rules v2 (docs/results/rules-v2.md, approved 2026-10-20), the same as benchmark.py:

  * expiry nearest 60 DTE, inside 45 to 75
  * 16-delta naked put when the SPX 50-day SMA is above the 200-day (missing or
    stale history counts as not up), else a delta-matched 16-delta strangle
  * a structure whose natural fill gives up more than 25% of its mid credit is
    rejected, and the next one is tried
  * one exit: take profit at 50% of the credit. Expired positions settle at
    intrinsic value. No loss stop, no 21-DTE exit, no tested-strike exit.

What the benchmark leaves out, all modelled here:

  1. CAPITAL.    Reg-T margin per position (engine margin.py rules); the book is
                 capped at MAX_MARGIN_UTIL of equity. A full book logs a skip.
  2. SIZE.       Contracts = min(worst-case cap, margin headroom, MAX_CONTRACTS).
                 The worst case is the engine's stress test: index down 10% at
                 once and implied volatility up 10 points, priced with
                 Black-Scholes, capped at WORST_CASE_PCT of equity per position.
  3. SLIPPAGE.   Fills are away from mid by FILL_SLIP_FRACTION of the half
                 spread, on entry AND exit. Bid/ask is stored on every record.
  4. INSTRUMENT. XSP (mini-SPX, 1/10 notional, cash settled) instead of SPX.

Marks use mid, fills use the slipped price, so an exit prints worse than the
trigger implied, as it does live. The regime gate is RECORDED, NOT OBEYED.
Positions opened before 2026-11-18 were opened under the old rules and are now
managed under v2. Every parameter below is UNVALIDATED.
"""
from __future__ import annotations

import math
from datetime import date
from pathlib import Path

from benchmark import (OCC, RULES, TARGET_DELTA, TARGET_DTE, DTE_WINDOW, PROFIT_TARGET, MAX_FILL_COST, DELTA_TOL,
                       MULTIPLIER, append, dte, history_text, load, nearest, regime_read, trend_read, vix_curve)
import benchmark

# ---- account ----------------------------------------------------------------
ACCOUNT_START = 150_000.0
WORST_CASE_PCT = 0.05      # of equity per position (account-tiers decision, 2026-10-06)
STRESS_MOVE, STRESS_VOL = -0.10, 0.10
RATE = 0.04
MAX_MARGIN_UTIL = 0.60     # of equity, across the whole book
MAX_CONTRACTS = 10

# ---- frictions --------------------------------------------------------------
FILL_SLIP_FRACTION = 0.50
COMMISSION_PER_CONTRACT = 0.80

# ---- liquidity, calibrated for XSP ------------------------------------------
# XSP carries roughly a tenth of SPX's open interest, so the oi/vol gate is
# scaled down; the percentage spread gate does the real work.
MIN_OI = 10
MIN_VOL = 5
MAX_SPREAD_PCT = 0.15
MIN_MID = 0.20


def board(ticker: str = "_XSP") -> tuple[float, list[dict], str]:
    spot, rows, asof = benchmark.board(ticker)
    return spot, [r for r in rows if r["ask"] >= r["bid"]], asof


def legs_of(t: dict) -> list[str]:
    return [t["put"]] + ([t["call"]] if t.get("call") else [])


# ---- fills ------------------------------------------------------------------

def sell_fill(r: dict, f: float = FILL_SLIP_FRACTION) -> float:
    return r["mid"] - f * (r["mid"] - r["bid"])


def buy_fill(r: dict, f: float = FILL_SLIP_FRACTION) -> float:
    return r["mid"] + f * (r["ask"] - r["mid"])


# ---- margin and stress ------------------------------------------------------

def regt_leg(spot: float, strike: float, right: str, premium: float) -> float:
    """Reg-T, broad-based index short option, per contract (spx_quant/margin.py).
    Premium + 15% of index less the OTM amount, floor premium + 10% of the strike
    (puts) or of the index (calls)."""
    otm = max(0.0, (spot - strike) if right == "P" else (strike - spot))
    floor = 0.10 * (strike if right == "P" else spot)
    return (premium + max(0.15 * spot - otm, floor)) * MULTIPLIER


def regt(t: dict, spot: float) -> float:
    rp = regt_leg(spot, t["put_k"], "P", t["put_mid"])
    if not t.get("call"):
        return rp
    rc = regt_leg(spot, t["call_k"], "C", t["call_mid"])
    return max(rp + t["call_mid"] * MULTIPLIER, rc + t["put_mid"] * MULTIPLIER)


def bs(spot: float, k: float, years: float, iv: float, right: str) -> float:
    if years <= 0 or iv <= 0:
        return max(k - spot, 0.0) if right == "P" else max(spot - k, 0.0)
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    d1 = (math.log(spot / k) + (RATE + iv * iv / 2) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    if right == "C":
        return spot * n(d1) - k * math.exp(-RATE * years) * n(d2)
    return k * math.exp(-RATE * years) * n(-d2) - spot * n(-d1)


def worst_per_lot(t: dict, spot: float) -> float:
    """Dollars lost per lot if the index drops 10% at once and every IV rises 10 points."""
    y = t["dte"] / 365
    legs = [("P", t["put_k"], t["put_iv"], t["put_mid"])]
    if t.get("call"):
        legs.append(("C", t["call_k"], t["call_iv"], t["call_mid"]))
    s = spot * (1 + STRESS_MOVE)
    return max(sum(bs(s, k, y, iv + STRESS_VOL, r) - mid for r, k, iv, mid in legs) * MULTIPLIER, 0.0)


# ---- selection --------------------------------------------------------------

def liquid(rows: list[dict]) -> list[dict]:
    """Liquidity filter runs BEFORE strike selection, never after."""
    out = []
    for r in rows:
        if r["bid"] <= 0 or r["mid"] < MIN_MID:
            continue
        spread = r["ask"] - r["bid"]
        if spread / r["mid"] > MAX_SPREAD_PCT:
            continue
        if r["oi"] < MIN_OI and r["vol"] < MIN_VOL:
            continue
        out.append(r)
    return out


def build(strategy: str, rows: list[dict], today: date) -> dict | None:
    """First expiration nearest 60 DTE on which the structure builds and passes the fill guard."""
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
        fill = sum(sell_fill(r) for r in legs) * MULTIPLIER
        t = {"strategy": strategy, "exp": exp, "dte": dte(exp, today),
             "put": put["sym"], "put_k": put["strike"], "put_d": put["delta"],
             "put_mid": round(put["mid"], 4), "put_bid": put["bid"], "put_ask": put["ask"],
             "put_fill": round(sell_fill(put), 4), "put_iv": put["iv"],
             "credit_mid": round(mid * MULTIPLIER, 2), "credit_fill": round(fill, 2),
             "entry_slip": round(mid * MULTIPLIER - fill, 2), "fill_cost": round(fill_cost, 4),
             "net_delta": round(sum(r["delta"] for r in legs) * MULTIPLIER, 2),
             "position_delta": round(-sum(r["delta"] for r in legs) * MULTIPLIER, 2)}
        if call:
            t.update(call=call["sym"], call_k=call["strike"], call_d=call["delta"],
                     call_mid=round(call["mid"], 4), call_bid=call["bid"], call_ask=call["ask"],
                     call_fill=round(sell_fill(call), 4), call_iv=call["iv"])
        return t
    return None


def pick(rows: list[dict], today: date, tr: dict) -> dict | None:
    """Naked put first in an uptrend (engine trend.prefer_up), else the strangle."""
    for s in (["naked_put", "strangle"] if tr["state"] == "up" else ["strangle"]):
        t = build(s, rows, today)
        if t:
            return t
    return None


# ---- state ------------------------------------------------------------------

def open_positions(entries: list[dict]) -> list[dict]:
    closed = {e["id"] for e in entries if e["kind"] == "close"}
    return [e for e in entries if e["kind"] == "open" and e["id"] not in closed]


def realised_to_date(entries: list[dict]) -> float:
    return sum(e["pnl"] for e in entries if e["kind"] == "close")


def frictions_to_date(entries: list[dict]) -> float:
    t = 0.0
    for e in entries:
        if e["kind"] == "open":
            t += e["trade"]["entry_slip"] * e["contracts"] + e["commission"]
        elif e["kind"] == "close":
            t += e.get("exit_slip", 0.0) + e.get("commission", 0.0)
    return t


# ---- daily ------------------------------------------------------------------

def mark_book(entries: list[dict], rows: list[dict], spot: float, today: date) -> list[dict]:
    """Mark every open position at mid; the 50% target is the only exit, expiry settles."""
    by_sym = {r["sym"]: r for r in rows}
    events = []
    for e in open_positions(entries):
        t, n, credit = e["trade"], e["contracts"], e["credit_received"]
        d = dte(t["exp"], today)
        if d < 0:
            owed = (max(t["put_k"] - spot, 0.0) + (max(spot - t["call_k"], 0.0) if t.get("call") else 0.0)) * MULTIPLIER * n
            events.append({"id": e["id"], "contracts": n, "dte": d, "mark_mid": round(owed, 2),
                           "pnl_mtm": round(credit - owed, 2), "pnl_pct_credit": round((credit - owed) / credit, 4),
                           "exit_cost": round(owed, 2), "settled": True, "stale": False,
                           "close": f"expired, settled at intrinsic (index {spot:,.2f})"})
            continue
        legs = [by_sym.get(s) for s in legs_of(t)]
        if not all(legs):
            events.append({"id": e["id"], "stale": True, "close": None})
            continue
        mid_cost = sum(r["mid"] for r in legs) * MULTIPLIER * n
        pnl_mtm = credit - mid_cost
        reason = f"profit target ({pnl_mtm/credit:.0%} of credit)" if pnl_mtm >= PROFIT_TARGET * credit else None
        ev = {"id": e["id"], "contracts": n, "dte": d, "mark_mid": round(mid_cost, 2),
              "pnl_mtm": round(pnl_mtm, 2), "pnl_pct_credit": round(pnl_mtm / credit, 4) if credit else None,
              "exit_cost": round(sum(buy_fill(r) for r in legs) * MULTIPLIER * n, 2),
              "put_bid": legs[0]["bid"], "put_ask": legs[0]["ask"], "put_delta": legs[0]["delta"],
              "close": reason, "stale": False}
        if len(legs) > 1:
            ev.update(call_bid=legs[1]["bid"], call_ask=legs[1]["ask"], call_delta=legs[1]["delta"])
        events.append(ev)
    return events


def run(path: Path, today: date, ticker: str = "_XSP", start: float = ACCOUNT_START,
        worst: float = WORST_CASE_PCT, max_util: float = MAX_MARGIN_UTIL) -> str:
    entries, out = load(path), []
    benchmark.SOURCE.want([s for e in open_positions(entries) for s in legs_of(e["trade"])])
    spot, rows, asof = board(ticker)
    reg = regime_read(vix_curve())
    tr = trend_read(history_text(), today)
    realised = realised_to_date(entries)

    # 1. mark, and close what the rules say to close
    events = mark_book(entries, rows, spot, today)
    for ev in events:
        if ev.get("stale"):
            append(path, {"kind": "mark", "date": today.isoformat(), "asof": asof, "id": ev["id"],
                          "stale": True, "note": "legs absent from board; not marked"})
            out.append(f"  STALE {ev['id']}  legs absent from board")
            continue
        append(path, {"kind": "mark", "date": today.isoformat(), "asof": asof, **ev})
        if ev["close"]:
            pos = next(e for e in open_positions(entries) if e["id"] == ev["id"])
            comm = 0.0 if ev.get("settled") else COMMISSION_PER_CONTRACT * len(legs_of(pos["trade"])) * ev["contracts"]
            pnl = pos["credit_received"] - ev["exit_cost"] - comm
            append(path, {"kind": "close", "date": today.isoformat(), "asof": asof, "id": ev["id"],
                          "contracts": ev["contracts"], "exit_cost": ev["exit_cost"], "commission": round(comm, 2),
                          "exit_slip": round(ev["exit_cost"] - ev["mark_mid"], 2), "pnl": round(pnl, 2),
                          "pnl_pct_credit": round(pnl / pos["credit_received"], 4),
                          "margin_released": pos["margin"], "reason": ev["close"]})
            realised += pnl
            out.append(f"  CLOSE {ev['id']}  {ev['contracts']}x  ${pnl:+,.0f}  {ev['close']}")
            entries.append({"kind": "close", "id": ev["id"], "pnl": pnl})

    # 2. account state, after closes
    live = open_positions(entries)
    by_id = {ev["id"]: ev for ev in events if not ev.get("stale")}
    unreal = sum(by_id[e["id"]]["pnl_mtm"] for e in live if e["id"] in by_id)
    margin_used = sum(regt(e["trade"], spot) * e["contracts"] for e in live)
    equity = start + realised + unreal
    budget = equity * max_util

    # 3. open today's advice, if the account can carry it
    base = {"kind": "skip", "date": today.isoformat(), "asof": asof, "rules": RULES, "spot": spot,
            "regime": reg, "trend": tr, "equity": round(equity, 2), "margin_used": round(margin_used, 2)}
    if any(e["kind"] == "open" and e["date"] == today.isoformat() for e in entries):
        out.append("  already logged an entry today")
    else:
        trade = pick(rows, today, tr)
        if not trade:
            append(path, {**base, "why": "no candidate cleared filters"})
            out.append("  SKIP - nothing cleared the filters")
        else:
            m_lot, w_lot = regt(trade, spot), worst_per_lot(trade, spot)
            n_worst = int((equity * worst) // w_lot) if w_lot > 0 else MAX_CONTRACTS
            n_marg = int((budget - margin_used) // m_lot) if m_lot > 0 else 0
            n = max(0, min(n_worst, n_marg, MAX_CONTRACTS))
            sizing = {"n_worst": n_worst, "n_margin": n_marg, "margin_per_lot": round(m_lot, 2),
                      "worst_per_lot": round(w_lot, 2), "worst_limit": round(equity * worst, 2),
                      "bound_by": "worst case" if n_worst <= n_marg else "margin"}
            if n < 1:
                why = "insufficient buying power" if n_marg < 1 else "worst case over the cap"
                append(path, {**base, "why": why, "margin_budget": round(budget, 2), "sizing": sizing, "trade": trade})
                out.append(f"  SKIP - {why} (margin ${m_lot:,.0f}/lot, ${budget - margin_used:,.0f} headroom, "
                           f"worst ${w_lot:,.0f}/lot vs ${equity * worst:,.0f} cap)")
            else:
                comm = COMMISSION_PER_CONTRACT * len(legs_of(trade)) * n
                credit_received = trade["credit_fill"] * n - comm
                rec = {"kind": "open", "id": f"{today.isoformat()}-{trade['exp']}", "date": today.isoformat(),
                       "asof": asof, "rules": RULES, "spot": spot, "regime": reg, "trend": tr, "trade": trade,
                       "contracts": n, "credit_received": round(credit_received, 2), "commission": round(comm, 2),
                       "margin": round(m_lot * n, 2), "equity_at_open": round(equity, 2), "sizing": sizing}
                append(path, rec)
                entries.append(rec)
                margin_used += m_lot * n
                unreal += credit_received - trade["credit_mid"] * n
                equity = start + realised + unreal
                legs = f"{trade['put_k']:.0f}P" + (f"/{trade['call_k']:.0f}C" if trade.get("call") else "")
                out.append(f"  OPEN {rec['id']}  {n}x {trade['strategy']} {legs} {trade['dte']}d  "
                           f"credit ${credit_received:,.0f}  margin ${m_lot * n:,.0f}  "
                           f"worst ${w_lot * n:,.0f}  gate_ok={reg['gate_ok']}")

    util = margin_used / equity if equity > 0 else 0
    append(path, {"kind": "account", "date": today.isoformat(), "asof": asof, "spot": spot, "start": start,
                  "realised": round(realised, 2), "unrealised": round(unreal, 2), "equity": round(equity, 2),
                  "margin_used": round(margin_used, 2), "margin_util": round(util, 4),
                  "open_positions": len(open_positions(entries)), "margin_call": margin_used > equity})
    flag = "  *** MARGIN CALL ***" if margin_used > equity else ""
    out.append(f"  equity ${equity:,.0f} (realised ${realised:+,.0f}, open ${unreal:+,.0f})  "
               f"margin ${margin_used:,.0f} = {util:.0%} of equity{flag}")
    out.append(f"  XSP {spot:,.2f} | {reg['regime']} | VIX {reg.get('vix')} | trend {tr['state']}")
    return "\n".join(out)


def report(entries: list[dict], start: float = ACCOUNT_START) -> str:
    opens = {e["id"]: e for e in entries if e["kind"] == "open"}
    closes = [e for e in entries if e["kind"] == "close"]
    skips = [e for e in entries if e["kind"] == "skip"]
    accts = [e for e in entries if e["kind"] == "account"]
    nbp = sum(1 for s in skips if s.get("why") == "insufficient buying power")
    out = [f"Funded shadow log (rules {RULES}, start ${start:,.0f})",
           f"  {len(opens)} opened, {len(closes)} closed, {len(skips)} skipped ({nbp} for buying power)"]
    if not accts:
        return "\n".join(out + ["  no account snapshots yet"])
    last = accts[-1]
    peak, maxdd = start, 0.0
    for v in [a["equity"] for a in accts]:
        peak = max(peak, v)
        maxdd = max(maxdd, (peak - v) / peak if peak else 0)
    out.append(f"  equity ${last['equity']:,.0f}  ({(last['equity']/start - 1)*100:+.2f}% on start)  "
               f"realised ${last['realised']:+,.0f}  open ${last['unrealised']:+,.0f}")
    out.append(f"  max drawdown {maxdd*100:.2f}%   margin util now {last['margin_util']:.0%}, "
               f"peak {max(a['margin_util'] for a in accts):.0%}   open positions {last['open_positions']}")
    if any(a.get("margin_call") for a in accts):
        out.append(f"  *** margin exceeded equity on {sum(1 for a in accts if a.get('margin_call'))} day(s) ***")
    out.append(f"  frictions paid to date ${frictions_to_date(entries):,.0f} "
               f"(slippage + commissions, {len(opens)} entries / {len(closes)} exits)")
    if closes:
        pnl = [c["pnl"] for c in closes]
        out.append(f"  closed P/L ${sum(pnl):,.0f}   win rate {sum(p > 0 for p in pnl)/len(pnl):.0%}   "
                   f"best ${max(pnl):,.0f}   worst ${min(pnl):,.0f}")
        groups: dict[str, list[float]] = {}
        for c in closes:
            o = opens.get(c["id"], {})
            groups.setdefault(f"{o.get('rules', 'v1')} {o.get('trade', {}).get('strategy', 'strangle')}", []).append(c["pnl"])
        for k, v in sorted(groups.items()):
            out.append(f"    {k:<18} n={len(v):<4} total ${sum(v):>10,.0f}  avg ${sum(v)/len(v):>8,.0f}")
    return "\n".join(out)
