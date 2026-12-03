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


CARD = """<!DOCTYPE html><html><head><meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"></head><body style="margin:0;padding:0;background-color:#08111f">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#08111f" style="background-color:#08111f;background-image:linear-gradient(180deg,#1d3558 0%,#0d1a30 38%,#08111f 100%)"><tr><td align="center" style="padding:26px 12px 34px 12px;background-image:radial-gradient(ellipse 980px 600px at 88% -150px,rgba(159,192,238,0) 261px,rgba(159,192,238,0.24) 262px,rgba(159,192,238,0) 263px,rgba(159,192,238,0) 317px,rgba(159,192,238,0.23) 318px,rgba(159,192,238,0) 319px,rgba(242,197,126,0) 351px,rgba(242,197,126,0.27) 352px,rgba(242,197,126,0) 353px,rgba(159,192,238,0) 419px,rgba(159,192,238,0.20) 420px,rgba(159,192,238,0) 421px,rgba(159,192,238,0) 491px,rgba(159,192,238,0.19) 492px,rgba(159,192,238,0) 493px,rgba(242,197,126,0) 534px,rgba(242,197,126,0.22) 535px,rgba(242,197,126,0) 536px,rgba(159,192,238,0) 609px,rgba(159,192,238,0.16) 610px,rgba(159,192,238,0) 611px,rgba(159,192,238,0) 689px,rgba(159,192,238,0.15) 690px,rgba(159,192,238,0) 691px,rgba(242,197,126,0) 741px,rgba(242,197,126,0.17) 742px,rgba(242,197,126,0) 743px,rgba(159,192,238,0) 829px,rgba(159,192,238,0.12) 830px,rgba(159,192,238,0) 831px,rgba(159,192,238,0) 924px,rgba(159,192,238,0.11) 925px,rgba(159,192,238,0) 926px,rgba(242,197,126,0) 984px,rgba(242,197,126,0.12) 985px,rgba(242,197,126,0) 986px,rgba(159,192,238,0) 1089px,rgba(159,192,238,0.08) 1090px,rgba(159,192,238,0) 1091px,rgba(159,192,238,0) 1199px,rgba(159,192,238,0.07) 1200px,rgba(159,192,238,0) 1201px,rgba(242,197,126,0) 1274px,rgba(242,197,126,0.07) 1275px,rgba(242,197,126,0) 1276px,rgba(159,192,238,0) 1399px,rgba(159,192,238,0.04) 1400px,rgba(159,192,238,0) 1401px)">
<table role="presentation" width="440" cellpadding="0" cellspacing="0" style="width:100%;max-width:440px;font-family:'Instrument Sans','Avenir Next','Segoe UI',-apple-system,BlinkMacSystemFont,Helvetica,Arial,sans-serif;color:#111c2f">
<tr><td style="padding:0 6px 20px 6px;font-family:'IBM Plex Mono',ui-monospace,Menlo,Consolas,monospace;color:#f7eedb;font-size:13px;font-weight:500;letter-spacing:4.4px">STORMGLASS</td></tr>
<tr><td bgcolor="#fffdf8" style="padding:30px 26px 30px 26px;background-color:#fffdf8;border-radius:14px">
<div style="font-family:Fraunces,'Iowan Old Style','Palatino Linotype',Palatino,Georgia,serif;font-size:26px;line-height:31px;font-weight:600;letter-spacing:-.2px">Your sign-in code</div>
<div style="margin:18px 0 0 0;padding:18px 0;background-color:#f4efe3;border-radius:12px;text-align:center;font-family:'IBM Plex Mono',ui-monospace,Menlo,Consolas,monospace;font-size:34px;line-height:40px;font-weight:500;letter-spacing:10px">__CODE__</div>
<div style="margin:18px 0 0 0;font-size:15px;line-height:22px">Type it on the sign-in page. It works for 10 minutes.</div>
<div style="margin:6px 0 0 0;font-size:12px;line-height:17px;color:#636a77">If you didn't try to sign in, ignore this email. Nobody can get in without the code.</div>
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
