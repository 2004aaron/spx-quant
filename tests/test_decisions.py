"""Decisions (US-10) and sizing against remaining buying power (US-13)."""
import unittest
from dataclasses import replace
from datetime import timedelta

from spx_quant import decisions, pipeline, store
from spx_quant.alert import sizing_notes
from spx_quant.decisions import DecisionError, Held
from spx_quant.engine import run_scan
from spx_quant.profile import validate
from spx_quant.sizing import BOOK_WORST, size
from spx_quant.synthetic import SyntheticSource
from tests.helpers import EOD, MARK_TIME, PARAMS, memdb, pm150, replay


class DecisionTest(unittest.TestCase):
    def setUp(self):
        self.conn = memdb()
        self.aid = pipeline.scan(self.conn, replay(), pm150(), PARAMS, "13:25", send=False).alert["alert_id"]

    def test_us10_ac1_feedback_is_stored_with_the_alert(self):
        self.assertEqual(decisions.record(self.conn, self.aid, "declined", EOD, "too close to the FOMC"), "recorded")
        h = decisions.history(self.conn, self.aid)
        self.assertEqual((h[0]["decision"], h[0]["reason"], h[0]["source"]), ("declined", "too close to the FOMC", "cli"))

    def test_us10_ac2_unknown_identifier_is_rejected_and_nothing_stored(self):
        with self.assertRaises(DecisionError):
            decisions.record(self.conn, "2026-01-01-2026-02-13", "accepted", EOD)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 0)

    def test_stand_downs_cannot_be_accepted(self):
        conn = memdb()
        sd = pipeline.scan(conn, SyntheticSource(35.0, "contango"), pm150(), PARAMS, send=False).alert
        with self.assertRaises(DecisionError):
            decisions.record(conn, sd["alert_id"], "accepted", EOD)

    def test_modified_needs_a_size_and_closed_needs_a_taken_position(self):
        with self.assertRaises(DecisionError):
            decisions.record(self.conn, self.aid, "modified", EOD)
        with self.assertRaises(DecisionError):
            decisions.record(self.conn, self.aid, "closed", EOD)
        decisions.record(self.conn, self.aid, "modified", EOD, contracts=2)
        self.assertEqual(decisions.record(self.conn, self.aid, "closed", EOD + timedelta(days=3)), "recorded")
        self.assertEqual(decisions.latest(self.conn, self.aid)["decision"], "closed")

    def test_an_email_reply_is_recorded_once(self):
        d, n = decisions.parse_reply("Modified 3 - only had room for three")
        self.assertEqual((d, n), ("modified", 3))
        self.assertEqual(decisions.record(self.conn, self.aid, d, EOD, "x", n, "email", ref="gmail-1"), "recorded")
        self.assertEqual(decisions.record(self.conn, self.aid, d, EOD, "x", n, "email", ref="gmail-1"), "duplicate")
        self.assertIsNone(decisions.parse_reply("sounds good"))

    def test_held_positions_count_at_the_size_taken_until_closed_or_settled(self):
        decisions.record(self.conn, self.aid, "modified", EOD, contracts=2)
        a = store.get_alert(self.conn, self.aid)
        stress = round(abs(a["risk"]["worst_case"]) * 2 / a["contracts"], 2)    # the stated worst case, at the 2 lots held
        self.assertEqual(decisions.held(self.conn, EOD + timedelta(hours=1)), [Held(self.aid, 2, round(a["bp_per_lot"] * 2, 2), stress)])
        self.assertEqual(decisions.held(self.conn, EOD - timedelta(hours=1)), [])
        decisions.record(self.conn, self.aid, "closed", EOD + timedelta(days=1))
        self.assertEqual(decisions.held(self.conn, EOD + timedelta(days=2)), [])


