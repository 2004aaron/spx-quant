"""HTML email bodies: same facts as the plain text, inline styles only, nothing about other positions."""
import unittest
from datetime import timedelta
from unittest import mock

from spx_quant import decisions, htmlmail, notify, outbox, pipeline, store
from spx_quant.profile import validate
from spx_quant.synthetic import SyntheticSource
from tests.helpers import EOD, MARK_TIME, PARAMS, memdb, pm150, replay

EMAIL = validate(150_000, "portfolio", 0.08, 2, "email", "me@example.com")


class HtmlChannel:
    name, html = "fake", True

    def __init__(self):
        self.sent = []

    def send(self, subject, body, html=None):
        self.sent.append((subject, body, html))


class ProposalHtmlTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.ch = memdb(), HtmlChannel()
        self.alert = pipeline.scan(self.conn, replay(), EMAIL, PARAMS, "13:25", channel=self.ch, sleep=lambda s: None).alert
        self.html = self.alert["html"]

    def test_b_kr3_quotes_and_both_timestamps_in_the_html(self):
        for s in ("Output: 2026-09-28 13:25 PT", "Data as of: 2026-09-28 13:14 PT", "7,683.69", "VIX9D 14.39", "VIX3M 18.23"):
            self.assertIn(s, self.html)
        for leg in self.alert["legs"]:
            for s in (leg["sym"], f"{leg['bid']:.2f}", f"{leg['ask']:.2f}"):
                self.assertIn(s, self.html)

    def test_html_carries_the_headline_numbers_and_the_reply_instruction(self):
        risk = self.alert["risk"]
        for s in (self.alert["alert_id"], f"${self.alert['credit']:,.0f}", f"{risk['pop']:.0%}",
                  f"-${-risk['worst_case']:,.0f}", "ACCEPTED", "DECLINED", "MODIFIED", "never places orders"):
            self.assertIn(s, self.html)

    def test_answers_are_buttons_that_reply_with_the_id_and_decision(self):
        res = pipeline.scan(memdb(), replay(), EMAIL, PARAMS, "13:25", send=False).result
        html = htmlmail.alert_html(res, "A1", EOD, reply_to="bot@example.com")
        self.assertIn("mailto:bot@example.com?subject=Re%3A%20%5BStormGlass%20A1%5D&amp;body=ACCEPTED", html)
        self.assertNotIn("Or just reply", html)

    def test_inline_styles_only_so_mail_clients_keep_the_layout(self):
        for banned in ("<style", "class=", "<script", "background:"):
            self.assertNotIn(banned, self.html)

    def test_the_night_sea_carries_the_sites_pressure_lines_without_an_image(self):
        self.assertIn(f"background-image:{htmlmail.LINES}", self.html)
        self.assertNotIn("url(", self.html)

    def test_the_email_goes_out_with_both_bodies_and_the_text_stays_the_record(self):
        subject, body, html = self.ch.sent[0]
        self.assertEqual((body, html), (self.alert["text"], self.html))
        self.assertTrue(body.startswith("STORMGLASS | PROPOSAL"))

    def test_a_repeat_gets_the_short_no_change_card(self):
        again = pipeline.scan(self.conn, replay(MARK_TIME), EMAIL, PARAMS, "13:25", channel=self.ch, sleep=lambda s: None).alert
        self.assertEqual(again["repeat_of"], self.alert["alert_id"])
        self.assertIn("NO CHANGE", again["html"])
        self.assertIn(f"Same proposal as {self.alert['alert_id']}", again["html"])
        self.assertNotIn("Assumptions", again["html"])

    def test_other_open_positions_stay_out_of_both_bodies_and_in_the_log(self):
        decisions.record(self.conn, self.alert["alert_id"], "accepted", EOD + timedelta(seconds=30))
        rec = pipeline.scan(self.conn, replay(MARK_TIME), EMAIL, PARAMS, "13:25", send=False)
        self.assertTrue(any(n.startswith("remaining buying power") for n in rec.result.notes))
        for body in (rec.alert["text"], rec.alert["html"]):
            self.assertNotIn("open position", body)
            self.assertNotIn(f"{self.alert['alert_id']} x", body)
        detail = store.rows(self.conn, "SELECT detail FROM scan ORDER BY id DESC LIMIT 1")[0]["detail"]
        self.assertTrue(any("after 1 open position" in n for n in detail["notes"]))

    def test_a_layout_bug_costs_the_html_not_the_scan(self):
        conn = memdb()
        with mock.patch.object(htmlmail, "alert_html", side_effect=KeyError("boom")):
            rec = pipeline.scan(conn, replay(), EMAIL, PARAMS, "13:25", channel=self.ch, sleep=lambda s: None)
        self.assertEqual(rec.delivery, "delivered")
        self.assertIsNone(rec.alert["html"])
        self.assertEqual(self.ch.sent[-1][:2], (rec.alert["subject"], rec.alert["text"]))
        self.assertEqual(store.rows(conn, "SELECT kind FROM event")[0]["kind"], "html_failed")

    def test_gmail_outbox_carries_the_html(self):
        conn = memdb()
        gmail = validate(150_000, "portfolio", notify_channel="gmail", email_to="me@example.com")
        a = pipeline.scan(conn, replay(), gmail, PARAMS, "13:25", sleep=lambda s: None).alert
        self.assertEqual(outbox.pending(conn, PARAMS)[0]["html"], a["html"])


