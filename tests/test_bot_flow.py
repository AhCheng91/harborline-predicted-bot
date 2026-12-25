"""End-to-end tick flow against an in-memory fake venue (no network).

Drives bot.do_entry / do_manage / do_flatten with a fake predicted.gg venue and
synthetic Yahoo bars so the order tagging, slicing, stop placement, trailing
stop ratchet, kill switch and flatten paths are exercised before the open.
"""

import datetime as dt
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bot  # noqa: E402
import strategy as S  # noqa: E402

COMMIT8 = "abcd1234"


class FakeTime:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += float(s)


class FakeVenue:
    """Minimal in-memory predicted.gg: market orders fill instantly at `prices`."""

    def __init__(self, prices):
        self.prices = prices
        self.cash = 100000.0
        self.pos = {}           # sym -> {"qty": float, "avg_cost": float}
        self.orders = {}
        self.fills = []
        self._id = 0
        self.clock_time = "2026-12-28T15:05:00Z"

    # ----- pricing -------------------------------------------------------
    def price(self, sym):
        return float(self.prices.get(sym, 10.0))

    def equity(self):
        eq = self.cash
        for sym, p in self.pos.items():
            eq += p["qty"] * self.price(sym)
        return eq

    # ----- venue API -----------------------------------------------------
    def account(self):
        eq = self.equity()
        return {"equity": f"{eq:.2f}", "cash": f"{self.cash:.2f}",
                "buying_power": f"{2 * eq:.2f}"}

    def positions_api(self):
        return [{"symbol": s, "asset_class": "stock", "qty": f"{p['qty']:.9f}".rstrip("0").rstrip("."),
                 "avg_cost": f"{p['avg_cost']:.4f}", "mark_price": f"{self.price(s):.2f}"}
                for s, p in self.pos.items() if p["qty"] != 0]

    def place(self, body):
        self._id += 1
        oid = f"ord_{self._id}"
        o = dict(body)
        o["id"] = oid
        o["status"] = "accepted"
        o["filled_qty"] = "0"
        o["avg_fill_price"] = None
        if body["type"] == "market":
            sym = body["symbol"]
            qty = float(body["qty"])
            px = self.price(sym)
            if body["side"] == "buy":
                prev = self.pos.get(sym)
                if prev:
                    total = prev["qty"] * prev["avg_cost"] + qty * px
                    prev["qty"] += qty
                    prev["avg_cost"] = total / prev["qty"]
                else:
                    self.pos[sym] = {"qty": qty, "avg_cost": px}
                self.cash -= qty * px
            else:
                prev = self.pos.get(sym)
                if not prev or prev["qty"] < qty - 1e-9:
                    raise bot.ApiError(422, {"code": "order_refused", "message": "qty > position",
                                             "details": {"reason": "qty"}})
                prev["qty"] -= qty
                self.cash += qty * px
                if prev["qty"] <= 1e-9:
                    del self.pos[sym]
            o["status"] = "filled"
            o["filled_qty"] = str(body["qty"])
            o["avg_fill_price"] = f"{px:.2f}"
            self.fills.append({"order_id": oid, "symbol": sym, "side": body["side"],
                               "qty": body["qty"], "price": px, "tag": body["client_order_id"]})
        self.orders[oid] = o
        return {"order": o, "receipt": {"order_id": oid}}

    def order(self, oid):
        return self.orders[oid]

    def cancel(self, oid):
        o = self.orders.get(oid)
        if not o:
            raise bot.ApiError(404, {"code": "not_found", "message": "no order"})
        if o["status"] in ("filled", "cancelled", "rejected", "expired"):
            raise bot.ApiError(409, {"code": "conflict", "message": "final"})
        o["status"] = "cancelled"
        return o

    def open_orders(self):
        return [o for o in self.orders.values() if o["status"] in ("accepted", "partially_filled")]

    def positions(self):
        return self.positions_api()

    def instrument(self, symbol):
        inc = "1" if symbol == "MSTU" else "0.000000001"
        return {"price_increment": "0.01", "qty_increment": inc, "min_qty": inc}

    def window(self, handle):
        return {"gates": {"window_fills": len(self.fills)}, "summary": {}, "splits": [],
                "complete": False}

    def clock(self):
        return {"time": self.clock_time, "classes": []}

    # helpers used by the patched bot functions
    def positions_dict(self):
        return {s: {"symbol": s, "asset_class": "stock", "qty": p["qty"],
                    "avg_cost": p["avg_cost"]} for s, p in self.pos.items()}


