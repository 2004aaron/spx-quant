"""The two shadow logs on AWS: EventBridge Scheduler starts this Lambda on weekdays after the close.

Each log is one append-only JSONL file in the private bucket (shadow/shadow-log.jsonl, the SPX benchmark,
and shadow/shadow-log-funded.jsonl, the $150,000 XSP account). The run loads both, marks and opens on
tastytrade quotes (spx_quant.data.tastytrade, the engine's own feed) and writes them back. A missing log
is an error, never a fresh start, so a bad read can't replace the record. Days the market is shut log nothing.
The first run on tastytrade appends one `note` line saying where the quotes come from from then on.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import benchmark
import funded
from spx_quant import clock
from spx_quant.data.tastytrade import TastytradeSource
from spx_quant.params import load_params

LOGS = (("benchmark", "shadow/shadow-log.jsonl"), ("funded", "shadow/shadow-log-funded.jsonl"))
NOTE = ("quotes from tastytrade's real-time REST API from here on (IV and delta from the engine's Black-Scholes); "
        "Cboe's delayed-quote CDN refused every request from 2026-11-20, so Nov 20 to the day before this line are missing")


def secrets() -> None:
    import boto3
    got = boto3.client("ssm").get_parameters_by_path(Path="/stormglass/tastytrade", WithDecryption=True)["Parameters"]
    v = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in got}
    os.environ.update({"TASTYTRADE_CLIENT_SECRET": v["client_secret"], "TASTYTRADE_REFRESH_TOKEN": v["refresh_token"],
                       "TASTYTRADE_CACHE_DIR": "/tmp/tastytrade"})


def handler(event, context):
    import boto3
    s3, bucket = boto3.client("s3"), os.environ["LOG_BUCKET"]
    today = clock.market_date(clock.now_utc())
    if not clock.trading_day(today) and not (event or {}).get("force"):
        print(f"{today}: market closed; nothing logged")
        return {"date": today.isoformat(), "skipped": "market closed"}
    secrets()
    params, out = load_params(), {"date": today.isoformat()}
    for name, key in LOGS:
        mod = {"benchmark": benchmark, "funded": funded}[name]
        path = Path(tempfile.mkdtemp()) / "log.jsonl"
        s3.download_file(bucket, key, str(path))
        entries = benchmark.load(path)
        if not any(e["kind"] == "note" and "tastytrade" in e.get("note", "") for e in entries):
            benchmark.append(path, {"kind": "note", "date": today.isoformat(), "source": "tastytrade", "note": NOTE})
        benchmark.SOURCE = TastytradeSource(params, params.feed["timeout_seconds"])
        try:
            text = mod.run(path, today)
        finally:
            s3.upload_file(str(path), bucket, key)
        out[name] = text + "\n" + mod.report(benchmark.load(path))
        print(f"== {name}\n{out[name]}")
    return out
