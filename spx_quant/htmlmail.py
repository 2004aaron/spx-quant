"""HTML bodies for every StormGlass email (US-07): alerts, the Monday outlook, the Friday close.

The plain-text body stays the logged record and travels as the text alternative; the HTML
carries the same facts laid out as a card: headline, four key numbers, tables. Mail clients
drop <style> blocks and class names, so every style is inline and layout is tables.

The look is the site's (cloud/app/page.html): a cream card on a night sea, brass accents, a serif
for headlines and figures. Mail clients load no web fonts, so each stack names the site's face
first and then the nearest face a phone or a PC already has.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from html import escape
from urllib.parse import quote

from . import actions, clock
from .alert import CURVE_ORDER, KIND_TITLE, _money
from .engine import BOOK_NOTE, ScanResult
from .takeprofit import limit_price

INK, MUTED, LINE, SHADE, PAGE = "#111c2f", "#636a77", "#e2dac8", "#f4efe3", "#08111f"
NAVY, AMBER, RED, GREEN, BLUE, GOLD = "#0d1a30", "#cf9141", "#b5371f", "#1b7a4b", "#1d3558", "#8a5718"
CARD, CREAM, MIST, DIM, RULE, ZEBRA = "#fffdf8", "#f7eedb", "#a9b6cc", "#7385a0", "#cfc5ae", "#faf6ec"
ON_SEA = {GREEN: "#74d8a6", GOLD: "#f2c57e", MUTED: MIST, BLUE: "#9fc0ee", RED: "#ff9580"}    # badge fills on the night sea
TINT = {GREEN: "#e4f3ea", RED: "#fbe9e4", GOLD: CREAM, BLUE: "#e6ebf3", MUTED: "#efe8d8"}     # pill fills on the card
BADGE = {"PROPOSAL": GREEN, "STAND DOWN": GOLD, "NO ADVICE": MUTED, "NO CHANGE": BLUE}
FONT = "'Instrument Sans','Avenir Next','Segoe UI',-apple-system,BlinkMacSystemFont,Helvetica,Arial,sans-serif"
DISPLAY = "Fraunces,'Iowan Old Style','Palatino Linotype',Palatino,Georgia,serif"
MONO = "'IBM Plex Mono',ui-monospace,Menlo,Consolas,monospace"
CAPS = f"font-family:{MONO};font-size:11px;font-weight:500;color:{MUTED};text-transform:uppercase;letter-spacing:1.4px"
TITLE = f"font-family:{DISPLAY};font-size:26px;line-height:31px;font-weight:600;letter-spacing:-.2px;color:{INK}"
ASK = f"font-family:{DISPLAY};font-size:22px;line-height:27px;font-weight:600;letter-spacing:-.2px;color:{INK}"   # a question above the headline
FIGURE = f"font-family:{DISPLAY};font-size:20px;line-height:24px;font-weight:600;white-space:nowrap"             # the number at the end of a row
DISCLAIMER = "Model estimates with tagged assumptions, not investment advice. The engine never places orders."
# The site's pressure lines on the night sea. Mail clients show no SVG and Gmail is unreliable with background
# images, so the lines are the rings of one gradient: radii in px, every third one brass, fainter as they widen.
LINES = "radial-gradient(ellipse 980px 600px at 88% -150px," + ",".join(
    f"rgba({c},0) {r - 1}px,rgba({c},{a * (1 - i / 18):.2f}) {r}px,rgba({c},0) {r + 1}px"
    for i, r in enumerate((262, 318, 352, 420, 492, 535, 610, 690, 742, 830, 925, 985, 1090, 1200, 1275, 1400))
    for c, a in [("242,197,126", .3) if i % 3 == 2 else ("159,192,238", .24)]) + ")"


class Raw(str):
    """Markup that is already escaped."""


def e(x) -> str:
    return x if isinstance(x, Raw) else escape(str(x))


def red(text: str) -> Raw:
    """Escape, then colour every negative dollar amount."""
    return Raw(re.sub(r"-\$[\d,.]*\d", lambda m: f'<span style="color:{RED}">{m[0]}</span>', escape(text)))


def money(v: float | None, signed: bool = False) -> Raw:
    return red(_money(v, signed))


def pill(text: str, colour: str) -> Raw:
    """A small tag inside the card: the colour as text on its own pale tint."""
    return Raw(f'<span style="display:inline-block;padding:3px 9px;border-radius:999px;background-color:{TINT.get(colour, SHADE)};'
               f'color:{colour};font-family:{MONO};font-size:10px;line-height:14px;font-weight:500;letter-spacing:1px;'
               f'text-transform:uppercase;vertical-align:2px">{e(text)}</span>')


def _badge(text: str, colour: str) -> str:
    """The email's kind, beside the name on the night sea."""
    return (f'<span style="display:inline-block;padding:5px 12px;border-radius:999px;background-color:{ON_SEA.get(colour, CREAM)};'
            f'color:{PAGE};font-family:{MONO};font-size:11px;line-height:14px;font-weight:500;letter-spacing:1.2px">{e(text)}</span>')


