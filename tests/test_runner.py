"""The AWS runner (cloud/runner/runner.py): who gets scanned, the lock, parallel mode and where logs are saved."""
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "cloud" / "runner"), str(ROOT / "deploy" / "cloud")]
HAVE_MOTO = all(importlib.util.find_spec(m) for m in ("boto3", "moto"))
DAY = "2026-09-28"
NOON = datetime(2026, 9, 28, 20, 25, tzinfo=timezone.utc)   # 13:25 PT


@unittest.skipUnless(HAVE_MOTO, "pip install -r cloud/requirements-dev.txt")
class RunnerTest(unittest.TestCase):
    def setUp(self):
        from moto import mock_aws
        self.env = mock.patch.dict(os.environ, {"USERS_TABLE": "u", "LOG_BUCKET": "logs-test", "AWS_DEFAULT_REGION": "us-east-2",
                                                "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "PARALLEL": ""})
        self.env.start()
        self.aws = mock_aws()
        self.aws.start()
        import boto3
        boto3.client("dynamodb").create_table(TableName="u", BillingMode="PAY_PER_REQUEST",
                                              AttributeDefinitions=[{"AttributeName": "email", "AttributeType": "S"}],
                                              KeySchema=[{"AttributeName": "email", "KeyType": "HASH"}])
        t = boto3.resource("dynamodb").Table("u")
        t.put_item(Item={"email": "a@example.com", "net_liq": 150000, "margin_type": "portfolio"})
        t.put_item(Item={"email": "b@example.com"})   # invited, never saved settings
        ssm = boto3.client("ssm")
        for k, v in (("smtp/user", "bot@example.com"), ("smtp/password", "p"), ("tastytrade/client_secret", "s"),
                     ("tastytrade/refresh_token", "r"), ("pilot/email", "Pilot@Example.com"), ("pilot/net_liq", "150000")):
            ssm.put_parameter(Name=f"/stormglass/{k}", Value=v, Type="SecureString")
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket="logs-test", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        import logdoc
        from spx_quant import pipeline, store
        from tests.helpers import PARAMS, pm150, replay
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "log.db")
            conn = store.connect(db)
            pipeline.scan(conn, replay(), pm150(), PARAMS, "10:30", send=False)
            conn.close()
            logdoc.dump(db, str(Path(tmp) / "log.sql"))
            self.s3.upload_file(str(Path(tmp) / "log.sql"), "logs-test", "logs/a@example.com.sql")
        import runner
        self.r = runner
        runner._s3 = runner._ssm = None
        self.calls = []

        def sg(user, *args):
            self.calls.append((user.key, args))
            if args[0] == "scan":
                from spx_quant import pipeline, profile as prof, store
                conn = store.connect(user.db)
                pipeline.scan(conn, replay(), prof.load(user.profile), PARAMS, args[2], send=False)
                conn.close()
            return ""
        self.sg = mock.patch.object(runner.User, "sg", sg)
        self.sg.start()
        self.now = mock.patch("spx_quant.clock.now_utc", return_value=NOON)
        self.now.start()
        for m in ("replies", "brokermarks", "daily", "autopilot"):
            mock.patch.object(getattr(runner, m), "main", return_value=f"{m} ran").start()

    def tearDown(self):
        mock.patch.stopall()
        self.aws.stop()
        self.env.stop()

    def keys(self, prefix):
        return sorted(o["Key"] for o in self.s3.list_objects_v2(Bucket="logs-test", Prefix=prefix).get("Contents", []))

    def test_users_are_site_rows_with_settings_then_the_pilot_then_the_autonomous_account(self):
        self.r.secrets()
        got = self.r.users()
        self.assertEqual([u["key"] for u in got], ["a@example.com", "pilot@example.com", "auto"])
        self.assertEqual(got[1]["profile"].email_to, "pilot@example.com")
        self.assertIsNone(got[2]["email"])

    def test_scan_saves_every_log_and_releases_the_lock(self):
        out = self.r.handler({"mode": "13:25"}, None)
        self.assertEqual(sorted(out["saved"]), ["a@example.com", "auto", "pilot@example.com"])
        self.assertEqual(self.keys("logs/"), ["logs/a@example.com.sql", "logs/auto.sql", "logs/pilot@example.com.sql"])
        self.assertEqual(self.keys("lock/"), [])
        scans = [(k, a) for k, a in self.calls if a[0] == "scan"]
        self.assertIn(("a@example.com", ("scan", "--slot", "13:25")), scans)
        self.assertIn(("auto", ("scan", "--slot", "13:25", "--no-send")), scans)
        self.assertIn(("a@example.com", ("mark",)), self.calls)
        self.assertEqual(os.environ["TASTYTRADE_REFRESH_TOKEN"], "r")

    def test_a_tapped_answer_is_recorded_like_a_reply_and_removed_once_saved(self):
        import json
        self.s3.put_object(Bucket="logs-test", Key="actions/a@example.com/site-1.json",
                           Body=json.dumps({"alert_id": "A1", "text": "DECLINED", "ref": "site-1", "at": "t"}).encode())
        self.r.handler({"mode": "actions"}, None)
        self.assertIn(("a@example.com", ("reply", "A1", "DECLINED", "--ref", "site-1", "--source", "site")), self.calls)
        self.assertEqual(self.keys("actions/"), [])
        self.assertEqual([k for k, a in self.calls if a[0] == "scan"], [])
        self.assertEqual(self.keys("logs/"), ["logs/a@example.com.sql"])   # only the user who tapped was loaded and saved

    def test_parallel_leaves_tapped_answers_for_the_live_runner(self):
        self.s3.put_object(Bucket="logs-test", Key="actions/a@example.com/site-1.json", Body=b'{"alert_id": "A1", "text": "DECLINED", "ref": "site-1"}')
        with mock.patch.dict(os.environ, {"PARALLEL": "true"}):
            self.r.handler({"mode": "10:30"}, None)
        self.assertEqual(self.keys("actions/"), ["actions/a@example.com/site-1.json"])

    def test_samples_are_built_like_the_real_emails_and_their_buttons_open_the_site(self):
        import boto3
        boto3.client("ssm").put_parameter(Name="/stormglass/actions/key", Value="k" * 32, Type="SecureString")
        sent = []

        class Mail:
            def __init__(self, to):
                self.to = to

            def send(self, subject, body, html=None):
                sent.append((self.to, subject, html or ""))
        with mock.patch("spx_quant.notify.EmailChannel", Mail), mock.patch.dict(os.environ, {"STORMGLASS_SITE_URL": "https://site.example/"}):
            out = self.r.handler({"mode": "samples"}, None)
        self.assertEqual(len(sent), 5)   # this log has no marks yet, so no daily P/L
        self.assertTrue(all(to == "a@example.com" and subject.startswith("[TEST] ") and html for to, subject, html in sent))
        self.assertIn("https://site.example/?act=", sent[0][2])   # the proposal
        self.assertIn("1 take-profit to confirm", sent[1][1])     # the end-of-day scan, as the 13:25 run sends it
        for s in ("It filled", "Not filled", "Today&#x27;s proposal", "I took it", "https://site.example/?act="):
            self.assertIn(s, sent[1][2])
        self.assertNotIn("mailto:", sent[0][2] + sent[1][2])
        self.assertEqual([subject.split("] ", 2)[-1].split(" 20")[0] for _, subject, _ in sent[2:]],
                         ["Monday outlook", "Friday close", "Weekly report, week ending"])
        self.assertEqual(out["to"], "a@example.com")
        self.assertEqual(self.keys("logs/"), ["logs/a@example.com.sql"])   # nothing saved

    def test_a_slot_already_logged_is_not_scanned_again(self):
        self.r.handler({"mode": "10:30"}, None)
        self.assertNotIn(("a@example.com", ("scan", "--slot", "10:30")), self.calls)
        self.assertIn(("auto", ("scan", "--slot", "10:30", "--no-send")), self.calls)

    def test_parallel_sends_nothing_and_leaves_the_live_logs_alone(self):
        before = self.s3.get_object(Bucket="logs-test", Key="logs/a@example.com.sql")["Body"].read()
        with mock.patch.dict(os.environ, {"PARALLEL": "true"}):
            self.r.handler({"mode": "13:25"}, None)
        self.assertEqual(self.s3.get_object(Bucket="logs-test", Key="logs/a@example.com.sql")["Body"].read(), before)
        self.assertEqual(self.keys("logs/"), ["logs/a@example.com.sql"])
        self.assertIn(f"parallel/{DAY}/13:25/a@example.com.sql", self.keys("parallel/"))
        self.assertIn(f"parallel/{DAY}/13:25/run.txt", self.keys("parallel/"))
        self.assertTrue(all("--no-send" in a for _, a in self.calls if a[0] == "scan"))
        self.r.replies.main.assert_not_called()
        self.r.daily.main.assert_not_called()

    def test_a_held_lock_skips_a_check_and_a_stale_one_is_taken_over(self):
        self.s3.put_object(Bucket="logs-test", Key="lock/run", Body=b"x")
        with mock.patch("spx_quant.clock.now_utc", return_value=datetime(2026, 9, 28, 18, 5, tzinfo=timezone.utc)):
            self.assertEqual(self.r.handler({"mode": "check"}, None)["skipped"], "locked")
        with mock.patch.object(self.r, "LOCK_TTL", -1):
            self.assertTrue(self.r.lock(wait=False))

    def test_a_check_outside_market_hours_does_nothing(self):
        with mock.patch("spx_quant.clock.now_utc", return_value=datetime(2026, 9, 28, 23, 0, tzinfo=timezone.utc)):
            self.assertIn("outside", self.r.handler({"mode": "check"}, None)["skipped"])
        self.assertEqual(self.calls, [])

    def test_a_failed_save_fails_the_run(self):
        with mock.patch.object(self.r, "save", side_effect=OSError("disk")):
            with self.assertRaises(RuntimeError):
                self.r.handler({"mode": "10:30"}, None)
        self.assertEqual(self.keys("lock/"), [])

    def test_a_failed_step_fails_the_run_after_every_log_is_saved(self):
        self.r.daily.main.side_effect = OSError("smtp login refused")
        with self.assertRaises(RuntimeError) as e:
            self.r.handler({"mode": "13:25"}, None)
        self.assertIn("daily: OSError: smtp login refused", str(e.exception))
        self.assertEqual(self.keys("logs/"), ["logs/a@example.com.sql", "logs/auto.sql", "logs/pilot@example.com.sql"])
        self.assertEqual(self.keys("lock/"), [])

    def test_a_scan_that_exits_with_an_error_fails_the_run(self):
        real = self.r.User.sg

        def sg(user, *args):
            out = real(user, *args)
            if args[0] == "scan" and user.key == "pilot@example.com":
                user.rc = 1
                user.problems.append("scan --slot 13:25 exited with 1: delivery: failed")
            return out
        with mock.patch.object(self.r.User, "sg", sg), mock.patch.object(self.r.time, "sleep"):
            with self.assertRaises(RuntimeError) as e:
                self.r.handler({"mode": "13:25"}, None)
        self.assertIn("pilot@example.com: scan --slot 13:25 exited with 1", str(e.exception))

    def test_a_rejected_tap_is_kept_and_fails_the_run(self):
        self.s3.put_object(Bucket="logs-test", Key="actions/a@example.com/site-1.json",
                           Body=b'{"alert_id": "NOPE", "text": "ACCEPTED", "ref": "site-1", "at": "t"}')
        real = self.r.User.sg

        def sg(user, *args):
            out = real(user, *args)
            user.rc = 2 if args[0] == "reply" else 0
            return "rejected: no alert NOPE" if args[0] == "reply" else out
        with mock.patch.object(self.r.User, "sg", sg):
            with self.assertRaises(RuntimeError) as e:
                self.r.handler({"mode": "actions"}, None)
        self.assertIn("rejected: no alert NOPE", str(e.exception))
        self.assertEqual(self.keys("actions/"), [])
        self.assertEqual(self.keys("rejected/"), ["rejected/actions/a@example.com/site-1.json"])

    def test_a_scan_slot_skipped_on_the_lock_fails_but_a_check_does_not(self):
        with mock.patch.object(self.r, "lock", return_value=False):
            with self.assertRaises(RuntimeError):
                self.r.handler({"mode": "10:30"}, None)
            with mock.patch("spx_quant.clock.now_utc", return_value=datetime(2026, 9, 28, 18, 5, tzinfo=timezone.utc)):
                self.assertEqual(self.r.handler({"mode": "check"}, None)["skipped"], "locked")

    def test_a_crashed_scan_does_not_count_as_logged(self):
        from spx_quant import profile as prof, store
        u = self.r.User(0, {"key": "x", "email": None, "profile": prof.validate(150000.0, "portfolio", 0.5, None, "none", "")},
                        Path(tempfile.mkdtemp()), False)
        conn = store.connect(u.db)
        store.insert(conn, "scan", slot="10:30", market_date=DAY, started_ts=NOON, outcome="error")
        conn.close()
        self.assertFalse(u.logged(DAY, "10:30"))


class CompareTest(unittest.TestCase):
    def test_same_scan_matches_and_a_different_size_does_not(self):
        import compare
        from spx_quant import pipeline, store
        from tests.helpers import PARAMS, pm150, replay
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "log.db")
            conn = store.connect(db)
            pipeline.scan(conn, replay(), pm150(), PARAMS, "13:25", send=False)
            conn.close()
            a = compare.scan(db, DAY, "13:25")
        self.assertEqual(a["outcome"], "proposal")
        self.assertTrue(compare.same(a, dict(a, credit=a["credit"] * 1.05)))
        self.assertFalse(compare.same(a, dict(a, contracts=a["contracts"] + 1)))


if __name__ == "__main__":
    unittest.main()
