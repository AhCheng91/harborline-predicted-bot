"""Regression tests for the v2 risk guards in strategy.py and bot.py."""

import datetime as dt
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bot  # noqa: E402
import strategy as S  # noqa: E402
from tests.test_bot_flow import FakeTime, FakeVenue  # noqa: E402

COMMIT8 = "abcd1234"


class EvaluateFamilyTest(unittest.TestCase):
    def test_default_signal_time_uses_0955_and_ignores_1000(self):
        daily = [("2026-12-24", 100.0, 101.0)]
        bars = [
            ("09:30", 101.5, 101.7, 101.3, 101.4),
            ("09:35", 101.4, 101.6, 101.2, 101.5),
            ("09:55", 101.5, 101.8, 101.1, 101.2),  # r30 negative here
            ("10:00", 101.2, 102.1, 101.2, 102.0),  # would make r30 positive
        ]
        c = S.evaluate_family("TQQQ", "SQQQ", daily, bars)
        self.assertEqual(c["grade"], "B")
        self.assertEqual(c["reading_time"], "09:55")
        self.assertAlmostEqual(c["reading"], 101.2)
        # including the 10:00 bar would flip the grade to A
        c_all = S.evaluate_family("TQQQ", "SQQQ", daily, bars, signal_time="10:00")
        self.assertEqual(c_all["grade"], "A")

    def test_opening_range_from_day_open(self):
        daily = [("2026-12-24", 100.0, 101.0)]
        bars = [
            ("09:30", 101.5, 101.7, 101.3, 101.4),
            ("09:35", 101.4, 101.6, 101.2, 101.5),
            ("09:55", 101.5, 101.8, 101.1, 101.2),
            ("10:00", 101.2, 102.1, 101.2, 102.0),
        ]
        c = S.evaluate_family("TQQQ", "SQQQ", daily, bars)
        self.assertAlmostEqual(c["opening_range"], (101.8 - 101.1) / 101.5)

    def test_returns_none_when_no_bar_within_window(self):
        daily = [("2026-12-24", 100.0, 101.0)]
        self.assertIsNone(S.evaluate_family(
            "TQQQ", "SQQQ", daily, [("10:00", 101.5, 101.6, 101.4, 101.5)]))


class PlanForDayTest(unittest.TestCase):
    def _cand(self, fam="A", grade="B", r30=0.01, opening_range=0.0):
        return {"family": fam, "bull": "B" + fam, "bear": "S" + fam,
                "symbol": "B" + fam, "z": 3 if grade == "A" else 1,
                "grade": grade, "r30": r30, "gap": 0.0,
                "opening_range": opening_range}

    def test_grade_b_below_range_threshold_keeps_full_sleeve(self):
        plan = S.plan_for_day([self._cand(opening_range=0.03999)], 100000.0)
        self.assertEqual(plan["grade"], "B")
        self.assertEqual(plan["legs"][0]["n_slices"], 4)
        self.assertAlmostEqual(plan["target_notional"], 96000.0)

    def test_grade_b_at_range_threshold_caps_to_two_slices(self):
        plan = S.plan_for_day([self._cand(opening_range=0.04)], 100000.0)
        self.assertEqual(plan["legs"][0]["n_slices"], 2)
        self.assertAlmostEqual(plan["target_notional"], 48000.0)

    def test_grade_b_wide_range_caps_to_two_slices(self):
        plan = S.plan_for_day([self._cand(opening_range=0.08)], 100000.0)
        self.assertEqual(plan["legs"][0]["n_slices"], 2)
        self.assertAlmostEqual(plan["target_notional"], 48000.0)

    def test_grade_b_range_zero_disables_cap(self):
        plan = S.plan_for_day([self._cand(opening_range=0.08)], 100000.0,
                              params={"grade_b_range": 0})
        self.assertEqual(plan["legs"][0]["n_slices"], 4)
        self.assertAlmostEqual(plan["target_notional"], 96000.0)

    def test_grade_a_never_capped(self):
        plan = S.plan_for_day([self._cand(grade="A", opening_range=0.5)], 100000.0)
        self.assertEqual(plan["grade"], "A")
        self.assertEqual(plan["legs"][0]["n_slices"], 4)

    def test_candidate_dict_not_mutated(self):
        c = self._cand(opening_range=0.04)
        before = dict(c)
        S.plan_for_day([c], 100000.0)
        self.assertEqual(c, before)
        self.assertNotIn("n_slices", c)
        self.assertNotIn("target_notional", c)

    def test_rejects_slice_frac_above_quarter(self):
        self.assertIsNone(S.plan_for_day([self._cand(grade="A")], 100000.0,
                                         params={"slice_frac": 0.3}))

    def test_rejects_gross_above_two_with_two_grade_a(self):
        two_a = [self._cand(fam="A", grade="A", r30=0.03),
                 self._cand(fam="B", grade="A", r30=0.02)]
        self.assertIsNone(S.plan_for_day(two_a, 100000.0,
                                         params={"sleeve_slices": 5}))

    def test_small_sleeve_on_grade_b_gives_24_percent(self):
        plan = S.plan_for_day([self._cand(opening_range=0.0)], 100000.0,
                              params={"sleeve_slices": 1})
        self.assertEqual(plan["legs"][0]["n_slices"], 1)
        self.assertAlmostEqual(plan["slice_notional"], 24000.0)
        self.assertAlmostEqual(plan["target_notional"], 24000.0)


