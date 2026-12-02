"""Email buttons that record an answer on the account (spx_quant/actions.py), and the emails that carry them."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

from spx_quant import actions, htmlmail

NOW = datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc)
ENV = {"STORMGLASS_SITE_URL": "https://site.example/", "STORMGLASS_ACTION_KEY": "k" * 32, "STORMGLASS_USER": "me@example.com"}


class TokenTest(unittest.TestCase):
    def test_a_signed_answer_round_trips(self):
        p = actions.verify("key", actions.sign("key", "me@example.com", "2026-12-01-1030", "accepted", NOW), NOW)
        self.assertEqual((p["u"], p["a"], p["d"]), ("me@example.com", "2026-12-01-1030", "accepted"))

    def test_forged_changed_or_expired_tokens_are_refused(self):
        t = actions.sign("key", "me@example.com", "A1", "declined", NOW)
        body, mac = t.split(".")
        other = actions.sign("key", "you@example.com", "A1", "declined", NOW).split(".")[0]
        for bad in (actions.sign("other", "me@example.com", "A1", "declined", NOW), f"{other}.{mac}", body, "", "x.y"):
            with self.assertRaises(ValueError):
                actions.verify("key", bad, NOW)
        with self.assertRaises(ValueError):
            actions.verify("key", t, NOW + timedelta(days=actions.DAYS + 1))

    def test_answers_become_the_reply_text_the_engine_already_reads(self):
        self.assertEqual(actions.text("accepted"), "ACCEPTED")
        self.assertEqual(actions.text("modified", 2, 7.05), "MODIFIED 2 @ 7.05")
        self.assertEqual(actions.text("not_filled"), "NOT FILLED")
        self.assertEqual(actions.text("declined", price=3.0), "DECLINED")


class EmailButtonTest(unittest.TestCase):
    def test_buttons_open_the_site_when_it_is_set_up_and_reply_by_email_otherwise(self):
        choices = [("I took it", "accepted", True), ("I passed", "declined", False)]
        with mock.patch.dict(os.environ, ENV):
            row = htmlmail.answers("A1", choices, "bot@example.com")
        self.assertNotIn("mailto:", row)
        href = row.split('href="')[1].split('"')[0].replace("&amp;", "&")
        token = unquote(parse_qs(urlparse(href).query)["act"][0])
        self.assertEqual(actions.verify(ENV["STORMGLASS_ACTION_KEY"], token, datetime.now(timezone.utc))["d"], "accepted")
        with mock.patch.dict(os.environ, {"STORMGLASS_USER": ""}):
            self.assertIn("mailto:bot@example.com", htmlmail.answers("A1", choices, "bot@example.com"))
            self.assertIsNone(htmlmail.answers("A1", choices, None))


if __name__ == "__main__":
    unittest.main()