def section(title: str) -> Raw:
    return Raw(f'<div style="{CAPS};margin:26px 0 10px 0">{e(title)}</div>')


def tiles(items: list[tuple[str, object, str]]) -> Raw:
    """A row of key numbers: (label, value, small note under it)."""
    w = (100 - 2 * (len(items) - 1)) / len(items)   # tiles share the row, a 2% gap between each
    gap = '<td width="2%" style="font-size:1px;line-height:1px">&nbsp;</td>'
    cells = gap.join(
        f'<td width="{w:g}%" valign="top" bgcolor="{SHADE}" style="padding:13px 10px 12px 10px;border-radius:12px">'
        f'<div style="{CAPS};font-size:10px;letter-spacing:.6px">{e(label)}</div>'
        f'<div style="margin:5px 0 0 0;font-family:{DISPLAY};font-size:23px;line-height:28px;font-weight:600;white-space:nowrap">{e(value)}</div>'
        f'<div style="margin:2px 0 0 0;font-size:12px;line-height:16px;color:{MUTED}">{e(note)}</div></td>' for label, value, note in items)
    return Raw(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
               f'style="margin:20px 0 0 0"><tr>{cells}</tr></table>')


def table(head: list[str], rows: list[list], right: tuple[int, ...] = (), foot: list | None = None, pad: int = 8) -> Raw:
    """`pad` is the space left and right of each cell; a table with many number columns takes less to fit a phone."""
    def cell(tag, i, c, extra=""):
        align = "right" if i in right else "left"
        return f'<{tag} align="{align}" style="padding:7px {pad}px;{extra}">{e(c)}</{tag}>'
    out = [f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px;color:{INK}">',
           "<tr>" + "".join(cell("th", i, h, f"{CAPS};font-size:10px;letter-spacing:1.1px;border-bottom:1px solid {RULE}")
                            for i, h in enumerate(head)) + "</tr>"]
    for n, r in enumerate(rows):
        shade = f' bgcolor="{ZEBRA}"' if n % 2 else ""
        out.append(f"<tr{shade}>" + "".join(cell("td", i, c, f"border-bottom:1px solid {LINE}") for i, c in enumerate(r)) + "</tr>")
    if foot:
        out.append("<tr>" + "".join(cell("td", i, c, "font-weight:700") for i, c in enumerate(foot)) + "</tr>")
    return Raw("".join(out) + "</table>")


