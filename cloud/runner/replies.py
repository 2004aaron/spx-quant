"""Record the pilot's decisions from email replies (US-10) by reading Gmail over IMAP.

    replies.main(PROFILE, DB)      (SPX_QUANT_SMTP_USER and SPX_QUANT_SMTP_PASSWORD in the environment)

Reads mail since October 1, 2026 whose subject has "[StormGlass", skips the alerts themselves
(body starts with "STORMGLASS |"), and passes the first line of each reply to
`spx_quant reply ID TEXT --ref MESSAGE-ID`. The engine ignores a reply it already recorded and
rejects one that isn't a decision, so running this every day is safe. FILLED / NOT FILLED answer a
take-profit touch the same way. Only messages from the user's own address count.
"""
from __future__ import annotations

import email
import imaplib
import json
import os
import re
import subprocess
import sys
from email.policy import default
from email.utils import parseaddr
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def first_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        return "" if s.startswith(">") or (s.startswith("On ") and s.endswith("wrote:")) else s
    return ""


def main(profile: str, db: str) -> str:
    user, password = os.environ.get("SPX_QUANT_SMTP_USER"), os.environ.get("SPX_QUANT_SMTP_PASSWORD")
    if not (user and password):
        return "no mail credentials; replies skipped"
    owner = json.loads(Path(profile).read_text())["email_to"].lower()
    log = []
    since = "01-Oct-2026"
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as m:
        m.login(user, password)
        m.select('"[Gmail]/All Mail"', readonly=True)
        _, found = m.search(None, f'(SINCE {since} SUBJECT "[StormGlass")')
        seen = 0
        for num in found[0].split():
            _, parts = m.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(parts[0][1], policy=default)
            body = msg.get_body(preferencelist=("plain",))
            text = body.get_content() if body else ""
            if text.lstrip().startswith("STORMGLASS |") or parseaddr(str(msg["From"] or ""))[1].lower() != owner:
                continue
            aid = re.search(r"\[StormGlass ([^\]\s]+)\]", str(msg["Subject"] or ""))
            line = first_line(text)
            if not aid or not line:
                continue
            seen += 1
            r = subprocess.run([sys.executable, "-m", "spx_quant", "--profile", profile, "--db", db, "reply",
                                aid.group(1), line, "--ref", str(msg["Message-ID"] or "").strip()],
                               cwd=ROOT, capture_output=True, text=True)
            out = (r.stdout or r.stderr).strip().splitlines()
            log.append(f"reply to {aid.group(1)}: {line[:40]!r} -> {out[-1] if out else r.returncode}")
    return "\n".join(log + [f"{seen} reply message(s) checked"])