class NextStopTest(unittest.TestCase):
    def test_never_lowers_existing_stop(self):
        for px in (107.0, 105.0, 0.0, float("nan")):
            self.assertEqual(S.next_stop(100.0, 110.0, 106.70, px), 106.70)

    def test_arms_at_lock_boundary(self):
        self.assertEqual(S.next_stop(100.0, 101.999, 95.0, 102.0), 95.0)
        self.assertEqual(S.next_stop(100.0, 102.0, 95.0, 102.0), 98.94)
        self.assertEqual(S.next_stop(1.05, 1.071, 0.99, 1.071), 1.03)


class KillSwitchTest(unittest.TestCase):
    def test_includes_equality(self):
        self.assertTrue(S.kill_switch_hit(95000.0, 100000.0))
        self.assertFalse(S.kill_switch_hit(95000.01, 100000.0))


class BuildCandidatesTest(unittest.TestCase):
    def test_skips_family_with_only_premarket_bar(self):
        orig = {n: getattr(bot, n) for n in ("daily_history", "intraday_bars")}

        def daily_history(symbol, today_et, days=12):
            return [("2026-12-24", 50.0, 51.0)]

        def intraday_bars(symbol, today_et):
            return [("09:25", 51.5, 51.6, 51.4, 51.5)]

        bot.daily_history = daily_history
        bot.intraday_bars = intraday_bars
        try:
            self.assertEqual(bot.build_candidates("2026-12-28", "09:55"), [])
        finally:
            for n, f in orig.items():
                setattr(bot, n, f)


class GradeBWideRangeFlowTest(unittest.TestCase):
    def setUp(self):
        self.fc = FakeTime()
        self._orig_time = bot.time
        bot.time = self.fc
        self.addCleanup(setattr, bot, "time", self._orig_time)

        self.venue = FakeVenue({
            "TQQQ": 52.0, "SQQQ": 30.0, "SOXL": 40.0, "SOXS": 37.0,
            "UPRO": 127.0, "SPXU": 36.0, "TNA": 49.5, "TZA": 50.5,
            "TECL": 99.0, "TECS": 65.0, "MSTU": 5.62, "MSTZ": 8.5,
            "TSLL": 9.94, "TSLZ": 7.97, "NVDL": 11.67, "NVDQ": 10.34,
            "BITX": 6.23, "SBIT": 72.86})

        self._orig = {n: getattr(bot, n) for n in
                      ("daily_history", "intraday_bars", "latest_price")}
        self.addCleanup(self._restore)

        self.cfg = json.loads(json.dumps(bot.DEFAULT_CFG))
        self.cfg["commit8"] = COMMIT8
        self.cfg["params"] = dict(S.PARAMS)
        self.st = {"seq": 0, "days": {}, "instruments": {}}
        self.day = "2026-12-28"

        def daily_history(symbol, today_et, days=12):
            return [("2026-12-24", 50.0, 51.0)] if symbol == "TQQQ" else []

        def intraday_bars(symbol, today_et):
            if symbol != "TQQQ":
                return []
            return [
                ("09:30", 51.5, 53.6, 51.4, 51.6),
                ("09:35", 51.6, 53.8, 51.5, 51.7),
                ("09:40", 51.7, 53.9, 51.6, 51.8),
                ("09:45", 51.8, 54.0, 51.7, 51.9),
                ("09:50", 51.9, 54.1, 51.8, 52.0),
                ("09:55", 52.0, 54.2, 51.3, 51.3),
            ]

        def latest_price(symbol):
            return self.venue.price(symbol)

        bot.daily_history = daily_history
        bot.intraday_bars = intraday_bars
        bot.latest_price = latest_price

    def _restore(self):
        for n, f in self._orig.items():
            setattr(bot, n, f)

    def test_grade_b_wide_range_day(self):
        ds = bot.day_state(self.st, self.day)
        ds["day_open_equity"] = 100000.0
        ds["entry_time"] = "10:05"
        alerts = []
        et = dt.datetime(2026, 12, 28, 10, 5)

        out = bot.do_entry(self.venue, self.st, self.cfg, self.day, ds, et, alerts)
        plan = out["plan"]
        self.assertEqual(plan["grade"], "B")
        self.assertEqual(plan["legs"][0]["symbol"], "TQQQ")
        self.assertEqual(plan["legs"][0]["n_slices"], 2)
        self.assertAlmostEqual(plan["legs"][0]["target_notional"], 48000.0)
        self.assertAlmostEqual(plan["target_notional"], 48000.0)

        self.assertEqual(len(out["entry_orders"]), 2)
        for o in out["entry_orders"]:
            self.assertTrue(o["ok"])

        self.assertIn("TQQQ", self.venue.pos)
        pos_qty = self.venue.pos["TQQQ"]["qty"]
        self.assertAlmostEqual(pos_qty * 52.0, 48000.0, delta=600)

        self.assertIn("TQQQ", ds["stops"])
        self.assertEqual(ds["stops"]["TQQQ"]["status"], "accepted")
        self.assertAlmostEqual(ds["stops"]["TQQQ"]["qty"], pos_qty, places=9)

        bot.do_flatten(self.venue, self.st, self.cfg, self.day, ds, alerts)
        self.assertEqual(self.venue.pos, {})


if __name__ == "__main__":
    unittest.main()
