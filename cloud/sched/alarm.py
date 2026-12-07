"""Emails the pilot when a scheduled run fails: the on-failure destination of the runner, digests and shadow Lambdas.

Lambda sends this function a record of any asynchronous run that raised, timed out or ran out of memory, after
its retries. Without it a failed run shows up only in CloudWatch, which is how the December 4 and 7 digests
went missing unnoticed.
"""
from __future__ import annotations

import json

from digests import pilot_email, smtp_channel


def message(record: dict) -> tuple[str, str]:
    ctx, req, res = record.get("requestContext", {}), record.get("requestPayload") or {}, record.get("responsePayload") or {}
    fn = ctx.get("functionArn", "?").split(":")[6] if ctx.get("functionArn", "").count(":") >= 6 else ctx.get("functionArn", "?")
    what = req.get("mode") or req.get("kind") or "after close"
    error = res.get("errorMessage") or ctx.get("condition", "unknown failure")
    subject = f"[StormGlass] Run failed: {fn} ({what})"
    body = "\n".join([
        f"{fn} failed on its {what} run at {record.get('timestamp', '?')}.",
        f"Condition: {ctx.get('condition', '?')}, after {ctx.get('approximateInvokeCount', '?')} attempt(s).",
        "", "Error:", str(error)[:3000], "",
        "Logs are saved before a run reports a failure, so nothing already recorded is lost.",
        f"Run it again from stormglass-ops: site.yml, action invoke, function {fn}, payload {json.dumps(req)}.",
    ])
    return subject, body


def handler(event, context):
    to = pilot_email()
    if not to:
        raise RuntimeError(f"no /stormglass/pilot/email to tell: {json.dumps(event)[:2000]}")
    subject, body = message(event)
    smtp_channel(to).send(subject, body)
    return {"sent": subject}