def make_bars(open_px, path, labels=None):
    """Six 5-minute bars 09:30..09:55 following the given relative path."""
    labels = labels or ["09:30", "09:35", "09:40", "09:45", "09:50", "09:55"]
    out = []
    prev = open_px
    for i, lab in enumerate(labels):
        px = open_px * path[i]
        out.append((lab, prev if i else open_px, max(px, prev) * 1.001,
                    min(px, prev) * 0.999, px))
        prev = px
    return out


class BotFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hl-test-")
        self.fc = FakeTime()
        self._orig_time = bot.time
        bot.time = self.fc
        self.addCleanup(setattr, bot, "time", self._orig_time)

        self.venue = FakeVenue({"TQQQ": 52.0, "SQQQ": 30.0, "SOXL": 40.0, "SOXS": 37.0,
                                "UPRO": 127.0, "SPXU": 36.0, "TNA": 49.5, "TZA": 50.5,
                                "TECL": 99.0, "TECS": 65.0, "MSTU": 5.62, "MSTZ": 8.5,
                                "TSLL": 9.94, "TSLZ": 7.97, "NVDL": 11.67, "NVDQ": 10.34,
                                "BITX": 6.23, "SBIT": 72.86})
        # patch the data access functions used by bot
        self._orig = {n: getattr(bot, n) for n in
                      ("daily_history", "intraday_bars", "latest_price")}
        self.addCleanup(self._restore)

        self.cfg = json.loads(json.dumps(bot.DEFAULT_CFG))
        self.cfg["commit8"] = COMMIT8
        self.cfg["params"] = dict(S.PARAMS)
        self.st = {"seq": 0, "days": {}, "instruments": {}}
        self.day = "2026-12-28".replace("2026", "2026")  # keep literal

    def _restore(self):
        for n, f in self._orig.items():
            setattr(bot, n, f)

    # ---- data setup ------------------------------------------------------

    def _flat_day(self, sym, price):
        """A family whose three votes disagree: grade B only."""
        prev = ("2026-12-24", price, price)     # prev_oc = 0 -> sign -1
        bars = make_bars(price, [1.0, 1.0, 1.0, 1.0, 1.0, 1.001])   # gap 0 / r30 +0.1%
        return prev, bars

    def _install_data(self, a_symbol="TQQQ"):
        """Patch data: `a_symbol` gets a Grade A long signal, the rest grade B."""
        daily = {}
        bars = {}
        for fam, (bull, bear) in S.PAIRS.items():
            if bull == a_symbol:
                daily[bull] = [("2026-12-24", 50.0, 51.5)]      # prior session +3%
                bars[bull] = make_bars(51.6, [1.0, 1.01, 1.02, 1.025, 1.03, 1.04])
            else:
                d, b = self._flat_day(bull, self.venue.price(bull))
                daily[bull] = [d]
                bars[bull] = b

        def daily_history(symbol, today_et, days=12):
            return daily.get(symbol, [])

        def intraday_bars(symbol, today_et):
            return bars.get(symbol, [])

        def latest_price(symbol):
            return self.venue.price(symbol)

        bot.daily_history = daily_history
        bot.intraday_bars = intraday_bars
        bot.latest_price = latest_price

    # ---- tests -----------------------------------------------------------

    def test_full_day_flow_single_grade_a(self):
        self._install_data("TQQQ")
        ds = bot.day_state(self.st, self.day)
        ds["day_open_equity"] = 100000.0
        ds["entry_time"] = "10:05"
        alerts = []
        et = dt.datetime(2026, 12, 28, 10, 5)

        out = bot.do_entry(self.venue, self.st, self.cfg, self.day, ds, et, alerts)
        plan = out["plan"]
        self.assertEqual(plan["grade"], "A")
        self.assertEqual(len(plan["legs"]), 1)
        self.assertEqual(plan["legs"][0]["symbol"], "TQQQ")
        # 96k target in 24k slices -> 4 orders within the 270 s tick budget
        self.assertEqual(len(out["entry_orders"]), 4)
        for o in out["entry_orders"]:
            self.assertTrue(o["tag"].startswith(f"mf1.{COMMIT8}."))
            self.assertTrue(o["ok"])
        self.assertAlmostEqual(self.venue.pos["TQQQ"]["qty"] * 52.0, 96000.0, delta=600)
        # a stop order exists and only reduces the position
        self.assertIn("TQQQ", ds["stops"])
        self.assertEqual(ds["stops"]["TQQQ"]["status"], "accepted")
        self.assertLess(ds["stops"]["TQQQ"]["stop_price"], 52.0)
        self.assertEqual(alerts, [])

        # ---- manage tick: price up 4% -> trailing stop ratchets up ---------
        self.venue.prices["TQQQ"] = 54.2
        # refresh 5m bars so the session high reflects the move
        _dh, ib = bot.daily_history, bot.intraday_bars
        man = bot.do_manage(self.venue, self.st, self.cfg, self.day, ds,
                            dt.datetime(2026, 12, 28, 11, 30), alerts)
        self.assertIn("TQQQ", ds["stops"])
        self.assertGreater(ds["stops"]["TQQQ"]["stop_price"], 52.0 * 0.95)
        self.assertLessEqual(ds["stops"]["TQQQ"]["stop_price"], 54.2)

        # ---- flatten: sells everything, fills counted ---------------------
        flat = bot.do_flatten(self.venue, self.st, self.cfg, self.day, ds, alerts)
        self.assertEqual(self.venue.pos, {})
        self.assertGreaterEqual(len(self.venue.fills), 4)
        self.assertTrue(ds["phase_done"]["flatten"])
        # window_fills gate can be topped up by tiny round trips if short
        self.assertGreaterEqual(len(self.venue.fills), 4)

    def test_two_grade_a_legs_split_and_volume_cap(self):
        self._install_data("TQQQ")
        # make SOXL grade A as well by editing the data delegate indirectly:
        orig = bot.evaluate_family if hasattr(bot, "evaluate_family") else None
        # easiest: monkeypatch S.evaluate_family is shared; instead adjust bars for SOXL
        d_h, b_h = bot.daily_history, bot.intraday_bars
        base_daily = {}
        for fam, (bull, bear) in S.PAIRS.items():
            base_daily[bull] = d_h(bull, self.day)
        def daily2(symbol, today_et, days=12):
            if symbol == "SOXL":
                return [("2026-12-24", 38.0, 40.0)]
            return base_daily.get(symbol, [])
        def bars2(symbol, today_et):
            if symbol == "SOXL":
                return make_bars(40.4, [1.0, 1.01, 1.02, 1.03, 1.04, 1.05])
            return b_h(symbol, today_et)
        bot.daily_history = daily2
        bot.intraday_bars = bars2

        ds = bot.day_state(self.st, self.day)
        ds["day_open_equity"] = 100000.0
        ds["entry_time"] = "10:05"
        alerts = []
        out = bot.do_entry(self.venue, self.st, self.cfg, self.day, ds,
                           dt.datetime(2026, 12, 28, 10, 5), alerts)
        self.assertEqual(out["plan"]["grade"], "A")
        self.assertEqual(len(out["plan"]["legs"]), 2)
        syms = sorted(l["symbol"] for l in out["plan"]["legs"])
        self.assertEqual(syms, ["SOXL", "TQQQ"])
        # the 270 s budget only fits ~5 paced orders: both legs get started
        placed_syms = [o["symbol"] for o in out["entry_orders"]]
        self.assertIn("TQQQ", placed_syms)
        self.assertIn("SOXL", placed_syms)
        self.assertEqual(set(ds["stops"].keys()), set(self.venue.pos.keys()))
        # second manage tick tops the rest up while in profit
        self.venue.prices["TQQQ"] = 54.5
        self.venue.prices["SOXL"] = 42.0
        bot.do_manage(self.venue, self.st, self.cfg, self.day, ds,
                      dt.datetime(2026, 12, 28, 11, 30), alerts)
        total_notional = sum(p["qty"] * self.venue.price(s) for s, p in self.venue.pos.items())
        self.assertGreater(total_notional, 96000.0)

    def test_kill_switch_flattens_the_day(self):
        self._install_data("TQQQ")
        ds = bot.day_state(self.st, self.day)
        ds["day_open_equity"] = 100000.0
        ds["entry_time"] = "10:05"
        alerts = []
        bot.do_entry(self.venue, self.st, self.cfg, self.day, ds,
                     dt.datetime(2026, 12, 28, 10, 5), alerts)
        # crash: price down 8% -> equity drops below -5% of the day's open
        self.venue.prices["TQQQ"] = 47.9
        out = bot.do_manage(self.venue, self.st, self.cfg, self.day, ds,
                            dt.datetime(2026, 12, 28, 11, 30), alerts)
        self.assertTrue(ds["halted"])
        self.assertEqual(self.venue.pos, {})
        self.assertTrue(any("KILL SWITCH" in a for a in alerts))
        # further manage ticks do nothing
        out2 = bot.do_manage(self.venue, self.st, self.cfg, self.day, ds,
                             dt.datetime(2026, 12, 28, 13, 0), alerts)
        self.assertTrue(out2.get("halted"))

    def test_run_tick_drives_entry_then_flatten(self):
        import argparse
        self._install_data("TQQQ")
        self.venue.clock_time = "2026-12-28T15:05:00Z"     # 10:05 ET -> entry
        with open(os.path.join(self.tmp, "config.json"), "w") as f:
            json.dump({"handle": "harborline-quant-7bkb", "commit8": COMMIT8,
                       "race_days": ["2026-12-28", "2026-12-29", "2026-12-30"]}, f)
        orig_venue = bot.Venue
        bot.Venue = lambda api_key, base: self.venue
        self.addCleanup(setattr, bot, "Venue", orig_venue)
        os.environ["CT_API_KEY"] = "test-key"
        args = argparse.Namespace(state=self.tmp, phase=None)
        rc = bot.run_tick(args)
        self.assertEqual(rc, 0)
        st = bot.load_state(self.tmp)
        ds = st["days"]["2026-12-28"]
        self.assertTrue(ds["phase_done"].get("entry"))
        # simulate 15:50 ET flatten tick
        self.venue.clock_time = "2026-12-28T20:50:00Z"
        rc2 = bot.run_tick(args)
        self.assertEqual(rc2, 0)
        st2 = bot.load_state(self.tmp)
        self.assertTrue(st2["days"]["2026-12-28"]["phase_done"].get("flatten"))
        self.assertEqual(self.venue.pos, {})

    def test_tags_are_monotonic_and_unique(self):
        self._install_data("TQQQ")
        ds = bot.day_state(self.st, self.day)
        ds["day_open_equity"] = 100000.0
        ds["entry_time"] = "10:05"
        alerts = []
        bot.do_entry(self.venue, self.st, self.cfg, self.day, ds,
                     dt.datetime(2026, 12, 28, 10, 5), alerts)
        bot.do_flatten(self.venue, self.st, self.cfg, self.day, ds, alerts)
        tags = [o["client_order_id"] for o in self.venue.orders.values()]
        seqs = [int(t.split(".")[-1]) for t in tags]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        self.assertTrue(all(t.startswith(f"mf1.{COMMIT8}.") for t in tags))


if __name__ == "__main__":
    unittest.main()