class RemainingBuyingPowerTest(unittest.TestCase):
    """US-13 acceptance criteria, with the proposal's own numbers."""

    def setUp(self):
        self.prof = validate(150_000, "portfolio", 0.08, 2)     # $12,000 cap allows 3 x $3,300
        self.whole = replace(pm150(), book_bp_cap_pct=1.0, book_worst_case_pct=1.0)   # the proposal's numbers count against all of net liq

    def test_us13_ac2_sized_down_for_remaining_buying_power(self):
        s = size(self.prof, 3_300.00, 0.0, 100.0, available=9_000.00)
        self.assertEqual((s.bp_contracts, s.contracts, s.bp_total, s.limited_by), (3, 2, 6_600.00, "remaining buying power"))

    def test_us13_ac3_exactly_enough_is_allowed(self):
        self.assertEqual(size(self.prof, 3_300.00, 0.0, 100.0, available=3_300.00).contracts, 1)

    def test_us13_ac4_nothing_fits_gives_the_reason(self):
        s = size(self.prof, 3_300.00, 0.0, 100.0, available=2_000.00)
        self.assertFalse(s.ok)
        self.assertEqual(s.reasons, ["insufficient buying power: $2,000 available, $3,300 needed"])

    def test_us13_ac1_open_positions_reduce_what_is_available(self):
        held = [Held("2026-10-01-2026-11-13", 4, 60_000.00), Held("2026-10-05-2026-11-20", 2, 40_000.00)]
        res = run_scan(replay(), self.whole, PARAMS, EOD, held=held)
        note = next(n for n in res.notes if n.startswith("remaining buying power"))
        self.assertIn("$50,000 of the $150,000 whole-book cap (100% of $150,000 net liq)", note)
        self.assertIn("after 2 open positions", note)
        self.assertIn("2026-10-01-2026-11-13 x4 ($60,000)", note)
        self.assertEqual(res.outcome, "proposal")

    def test_engine_stands_down_when_nothing_fits_what_is_left(self):
        res = run_scan(replay(), self.whole, PARAMS, EOD, held=[Held("x", 30, 148_000.00)])
        self.assertEqual(res.outcome, "stand_down")
        self.assertTrue(res.reasons[0].startswith("insufficient buying power: $2,000 available, $"), res.reasons)

    def test_pipeline_uses_decisions_on_file(self):
        conn = memdb()
        first = pipeline.scan(conn, replay(), pm150(), PARAMS, "13:25", send=False).alert
        decisions.record(conn, first["alert_id"], "accepted", EOD + timedelta(seconds=30))
        second = pipeline.scan(conn, replay(MARK_TIME), pm150(), PARAMS, "13:25", send=False)
        self.assertTrue(any(n.startswith("remaining buying power") for n in second.result.notes))


class WholeBookTest(unittest.TestCase):
    """The limits on everything taken together: half of net liq in buying power, 30% in summed stress loss."""

    def setUp(self):
        self.prof = validate(150_000, "portfolio", 0.08, 2)     # per trade: $12,000 and $7,500. Whole book: $75,000 and $45,000

    def test_buying_power_held_counts_against_half_of_net_liq(self):
        res = run_scan(replay(), pm150(), PARAMS, EOD, held=[Held("x", 12, 66_000.00)])     # $9,000 left: one $5,428.73 lot, not two
        self.assertEqual((res.outcome, res.best.sized.contracts, res.best.sized.limited_by), ("proposal", 1, "remaining buying power"))
        note = next(n for n in res.notes if n.startswith("remaining buying power"))
        self.assertIn("$9,000 of the $75,000 whole-book cap (50% of $150,000 net liq)", note)

    def test_a_full_book_stands_down_and_says_which_limit(self):
        held = [Held("2026-10-01-2026-11-13", 4, 60_000.00), Held("2026-10-05-2026-11-20", 2, 40_000.00)]   # $100,000 of a $150,000 account
        res = run_scan(replay(), pm150(), PARAMS, EOD, held=held)
        self.assertEqual((res.outcome, res.codes), ("stand_down", ["insufficient_bp"]))
        self.assertTrue(res.reasons[0].startswith("insufficient buying power: $0 available, $"), res.reasons)
        self.assertIn("50% whole-book limit", res.reasons[0])

    def test_summed_worst_case_sizes_down_then_stops(self):
        s = size(self.prof, 3_300.00, 0.0, 100.0, 2_000.00, worst_room=5_000.00)
        self.assertEqual((s.bp_contracts, s.contracts, s.worst_total, s.limited_by), (3, 2, 4_000.00, BOOK_WORST))
        self.assertEqual(sizing_notes(s), ["Sized down from 3 to 2 lots to keep your open trades inside the whole-book worst-case limit."])
        s = size(self.prof, 3_300.00, 0.0, 100.0, 2_000.00, worst_room=1_500.00)
        self.assertEqual((s.ok, s.codes), (False, ["over_book_worst"]))
        self.assertEqual(s.reasons, ["whole-book worst case: $1,500 of room left, $2,000 needed"])
        self.assertIsNone(size(self.prof, 3_300.00, 0.0, 100.0, 2_000.00).worst_room)       # nothing held: not tracked

    def test_engine_stands_down_on_the_summed_worst_case(self):
        res = run_scan(replay(), pm150(), PARAMS, EOD, held=[Held("x", 6, 30_000.00, 44_000.00)])   # $1,000 of the $45,000 left
        self.assertEqual((res.outcome, res.codes), ("stand_down", ["book_worst_case"]))
        self.assertTrue(res.reasons[0].startswith("whole-book worst case: $1,000 of room left, $"), res.reasons)
        self.assertIn("30% whole-book limit", res.reasons[0])

    def test_under_both_limits_the_proposal_is_unchanged(self):
        alone = run_scan(replay(), pm150(), PARAMS, EOD)
        res = run_scan(replay(), pm150(), PARAMS, EOD, held=[Held("x", 4, 20_000.00, 14_000.00)])
        self.assertEqual((res.best.position.label(), res.best.sized.contracts, res.best.sized.bp_total),
                         (alone.best.position.label(), alone.best.sized.contracts, alone.best.sized.bp_total))


if __name__ == "__main__":
    unittest.main()
