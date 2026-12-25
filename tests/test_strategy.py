"""Offline unit checks for strategy.py (standard library only)."""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import strategy as S  # noqa: E402


def bars_from(open_px, reading, minutes=6):
    """Six 5-minute bars labelled 09:30..09:55: the 09:30 bar opens at `open_px`
    and the 09:55 bar closes at `reading`."""
    labels = ["09:30", "09:35", "09:40", "09:45", "09:50", "09:55"][:minutes]
    out = []
    prev = open_px
    for i, lab in enumerate(labels):
        px = open_px + (reading - open_px) * (i + 1) / minutes
        bar_open = open_px if i == 0 else prev
        out.append((lab, bar_open, max(px, bar_open) * 1.001, min(px, bar_open) * 0.999, px))
        prev = px
    return out


class EvaluateFamilyTest(unittest.TestCase):
    def test_all_three_votes_positive_is_grade_a_long_bull(self):
        # prior session up (+2%), gap up (+0.5%), first 30 min up (+1.5%)
        daily = [("2026-12-24", 100.0, 102.0)]
        bars = bars_from(102.51, 104.0)
        c = S.evaluate_family("TQQQ", "SQQQ", daily, bars)
        self.assertEqual(c["z"], 3)
        self.assertEqual(c["grade"], "A")
        self.assertEqual(c["symbol"], "TQQQ")
        self.assertAlmostEqual(c["prev_oc"], 0.02, places=6)
        self.assertAlmostEqual(c["gap"], 0.005, places=6)
        self.assertAlmostEqual(c["r30"], 104.0 / 102.51 - 1, places=6)

    def test_all_three_votes_negative_is_grade_a_inverse(self):
        daily = [("2026-12-24", 100.0, 98.0)]          # prior session down
        bars = bars_from(97.5, 96.0)                    # gap down and still falling
        c = S.evaluate_family("SOXL", "SOXS", daily, bars)
        self.assertEqual(c["z"], -3)
        self.assertEqual(c["grade"], "A")
        self.assertEqual(c["symbol"], "SOXS")

    def test_majority_only_is_grade_b(self):
        daily = [("2026-12-24", 100.0, 102.0)]          # up
        bars = bars_from(102.02, 101.5)                 # tiny gap up, r30 down
        c = S.evaluate_family("TQQQ", "SQQQ", daily, bars)
        self.assertEqual(c["z"], 1)
        self.assertEqual(c["grade"], "B")
        self.assertEqual(c["symbol"], "TQQQ")

    def test_missing_data_returns_none(self):
        self.assertIsNone(S.evaluate_family("TQQQ", "SQQQ", [], bars_from(10, 11)))
        self.assertIsNone(S.evaluate_family("TQQQ", "SQQQ", [("2026-12-24", 10, 11)], []))