def pairs(rows: list[tuple[str, str]]) -> Raw:
    """Label on the left, value on the right."""
    body = "".join(f'<tr><td valign="top" style="padding:6px 12px 6px 0;color:{MUTED};border-bottom:1px solid {LINE}" width="42%">'
                   f'{e(k)}</td><td valign="top" style="padding:6px 0;border-bottom:1px solid {LINE}">{red(v)}</td></tr>'
                   for k, v in rows)
    return Raw(f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:13px">{body}</table>')


def bullets(items: list[str], small: bool = False) -> Raw:
    style = f"font-size:12px;color:{MUTED}" if small else "font-size:13px"
    return Raw(f'<ul style="margin:0;padding:0 0 0 18px;{style}">'
               + "".join(f'<li style="margin:0 0 4px 0">{red(x)}</li>' for x in items) + "</ul>")


def note(text) -> Raw:
    return Raw(f'<p style="margin:10px 0 0 0;font-size:13px">{e(text)}</p>')


def small(text) -> Raw:
    return Raw(f'<p style="margin:6px 0 0 0;font-size:12px;line-height:17px;color:{MUTED}">{e(text)}</p>')


def callout(text) -> Raw:
    return Raw(f'<div style="margin:20px 0 0 0;padding:14px 16px;border-left:3px solid {AMBER};background-color:{CREAM};'
               f'border-radius:0 10px 10px 0;font-size:14px;line-height:21px">{e(text)}</div>')


def button(url: str, label: str = "Open StormGlass", quiet: bool = False) -> Raw:
    """The link to the site. Solid when it is the email's only action; a plain link under answer buttons,
    so an email never shows two primary actions."""
    if quiet:
        return Raw(f'<p style="margin:18px 0 0 0;font-size:13px"><a href="{escape(url)}" target="_blank" '
                   f'style="color:{NAVY};font-weight:600;text-decoration:underline">{e(label)}</a>'
                   f'<span style="color:{MUTED}">&nbsp; your portfolio and settings</span></p>')
    return Raw(f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:24px 0 0 0"><tr>'
               f'<td bgcolor="{NAVY}" style="border-radius:10px"><a href="{escape(url)}" target="_blank" '
               f'style="display:inline-block;padding:13px 24px;font-size:15px;font-weight:600;color:{CREAM};'
               f'text-decoration:none;border-radius:10px">{e(label)}</a></td></tr></table>')


def page(badge: str, colour: str, ref: str, title: str, sub: str, parts: list, footer: list[str], preheader: str = "",
         top: list = (), answers: bool = False, below: str = "Today's scan") -> str:
    """The card every email shares: the name and the email's kind on a night sea with the site's pressure lines, a cream card with the headline
    and the body, then the small print on the sea. `preheader` is the inbox preview line; `top` goes above the
    headline (the end-of-day take-profit question) and `below` labels what follows it; `answers` says the body
    already has answer buttons, so the site link stays a plain link."""
    lead = ("".join(e(x) for x in top) + f'<div style="{CAPS};margin:30px 0 12px 0;padding:16px 0 0 0;'
            f'border-top:1px solid {RULE}">{e(below)}</div>') if top else ""
    foot = "".join(f'<div style="margin:0 0 3px 0">{e(x)}</div>' for x in footer)
    site = os.environ.get("STORMGLASS_SITE_URL", "").strip()
    if site:
        parts = [*parts, button(site, quiet=answers or bool(top))]
    return (
        f'<!DOCTYPE html><html><head><meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light">'
        f'</head><body style="margin:0;padding:0;background-color:{PAGE}">'
        + (f'<div style="display:none;max-height:0;overflow:hidden;font-size:1px;line-height:1px;color:{PAGE}">'
           f'{e(preheader)}</div>' if preheader else "") +
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{PAGE}" '
        f'style="background-color:{PAGE};background-image:linear-gradient(180deg,{BLUE} 0%,{NAVY} 38%,{PAGE} 100%)"><tr>'
        f'<td align="center" style="padding:26px 12px 34px 12px;background-image:{LINES}">'
        f'<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="width:100%;max-width:640px;'
        f'font-family:{FONT};color:{INK};font-size:14px;line-height:20px">'
        f'<tr><td style="padding:0 6px 20px 6px"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0"><tr><td style="font-family:{MONO};color:{CREAM};font-size:13px;font-weight:500;letter-spacing:4.4px">STORMGLASS</td>'
        f'<td align="right">{_badge(badge, colour)}</td></tr></table></td></tr>'
        f'<tr><td bgcolor="{CARD}" style="padding:30px 26px 30px 26px;background-color:{CARD};border-radius:14px">{lead}'
        f'<div style="{TITLE}">{e(title)}</div>'
        f'<div style="margin:6px 0 0 0;font-size:15px;line-height:22px;color:{MUTED}">{e(sub)}</div>'
        + "".join(e(x) for x in parts) +
        f'</td></tr><tr><td style="padding:18px 6px 0 6px;font-size:11px;'
        f'line-height:16px;color:{DIM}"><div style="margin:0 0 4px 0;font-family:{MONO};color:{MIST}">{e(ref)}</div>{foot}</td></tr>'
        f'</table></td></tr></table></body></html>')


# ---- alerts ----
# The alert card keeps only what a person needs to decide: the trade, what it pays, the odds, where the
# index has to stay, the downside, and one tap to answer. Risk tables, ranking, assumptions and rejected
# candidates stay in the plain-text body and the log, which remain the full record.

def _fine_print(res: ScanResult, created_ts: datetime) -> list[str]:
    age = f"{res.quote_age_min:.0f} min old, " if res.quote_age_min is not None else ""
    data = f"{clock.fmt(res.data_ts)} ({age}{res.source})" if res.data_ts is not None else f"n/a ({res.source})"
    out = [f"Output: {clock.fmt(created_ts)}", f"Data as of: {data}"]
    if res.spot is not None:
        curve = "  ".join(f"{name} {res.curve[k]:.2f}" for k, name in CURVE_ORDER if res.curve.get(k) is not None)
        out.append(f"{(res.market_ticker or '_SPX').lstrip('_')} {res.spot:,.2f}  {curve}".rstrip())
    return out + ["Full detail (risk, sizing, assumptions) is in the log under the ID above.", DISCLAIMER]


def _order(c) -> Raw:
    """One line per leg: what to do, then the contract and its quotes in small print."""
    rows = []
    for l in sorted(c.position.legs, key=lambda l: (l.right, l.strike)):
        sell = l.qty < 0
        what = (f'<strong style="color:{RED if sell else GREEN}">{"Sell" if sell else "Buy"}</strong> '
                f'{abs(l.qty) * c.sized.contracts} &times; {l.strike:g} {"put" if l.right == "P" else "call"}')
        quote = f'<span style="font-family:{MONO}">{e(l.sym)}</span>&nbsp; bid {l.bid:.2f} / ask {l.ask:.2f}'
        rows.append(f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};font-size:16px">{what}'
                    f'<div style="margin:3px 0 0 0;font-size:11px;color:{MUTED}">{quote}</div></td>'
                    f'<td align="right" valign="top" style="padding:12px 0;border-bottom:1px solid {LINE}">'
                    f'<div style="{FIGURE}">{l.mid:.2f}</div><div style="font-size:11px;color:{MUTED}">price</div></td></tr>')
    return Raw(f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{"".join(rows)}</table>')


def _underlying(res: ScanResult) -> float | None:
    """The proposal's own index level: XSP is a tenth of SPX."""
    if res.spot is None:
        return None
    return res.spot / 10 if res.best.position.ticker == "_XSP" else res.spot


def _zone(res: ScanResult) -> list:
    """Where the index has to finish for the trade to make money, as a sentence and a coloured bar."""
    p, r = res.best.position, res.best.risk
    now, be = _underlying(res), sorted(r.breakevens)
    if now is None or not be or len(be) > 2:
        return []
    name, day = p.ticker.lstrip("_"), f"{p.exp:%b} {p.exp.day}"
    if len(be) == 2:
        zones = [(be[0], False), (be[1], True), (None, False)]
        text = (f"You profit if {name} finishes between <strong>{be[0]:,.0f}</strong> and <strong>{be[1]:,.0f}</strong> "
                f"on {day}. Today it is {now:,.0f}: it can fall {(now - be[0]) / now:.1%} or rise "
                f"{(be[1] - now) / now:.1%} before you lose money.")
    else:
        up = now > be[0]
        zones = [(be[0], not up), (None, up)]
        text = (f"You profit if {name} finishes {'above' if up else 'below'} <strong>{be[0]:,.0f}</strong> on {day}. "
                f"Today it is {now:,.0f}: it can {'fall' if up else 'rise'} {abs(now - be[0]) / now:.1%} "
                f"before you lose money.")
    lo, hi = min(be + [now]) * 0.97, max(be + [now]) * 1.03
    pct = lambda x: max(1, round((x - lo) / (hi - lo) * 100))
    cells, edge, marks = [], lo, []
    for stop, good in zones:
        end = hi if stop is None else stop
        cells.append(f'<td width="{pct(end) - pct(edge)}%" height="10" bgcolor="{GREEN if good else "#efc4b8"}" '
                     f'style="font-size:1px;line-height:1px">&nbsp;</td>')
        edge = end
    at = pct(now)
    label = f'<span style="font-size:12px;font-weight:600;color:{INK}">&#9650; today {now:,.0f}</span>'
    marker = (f'<td width="{at}%"></td><td align="left">{label}</td>' if at < 60
              else f'<td width="{at}%" align="right">{label}</td><td></td>')
    bar = (f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin:12px 0 0 0">'
           f'<tr>{"".join(cells)}</tr></table>'
           f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:4px 0 0 0"><tr>{marker}</tr></table>')
    return [section(f"Where {name} needs to be"), Raw(f'<p style="margin:0;font-size:15px;line-height:22px">{text}</p>'), Raw(bar)]


def _button(label: str, href: str, solid: bool) -> str:
    style = (f"background-color:{NAVY};color:{CREAM};border:1px solid {NAVY}" if solid
             else f"background-color:{CARD};color:{INK};border:1px solid {RULE}")
    return (f'<td style="padding:0 8px 8px 0"><a href="{e(href)}" style="display:inline-block;padding:11px 16px;white-space:nowrap;'
            f'border-radius:10px;font-size:15px;font-weight:600;text-decoration:none;{style}">{e(label)}</a></td>')


def answers(aid: str, choices: list[tuple[str, str, bool]], reply_to: str | None) -> str | None:
    """A row of buttons, (label, answer, solid) each: site links that record the answer on the account
    (actions.py) when the site is set up, else replies whose subject carries the alert ID and whose first
    line is the decision. None when neither is possible."""
    site = [actions.link(aid, a) for _, a, _ in choices]
    if all(site):
        hrefs = site
    elif reply_to:
        subj = quote(f"Re: [StormGlass {aid}]")
        hrefs = [f"mailto:{reply_to}?subject={subj}&body={quote(actions.ANSWERS[a] + (' ' if a == 'modified' else ''))}"
                 for _, a, _ in choices]
    else:
        return None
    return "".join(_button(label, href, solid) for (label, _, solid), href in zip(choices, hrefs))


def _site_buttons(aid: str) -> bool:
    """True when the answer buttons record on the account through the site (actions.py), not by email."""
    return actions.link(aid, "accepted") is not None


def _answer(aid: str, reply_to: str | None) -> list:
    """The proposal's answers. Text instructions only when there is no button to give."""
    how = Raw("Or just reply with <strong>ACCEPTED</strong>, <strong>DECLINED</strong> or <strong>MODIFIED 2</strong> "
              "(the lots you took), with your fill price if you like: <strong>ACCEPTED @ 7.05</strong>. "
              "Reply <strong>CLOSED</strong> later if you exit early.")
    buttons = answers(aid, [("I took it", "accepted", True), ("I passed", "declined", False), ("Took fewer", "modified", False)],
                      reply_to)
    if buttons is None:
        return [callout(how)]
    return [Raw(f'<table cellpadding="0" cellspacing="0" style="margin:22px 0 0 0"><tr>{buttons}</tr></table>')]


def _why(res: ScanResult) -> str:
    p, r = res.best.position, res.best.risk
    if p.strategy in res.preferred and len(res.ranked) > 1:
        return f"The market is trending up, which favors the {p.label()}."
    if len(res.ranked) == 1:
        return f"The only trade that fit your limits today ({r.ann_return_bp:.1f}% a year expected on buying power)."
    return (f"Best expected return of the {len(res.ranked)} trades that fit your limits "
            f"({r.ann_return_bp:.1f}% a year on buying power).")


def reply_address(env=os.environ) -> str | None:
    return env.get("SPX_QUANT_SMTP_FROM") or env.get("SPX_QUANT_SMTP_USER") or None


def alert_html(res: ScanResult, aid: str, created_ts: datetime, prev: dict | None = None,
               reply_to: str | None = None, top: list = ()) -> str:
    """The HTML twin of alert.render (prev=None) or alert.render_unchanged (prev = the alert repeated)."""
    footer = _fine_print(res, created_ts)
    if res.kind != "proposal":
        what = KIND_TITLE.get(res.kind, "SCAN")
        title = "Do not enter today" if res.kind == "stand_down" else "No trade today"
        badge = "NO CHANGE" if prev else what
        why = ("The market says wait. Here is why:" if res.kind == "stand_down"
               else "StormGlass could not get data it trusts, so it is not advising. Here is why:")
        sub = f"Unchanged since {prev['alert_id']}" if prev else why
        return page(badge, BADGE.get(badge, MUTED), aid, title, sub, [Raw('<div style="height:12px"></div>'),
                    bullets(res.reasons)], footer, preheader=res.reasons[0] if res.reasons else "", top=top)

    c = res.best
    p, s, r = c.position, c.sized, c.risk
    lots = f"{s.contracts} lot{'' if s.contracts == 1 else 's'}"
    title = f"Sell {lots} of the {p.ticker.lstrip('_')} {p.label()}"
    sub = f"Expires {p.exp:%a %b} {p.exp.day} ({p.dte} days)"
    move = r.assumptions.get("worst_case_move")
    numbers = tiles([
        ("You collect", money(p.credit * s.contracts), f"${p.credit:,.0f} per lot" if s.contracts > 1 else "up front"),
        ("Profit odds", f"{r.pop:.0%}", "model estimate"),
        ("Worst case", money(r.worst_case), f"if the index drops {abs(move):.0%} fast" if move else "stress test"),
    ])
    why = {"worst case": "stay inside your worst-case limit", BOOK_NOTE: "fit your remaining buying power"}
    cut = ""
    if s.bp_contracts > s.contracts and s.limited_by in why:
        cut = f" Cut from {s.bp_contracts} to {s.contracts} lot{'' if s.contracts == 1 else 's'} to {why[s.limited_by]}."
    uses = small(f"Uses ${s.bp_total:,.0f} of your ${s.cap:,.0f} buying power.{cut}")
    limit = f"<strong>${limit_price({'credit_per_lot': p.credit}):.2f}</strong>"
    if _site_buttons(aid):   # the site asks for the fill price, and says what to do with it
        gtc = callout(Raw(f"<strong>Then set your take-profit.</strong> At your broker, place a good-till-canceled (GTC) order "
                          f"to buy the position back at {limit}, half the credit. StormGlass watches the price and asks you "
                          f"if it filled."))
    else:
        gtc = callout(Raw(f"<strong>Then set your take-profit.</strong> At your broker, place a good-till-canceled (GTC) order "
                          f"to buy the position back at {limit}, half the credit. StormGlass watches the price and asks you "
                          f"if it filled. Got a different fill? Use half of it as the limit and add it to your answer: "
                          f"<strong>ACCEPTED @ 7.05</strong>."))
    preview = f"Collect {_money(p.credit * s.contracts)}, {r.pop:.0%} odds, worst case {_money(r.worst_case)}"
    reply_to = reply_to if reply_to is not None else reply_address()
    buttons = _answer(aid, reply_to)
    tappable = "<a " in "".join(buttons)
    if prev:
        return page("NO CHANGE", BLUE, aid, f"Still stands: {title[0].lower()}{title[1:]}",
                    f"Same proposal as {prev['alert_id']}  ·  {sub}",
                    [numbers, section("The order"), _order(c), uses, gtc] + buttons, footer, preheader=preview, top=top,
                    answers=tappable, below="Today's proposal")
    parts = [numbers] + _zone(res) + [section("The order"), _order(c), uses, gtc] + buttons
    parts += [section("Why this trade"), note(_why(res))]
    return page("PROPOSAL", GREEN, aid, title, sub, parts, footer, preheader=preview, top=top, answers=tappable,
                below="Today's proposal")
