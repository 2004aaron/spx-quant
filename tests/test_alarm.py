"""The failure email (cloud/sched/alarm.py): Lambda's on-failure record becomes one email to the pilot."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "cloud" / "sched"), str(Path(__file__).resolve().parents[1] / "deploy" / "cloud")]

RECORD = {"timestamp": "2026-12-07T21:25:41.100Z",
          "requestContext": {"functionArn": "arn:aws:lambda:us-east-2:1:function:stormglass-runner:$LATEST",
                             "condition": "RetriesExhausted", "approximateInvokeCount": 1},
          "requestPayload": {"mode": "13:25"},
          "responsePayload": {"errorType": "RuntimeError", "errorMessage": "13:25 run on 2026-12-07: pilot: daily: SMTPAuthenticationError"}}


class AlarmTest(unittest.TestCase):
    def test_a_failed_run_is_emailed_to_the_pilot(self):
        import alarm
        sent = []

        class C:
            def __init__(self, to):
                self.to = to

            def send(self, subject, body):
                sent.append((self.to, subject, body))
        with mock.patch.object(alarm, "pilot_email", return_value="pilot@example.com"), mock.patch.object(alarm, "smtp_channel", C):
            alarm.handler(RECORD, None)
        (to, subject, body), = sent
        self.assertEqual((to, subject), ("pilot@example.com", "[StormGlass] Run failed: stormglass-runner (13:25)"))
        self.assertIn("SMTPAuthenticationError", body)
        self.assertIn('payload {"mode": "13:25"}', body)

    def test_a_timeout_names_the_condition(self):
        import alarm
        subject, body = alarm.message({**RECORD, "responsePayload": None, "requestContext": {**RECORD["requestContext"], "condition": "TimedOut"}})
        self.assertIn("TimedOut", body)


if __name__ == "__main__":
    unittest.main()