class RankingAndPlanTest(unittest.TestCase):
    def _cand(self, fam, r30, z):
        return {"family": fam, "bull": "B" + fam, "bear": "S" + fam,
                "symbol": ("B" + fam) if z > 0 else ("S" + fam),
                "z": z, "grade": S.grade_of(z), "r30": r30, "gap": 0.0}

    def test_rank_prefers_largest_absolute_impulse(self):
        ranked = S.rank_candidates([
            self._cand("A", 0.01, 1), self._cand("B", -0.03, -3), self._cand("C", 0.02, 3)])
        self.assertEqual([c["family"] for c in ranked], ["B", "C", "A"])

    def test_plan_grade_a_single_candidate_takes_one_0_96x_sleeve(self):
        plan = S.plan_for_day(S.rank_candidates([self._cand("A", 0.03, 3)]), 100000.0)
        self.assertEqual(plan["grade"], "A")
        self.assertEqual(len(plan["legs"]), 1)
        self.assertEqual(plan["legs"][0]["n_slices"], 4)
        self.assertAlmostEqual(plan["slice_notional"], 24000.0)
        self.assertAlmostEqual(plan["legs"][0]["target_notional"], 96000.0)

    def test_plan_grade_a_two_candidates_get_two_sleeves(self):
        plan = S.plan_for_day(S.rank_candidates([
            self._cand("A", 0.03, 3), self._cand("B", 0.02, -3), self._cand("C", 0.01, 1)]),
            100000.0)
        self.assertEqual(plan["grade"], "A")
        self.assertEqual(len(plan["legs"]), 2)
        self.assertAlmostEqual(plan["legs"][0]["target_notional"], 96000.0)
        self.assertAlmostEqual(plan["legs"][1]["target_notional"], 96000.0)
        self.assertAlmostEqual(plan["target_notional"], 192000.0)

    def test_plan_caps_at_two_grade_a_legs(self):
        plan = S.plan_for_day(S.rank_candidates([
            self._cand("A", 0.04, 3), self._cand("B", 0.03, 3), self._cand("C", 0.02, -3)]),
            100000.0)
        self.assertEqual(len(plan["legs"]), 2)
        self.assertAlmostEqual(plan["target_notional"], 192000.0)

    def test_plan_grade_b_uses_top_candidate_only(self):
        plan = S.plan_for_day(S.rank_candidates([
            self._cand("A", 0.03, 1), self._cand("B", 0.01, -1)]), 100000.0)
        self.assertEqual(plan["grade"], "B")
        self.assertEqual(len(plan["legs"]), 1)
        self.assertEqual(plan["legs"][0]["family"], "A")
        self.assertAlmostEqual(plan["legs"][0]["target_notional"], 96000.0)

    def test_plan_grade_a_preferred_over_larger_grade_b(self):
        plan = S.plan_for_day(S.rank_candidates([
            self._cand("A", 0.08, 1), self._cand("B", 0.01, 3)]), 100000.0)
        self.assertEqual(plan["grade"], "A")
        self.assertEqual(plan["legs"][0]["family"], "B")

    def test_plan_never_exceeds_two_x_equity(self):
        plan = S.plan_for_day(S.rank_candidates([self._cand("A", 0.03, 3)]), 50000.0)
        self.assertLessEqual(plan["target_notional"], 50000.0 * 1.92 + 1e-6)

    def test_empty_ranking(self):
        self.assertIsNone(S.plan_for_day([], 100000.0))


class RiskMathTest(unittest.TestCase):
    def test_initial_stop_is_five_percent_below_entry(self):
        self.assertEqual(S.initial_stop(54.49), 51.76)  # 54.49*0.95=51.7655 -> floor cent

    def test_trailing_stop_ratchets_up_after_two_percent(self):
        entry, high, cur, px = 50.0, 53.0, 47.5, 53.0
        s = S.next_stop(entry, high, cur, px)
        self.assertAlmostEqual(s, 51.41)  # 53*0.97=51.41
        # without the +2% trigger the stop does not move
        s2 = S.next_stop(50.0, 50.5, 47.5, 50.5)
        self.assertAlmostEqual(s2, 47.5)

    def test_stop_never_above_current_price_cap(self):
        s = S.next_stop(50.0, 80.0, 47.5, 51.0)
        self.assertLessEqual(s, S.floor_cent(51.0 * 0.99))
        # it never moves down
        self.assertGreaterEqual(s, 47.5)

    def test_kill_switch(self):
        self.assertTrue(S.kill_switch_hit(94999.0, 100000.0))
        self.assertFalse(S.kill_switch_hit(95001.0, 100000.0))

    def test_order_qty_respects_increments(self):
        self.assertAlmostEqual(S.order_qty(24000, 54.49, 1e-9, 1e-9), 440.4477884933, places=6)
        q = S.order_qty(24000, 5.62, 1.0, 1.0)          # MSTU trades in whole shares
        self.assertEqual(q, 4270.0)
        self.assertEqual(S.order_qty(10, 1000.0, 1.0, 1.0), 0.0)  # below min_qty -> 0

    def test_slices_remaining(self):
        self.assertEqual(S.slices_remaining(190000, 192000, 100000), 2000.0)
        self.assertEqual(S.slices_remaining(191500, 192000, 100000), 0.0)  # inside the 2% floor


if __name__ == "__main__":
    unittest.main()
