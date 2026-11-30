"""Signed one-tap answers: an email button opens the settings site with a token naming the user, the alert
and the answer, so a tap records the decision on the account instead of drafting an email.

A token is base64url(JSON payload) + "." + HMAC-SHA256 of that part, keyed with STORMGLASS_ACTION_KEY. The
page shows what the token says and asks for one more tap (mail scanners open links, they don't press
buttons); the site's API checks the signature and the expiry and queues the answer; the runner records it
with the same code as an email reply (`reply ID TEXT`), so take-profit fills and the KR counts are unchanged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta
from urllib.parse import quote

from . import clock

ANSWERS = {"accepted": "ACCEPTED", "declined": "DECLINED", "modified": "MODIFIED", "closed": "CLOSED",
           "filled": "FILLED", "not_filled": "NOT FILLED"}
DAYS = 60   # a proposal runs 45 to 75 days; a CLOSED tap can come late


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _mac(key: str, body: str) -> str:
    return hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


def sign(key: str, user: str, alert_id: str, answer: str, now: datetime) -> str:
    if answer not in ANSWERS:
        raise ValueError(f"unknown answer {answer!r}")
    body = _b64(json.dumps({"u": user, "a": alert_id, "d": answer, "x": int((now + timedelta(days=DAYS)).timestamp())},
                           separators=(",", ":")).encode())
    return f"{body}.{_mac(key, body)}"


def verify(key: str, token: str, now: datetime) -> dict:
    """The payload {u, a, d, x}, or ValueError for a token that is forged, damaged, unknown or expired."""
    body, _, mac = (token or "").partition(".")
    if not body or not hmac.compare_digest(_mac(key, body), mac):
        raise ValueError("this link is not valid")
    p = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if p.get("d") not in ANSWERS or not p.get("u") or not p.get("a"):
        raise ValueError("this link is not valid")
    if now.timestamp() > p.get("x", 0):
        raise ValueError("this link has expired; reply to the email instead")
    return p


def text(answer: str, contracts: int | None = None, price: float | None = None) -> str:
    """The reply text the answer stands for: 'ACCEPTED', 'MODIFIED 2 @ 7.05', 'FILLED'."""
    out = ANSWERS[answer] + (f" {contracts}" if answer == "modified" else "")
    return out + (f" @ {price:.2f}" if price is not None and answer in ("accepted", "modified", "closed") else "")


def link(alert_id: str, answer: str, now: datetime | None = None, env=os.environ) -> str | None:
    """The site link for one button, or None when the site, the key or the user is not set (then email it is)."""
    site, key, user = (env.get(k, "").strip() for k in ("STORMGLASS_SITE_URL", "STORMGLASS_ACTION_KEY", "STORMGLASS_USER"))
    if not (site and key and user):
        return None
    return f"{site.rstrip('/')}/?act={quote(sign(key, user, alert_id, answer, now or clock.now_utc()))}"
