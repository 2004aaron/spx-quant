"""The shadow logs on AWS (cloud/shadow): both logs move through the bucket, a missing log is never a fresh start."""
import gzip
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "cloud" / "shadow")]
HAVE_MOTO = all(importlib.util.find_spec(m) for m in ("boto3", "moto"))
REC = json.load(gzip.open(ROOT / "tests" / "data" / "cboe-2026-09-28-close.json.gz"))


class Feed:
    """The tastytrade source's interface, answered from the recorded Cboe session."""
    def __init__(self, *_):
        self.wanted = set()

    def want(self, syms):
        self.wanted |= set(syms)

    def chain_payload(self, t):
        return REC["chains"][t]

    def quote_payload(self, s):
        return REC["curve"][s]

    def history_text(self):
        return None


@unittest.skipUnless(HAVE_MOTO, "pip install -r cloud/requirements-dev.txt")
class ShadowTest(unittest.TestCase):
    def setUp(self):
        from moto import mock_aws
        self.env = mock.patch.dict(os.environ, {"LOG_BUCKET": "logs-test", "AWS_DEFAULT_REGION": "us-east-2",
                                                "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x"})
        self.env.start()
        self.aws = mock_aws()
        self.aws.start()
        import boto3
        for k in ("client_secret", "refresh_token"):
            boto3.client("ssm").put_parameter(Name=f"/stormglass/tastytrade/{k}", Value="v", Type="SecureString")
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket="logs-test", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        import handler
        self.h = handler
        mock.patch.object(handler, "TastytradeSource", Feed).start()
        mock.patch("spx_quant.clock.now_utc", return_value=datetime(2026, 9, 28, 21, 30, tzinfo=timezone.utc)).start()

    def tearDown(self):
        mock.patch.stopall()
        self.aws.stop()
        self.env.stop()

    def log(self, key):
        return [json.loads(l) for l in self.s3.get_object(Bucket="logs-test", Key=key)["Body"].read().decode().splitlines()]

    def test_both_logs_open_once_and_note_the_source_once(self):
        for _, key in self.h.LOGS:
            self.s3.put_object(Bucket="logs-test", Key=key, Body=b"")
        self.h.handler({}, None)
        self.h.handler({}, None)
        a, b = self.log("shadow/shadow-log.jsonl"), self.log("shadow/shadow-log-funded.jsonl")
        for entries in (a, b):
            self.assertEqual([e["kind"] for e in entries].count("note"), 1)
            self.assertEqual([e["kind"] for e in entries].count("open"), 1)
        self.assertEqual(a[1]["trade"]["strategy"], "strangle")   # no price history: trend unknown
        self.assertGreaterEqual(b[1]["contracts"], 1)
        self.assertIn("account", [e["kind"] for e in b])

    def test_a_missing_log_is_an_error(self):
        from botocore.exceptions import ClientError
        with self.assertRaises(ClientError):
            self.h.handler({}, None)

    def test_a_closed_market_logs_nothing(self):
        with mock.patch("spx_quant.clock.now_utc", return_value=datetime(2026, 11, 26, 21, 30, tzinfo=timezone.utc)):
            self.assertEqual(self.h.handler({}, None)["skipped"], "market closed")


if __name__ == "__main__":
    unittest.main()
