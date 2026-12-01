"""Daily P/L email (cloud/runner/daily.py): the card and the text say the same thing, and it goes out as both."""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from spx_quant import digest, mark, pipeline, store
from tests.helpers import MARK_TIME, PARAMS, memdb, pm150, replay
from tests.test_digest import clone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloud" / "runner"))
import daily  # noqa: E402

D28 = date(2026, 9, 28)


class DailyTest(unittest.TestCase):
    def setUp(self):
        self.conn = memdb()
        a = pipeline.scan(self.conn, replay(), pm150(), PARAMS, "13:25", send=False).alert
        mark.run(self.conn, replay(MARK_TIME), PARAMS)
        clone(self.conn, a, 1, "2026-10-16", -3000.0, pnl=420.0, signal="profit_target")   # closed today at the target
        clone(self.conn, a, 2, "2026-10-23", -2000.0, pnl=-55.0)

    def test_card_and_text_carry_the_same_totals(self):
        subject, text, html = daily.body(self.conn, D28)
        self.assertEqual(subject, "[StormGlass] Paper book 2026-09-28: $365 (today +$365)")
        self.assertIn("Total P/L      $365   (today +$365)", text)
        for s in ("DAILY P/L", "+$365 today", "Paper book total +$365", "+$420", "1 win, 0 losses", "2 open positions",
                  "Closed today", "Open positions, closest to target first", "daily-2026-09-28", "never places orders"):
            self.assertIn(s, html)
        pos = digest.book(self.conn, D28, "paper")
        self.assertEqual(round(sum(p.pnl or 0 for p in pos)), 365)             # the card's rows add up to the headline

    def test_text_names_no_account_size_and_counts_from_the_logs_own_first_mark(self):
        text = daily.body(self.conn, D28)[1]
        self.assertIn("trading day 1 since 2026-09-28", text)
        self.assertNotIn("150,000", text)

    def test_inline_styles_only(self):
        html = daily.body(self.conn, D28)[2]
        for banned in ("<style", "class=", "<script", "background:"):
            self.assertNotIn(banned, html)

    def test_main_sends_both_bodies_once_per_market_date(self):
        import tempfile
        sent = []

        class Mail:
            def __init__(self, to):
                self.to = to

            def send(self, subject, body, html=None):
                sent.append((self.to, subject, body, html))
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "q.db"
            disk = store.connect(db)
            self.conn.backup(disk)
            disk.close()
            with mock.patch("spx_quant.notify.EmailChannel", Mail):
                self.assertIn("emailed", daily.main(str(db), "me@example.com", False))
                self.assertIn("already sent", daily.main(str(db), "me@example.com", False))
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][3].startswith("<!DOCTYPE html>"))
        self.assertTrue(sent[0][2].startswith("STORMGLASS | PAPER BOOK"))


if __name__ == "__main__":
    unittest.main()
