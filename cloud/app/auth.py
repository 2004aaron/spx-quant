"""Email one-time-code sign-in: the three Cognito custom-auth triggers in one handler.

Cognito calls this function at each step of a CUSTOM_AUTH sign-in. Define decides what comes
next, Create makes a 6-digit code and emails it, Verify checks the answer. The code travels in
Cognito's private challenge parameters, so nothing is stored here. Only invited users exist in
the pool (admin-created), and an unknown email fails the same way a wrong code does.

Mail goes over the same Gmail SMTP account the alerts use; its user and app password are SSM
SecureString parameters under SMTP_PARAM (default /stormglass/smtp).
"""
from __future__ import annotations

import hmac
import os
import secrets
import smtplib
import ssl
from email.message import EmailMessage

MAX_TRIES = 3
_smtp: dict | None = None


def smtp_creds() -> dict:
    global _smtp
    if _smtp is None:
        import boto3
        prefix = os.environ.get("SMTP_PARAM", "/stormglass/smtp")
        got = boto3.client("ssm").get_parameters(Names=[f"{prefix}/user", f"{prefix}/password"], WithDecryption=True)
        _smtp = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in got["Parameters"]}
    return _smtp


CARD = """<!DOCTYPE html><html><body style="margin:0;padding:0;background-color:#eef1f5">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#eef1f5"><tr><td align="center" style="padding:24px 10px">
<table role="presentation" width="440" cellpadding="0" cellspacing="0" style="width:100%;max-width:440px;background-color:#ffffff;border:1px solid #d8dee4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;color:#1f2328">
<tr><td bgcolor="#13203a" style="padding:14px 24px;color:#ffffff;font-size:13px;font-weight:700;letter-spacing:3px">STORMGLASS</td></tr>
<tr><td style="padding:24px 24px 26px 24px">
<div style="font-size:20px;line-height:26px;font-weight:700">Your sign-in code</div>
<div style="margin:16px 0 0 0;padding:16px 0;background-color:#f6f8fa;border:1px solid #d8dee4;text-align:center;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:34px;line-height:40px;font-weight:700;letter-spacing:8px">__CODE__</div>
<div style="margin:16px 0 0 0;font-size:14px;line-height:20px">Type it on the sign-in page. It works for 10 minutes.</div>
<div style="margin:6px 0 0 0;font-size:12px;line-height:17px;color:#59636e">If you didn't try to sign in, ignore this email. Nobody can get in without the code.</div>
</td></tr></table></td></tr></table></body></html>"""


def code_message(code: str) -> tuple[str, str, str]:
    """(subject, plain text, HTML) of the sign-in email."""
    return (f"StormGlass sign-in code: {code}",
            f"Your StormGlass sign-in code is {code}.\n\nIt works for 10 minutes. If you didn't try to sign in, ignore this email.",
            CARD.replace("__CODE__", code))


def send_code(to: str, code: str) -> None:
    c = smtp_creds()
    msg = EmailMessage()
    subject, text, html = code_message(code)
    msg["Subject"], msg["From"], msg["To"] = subject, c["user"], to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(c["user"], c["password"])
        s.send_message(msg)


def define(event: dict) -> dict:
    req, res = event["request"], event["response"]
    session = req.get("session") or []
    res.update(issueTokens=False, failAuthentication=False)
    if req.get("userNotFound"):
        res["failAuthentication"] = True
    elif session and session[-1].get("challengeName") == "CUSTOM_CHALLENGE" and session[-1].get("challengeResult"):
        res["issueTokens"] = True
    elif len(session) >= MAX_TRIES:
        res["failAuthentication"] = True
    else:
        res["challengeName"] = "CUSTOM_CHALLENGE"
    return event


def create(event: dict, send=send_code) -> dict:
    req, res = event["request"], event["response"]
    prior = [s.get("challengeMetadata", "") for s in req.get("session") or [] if s.get("challengeName") == "CUSTOM_CHALLENGE"]
    code = prior[-1][5:] if prior and prior[-1].startswith("CODE-") else f"{secrets.randbelow(10**6):06d}"
    if not prior:
        send(req["userAttributes"]["email"], code)
    res.update(publicChallengeParameters={"delivery": "email"}, privateChallengeParameters={"code": code},
               challengeMetadata=f"CODE-{code}")
    return event


def verify(event: dict) -> dict:
    req = event["request"]
    answer = str(req.get("challengeAnswer", "")).strip()
    event["response"]["answerCorrect"] = hmac.compare_digest(answer, req["privateChallengeParameters"].get("code", ""))
    return event


STEPS = {"DefineAuthChallenge_Authentication": define, "CreateAuthChallenge_Authentication": create,
         "VerifyAuthChallengeResponse_Authentication": verify}


def handler(event, context):
    return STEPS[event["triggerSource"]](event)
