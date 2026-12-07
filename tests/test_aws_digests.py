"""The AWS-only Monday outlook (cloud/sched/digests.py): every opted-in site user, once per date."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "cloud" / "sched"), str(ROOT / "deploy" / "cloud")]
HAVE_MOTO = all(importlib.util.find_spec(m) for m in ("boto3", "moto"))


class Mail:
    def __init__(self):
        self.sent, self.html = [], []

    def __call__(self, to):
        mail = self

        class C:
            def send(self, *message):
                mail.sent.append((to, message[0]))
                mail.html.append(message[2] if len(message) > 2 else "")
        return C()


@unittest.skipUnless(HAVE_MOTO, "pip install -r cloud/requirements-dev.txt")
class AwsDigestTest(unittest.TestCase):
    def setUp(self):
        from moto import mock_aws
        self.env = mock.patch.dict(os.environ, {"USERS_TABLE": "u", "LOG_BUCKET": "logs-test", "AWS_DEFAULT_REGION": "us-east-2",
                                                "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x"})
        self.env.start()
        self.aws = mock_aws()
        self.aws.start()
        import boto3
        boto3.client("dynamodb").create_table(TableName="u", BillingMode="PAY_PER_REQUEST",
                                              AttributeDefinitions=[{"AttributeName": "email", "AttributeType": "S"}],
                                              KeySchema=[{"AttributeName": "email", "KeyType": "HASH"}])
        t = boto3.resource("dynamodb").Table("u")
        t.put_item(Item={"email": "a@example.com", "digest_book": "paper"})
        t.put_item(Item={"email": "b@example.com", "monday_email": False})
        t.put_item(Item={"email": "c@example.com"})
        boto3.client("ssm").put_parameter(Name="/stormglass/actions/key", Value="k" * 32, Type="SecureString")
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket="logs-test", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        import logdoc
        from spx_quant import mark, pipeline, store
        from tests.helpers import MARK_TIME, PARAMS, pm150, replay
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "log.db")
            conn = store.connect(db)
            pipeline.scan(conn, replay(), pm150(), PARAMS, "13:25", send=False)
            mark.run(conn, replay(MARK_TIME), PARAMS)
            conn.close()
            logdoc.dump(db, str(Path(tmp) / "log.sql"))
            self.s3.upload_file(str(Path(tmp) / "log.sql"), "logs-test", "logs/a@example.com.sql")
        import digests
        self.d = digests

    def tearDown(self):
        self.aws.stop()
        self.env.stop()

    def test_sends_to_opted_in_users_with_a_log_once_per_date(self):
        mail = Mail()
        out = self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=mail)
        self.assertEqual((out["sent"], out["no_log"], out["already_sent"], out["failed"]), (1, 1, 0, []))
        self.assertEqual([to for to, _ in mail.sent], ["a@example.com"])
        again = self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=mail)
        self.assertEqual((again["sent"], again["already_sent"], len(mail.sent)), (0, 1, 1))

    def test_the_pilot_gets_them_before_saving_settings_and_only_once_after(self):
        import boto3
        boto3.client("ssm").put_parameter(Name="/stormglass/pilot/email", Value="Pilot@Example.com", Type="SecureString")
        self.s3.copy_object(Bucket="logs-test", Key="logs/pilot@example.com.sql",
                            CopySource={"Bucket": "logs-test", "Key": "logs/a@example.com.sql"})
        mail = Mail()
        self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=mail)
        self.assertEqual(sorted(to for to, _ in mail.sent), ["a@example.com", "pilot@example.com"])
        boto3.client("ssm").put_parameter(Name="/stormglass/pilot/email", Value="a@example.com", Type="SecureString", Overwrite=True)
        self.assertEqual([u["email"] for u in self.d.users("monday")].count("a@example.com"), 1)

    def test_a_pilot_address_it_may_not_read_fails_the_run_after_the_site_users_got_theirs(self):
        # the permission sat on the wrong function: AccessDenied was read as "no pilot" and two digests went to nobody
        from botocore.exceptions import ClientError
        denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized to perform ssm:GetParameter"}}, "GetParameter")
        mail = Mail()
        with mock.patch.object(self.d, "pilot_email", side_effect=denied):
            with self.assertRaises(RuntimeError) as failed:
                self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=mail)
            with self.assertRaises(ClientError):
                self.d.users("monday")
        self.assertIn("pilot email: ClientError", str(failed.exception))
        self.assertEqual([to for to, _ in mail.sent], ["a@example.com"])

    def test_only_a_missing_pilot_parameter_means_no_pilot(self):
        import boto3
        from botocore.exceptions import ClientError
        self.assertEqual(self.d.pilot_email(), "")                       # nothing stored: fine, no pilot
        denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetParameter")
        with mock.patch.object(boto3, "client") as client:
            client.return_value.get_parameter.side_effect = denied
            with self.assertRaises(ClientError):
                self.d.pilot_email()

    def test_digest_buttons_open_the_site_as_the_recipient(self):
        from urllib.parse import unquote
        from spx_quant import actions
        build = lambda *a: ("subject", "text", actions.link("A1", "filled"))   # what digest.py's buttons call
        mail = Mail()
        with mock.patch.dict(os.environ, {"STORMGLASS_SITE_URL": "https://site.example/"}), mock.patch.object(self.d.digest, "build", build):
            self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=mail)
        link = mail.html[0]
        self.assertTrue(link and link.startswith("https://site.example/?act="), link)
        self.assertEqual(actions.verify("k" * 32, unquote(link.split("?act=")[1]), self.d.clock.now_utc())["u"], "a@example.com")
        self.assertNotIn("STORMGLASS_USER", os.environ)

    def test_a_pilot_without_a_log_fails_the_run(self):
        import boto3
        boto3.client("ssm").put_parameter(Name="/stormglass/pilot/email", Value="pilot@example.com", Type="SecureString")
        with self.assertRaises(RuntimeError) as e:
            self.d.handler({"kind": "monday", "day": "2026-09-28"}, None, channel=Mail())
        self.assertIn("pilot@example.com: no log", str(e.exception))

    def test_unknown_kind_sends_nothing(self):
        mail = Mail()
        self.assertIn("error", self.d.handler({"kind": "weekly"}, None, channel=mail))
        self.assertEqual(mail.sent, [])


if __name__ == "__main__":
    unittest.main()