class OtherKindsTest(unittest.TestCase):
    def test_stand_down_card_gives_the_reasons(self):
        a = pipeline.scan(memdb(), SyntheticSource(35.0, "flat"), pm150(), PARAMS, "10:30", send=False).alert
        self.assertEqual(a["kind"], "stand_down")
        self.assertIn("STAND DOWN", a["html"])
        self.assertIn("Do not enter today", a["html"])
        self.assertIn(htmlmail.escape(a["reasons"][0]), a["html"])

    def test_smtp_message_is_multipart_with_text_first(self):
        env = {"SPX_QUANT_SMTP_HOST": "smtp.example.com", "SPX_QUANT_SMTP_USER": "u@example.com", "SPX_QUANT_SMTP_PASSWORD": "x"}
        with mock.patch.object(notify.smtplib, "SMTP") as smtp:
            notify.EmailChannel("me@example.com", env).send("s", "plain body", "<html><body>rich</body></html>")
        msg = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        self.assertEqual([p.get_content_type() for p in msg.iter_parts()], ["text/plain", "text/html"])


if __name__ == "__main__":
    unittest.main()


SITE = {"STORMGLASS_SITE_URL": "https://x.example/", "STORMGLASS_ACTION_KEY": "k" * 32, "STORMGLASS_USER": "me@example.com"}


class OneMainActionTest(unittest.TestCase):
    """An email shows one primary action: the answer buttons when it has them, the site button when it doesn't."""

    def proposal(self):
        return pipeline.scan(memdb(), replay(), EMAIL, PARAMS, "13:25", send=False).result

    def test_site_link_is_an_outlined_button_under_answer_buttons(self):
        with mock.patch.dict("os.environ", SITE):
            html = htmlmail.alert_html(self.proposal(), "A1", EOD)
        self.assertEqual(html.count("https://x.example/?act="), 3)   # I took it, I passed, Took fewer
        self.assertNotIn(f'bgcolor="{htmlmail.NAVY}" style="border-radius:10px"', html)   # no second solid button
        site = html.split('href="https://x.example/"')[1].split(">")[0]
        self.assertIn("padding:11px 16px", site)                     # a phone-size tap target, not a text link
        self.assertIn(f"background-color:{htmlmail.CARD}", site)

    def test_answer_buttons_wrap_on_a_phone(self):
        with mock.patch.dict("os.environ", SITE):
            html = htmlmail.alert_html(self.proposal(), "A1", EOD)
        row = html.split("https://x.example/?act=")[0].rsplit("<", 2)[1]   # what holds the first button
        self.assertTrue(row.startswith("div"), row)                  # three cells in one table row ran off a 390px screen

    def test_site_button_is_solid_when_it_is_the_only_action(self):
        with mock.patch.dict("os.environ", SITE):
            a = pipeline.scan(memdb(), SyntheticSource(35.0, "flat"), pm150(), PARAMS, "10:30", send=False).alert
        self.assertIn(f'bgcolor="{htmlmail.NAVY}" style="border-radius:10px"', a["html"])
        self.assertNotIn("?act=", a["html"])                         # nothing to answer on a stand-down

    def test_take_profit_note_never_asks_for_a_typed_reply_when_buttons_record_on_the_site(self):
        with mock.patch.dict("os.environ", SITE):
            html = htmlmail.alert_html(self.proposal(), "A1", EOD)
        for s in ("good-till-canceled (GTC)", "$4.05"):
            self.assertIn(s, html)
        for banned in ("ACCEPTED", "mailto:", "reply"):
            self.assertNotIn(banned, html)
        with mock.patch.dict("os.environ", {k: "" for k in SITE}):
            self.assertIn("ACCEPTED @ 7.05", htmlmail.alert_html(self.proposal(), "A1", EOD, reply_to="bot@example.com"))

    def test_take_profit_question_sits_above_a_labelled_proposal_with_one_rule_between(self):
        conn, ch = memdb(), HtmlChannel()
        a = pipeline.scan(conn, replay(), EMAIL, PARAMS, "13:25", send=False).alert
        decisions.record(conn, a["alert_id"], "accepted", EOD)
        store.insert(conn, "tp_check", alert_id=a["alert_id"], market_date="2026-09-28", ts=EOD, quote_ts=EOD, cost=3.95, limit_price=4.05, hit=1)
        with mock.patch.dict("os.environ", SITE):
            html = pipeline.scan(conn, replay(MARK_TIME), EMAIL, PARAMS, "13:25", channel=ch, sleep=lambda s: None).alert["html"]
        top, rest = html.split("Today&#x27;s proposal")
        self.assertIn("Did your take-profit fill?", top)
        self.assertEqual((top.count("?act="), rest.count("?act=")), (2, 3))   # It filled / Not filled, then the three answers
        self.assertNotIn(f"border-bottom:1px solid {htmlmail.LINE}", top.split("Hit your take-profit today")[1])

    def test_no_advice_says_it_is_a_data_problem_and_stand_down_says_the_market(self):
        na = pipeline.scan(memdb(), SyntheticSource(17.0, age_minutes=31), pm150(), PARAMS, "10:30", send=False).alert
        sd = pipeline.scan(memdb(), SyntheticSource(35.0, "flat"), pm150(), PARAMS, "10:30", send=False).alert
        self.assertIn("could not get data it trusts", na["html"])
        self.assertIn("The market says wait", sd["html"])


class SiteButtonTest(unittest.TestCase):
    def test_button_only_with_site_url(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"STORMGLASS_SITE_URL": "https://x.example/"}):
            self.assertIn('href="https://x.example/"', htmlmail.page("PROPOSAL", htmlmail.GREEN, "r", "t", "s", [], []))
        with mock.patch.dict("os.environ", {"STORMGLASS_SITE_URL": ""}):
            self.assertNotIn("Open StormGlass", htmlmail.page("PROPOSAL", htmlmail.GREEN, "r", "t", "s", [], []))
