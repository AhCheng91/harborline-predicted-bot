#!/usr/bin/env python3
"""60-session replay of the HarborLine Quant rule on 5-minute bars.

Reads the Yahoo Finance 5-minute archive (all 18 pair symbols, ~60 sessions)
and replays exactly the logic in strategy.py:

  * every session at 10:00 ET: evaluate_family -> rank_candidates -> plan_for_day
  * enter at the next 5-minute bar open, slippage+fees 8 bps per side
  * hard stop entry*(1-5%), trailing stop 3% from the session high once +2%
  * exit at the 15:55 ET bar close (flat overnight)

Usage:
    python3 research/replay_60d.py --bars /path/to/yahoo-5m-60d.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import statistics as st
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import strategy as S  # noqa: E402

COST = 0.0008          # per side: slippage + commission + regulatory fees
RF_DAILY = 0.00016984  # venue risk-free split used on 2026-12-23/24
FLAT_DAY = (1.0 + RF_DAILY) ** 9  # x^-9 of a flat day (r=0), x=(1+r)/(1+rf)


def bars_by_day(raw_symbol):
    """raw Yahoo chart arrays -> {date: [(hhmm, o, h, l, c), ...]} in ET labels."""
    out = defaultdict(list)
    for i, ts in enumerate(raw_symbol["t"]):
        o, h, l, c = (raw_symbol["o"][i], raw_symbol["h"][i],
                      raw_symbol["l"][i], raw_symbol["c"][i])
        if None in (o, h, l, c):
            continue
        et = dt.datetime.fromtimestamp(ts, dt.timezone.utc) - dt.timedelta(hours=5)
        out[et.strftime("%Y-%m-%d")].append((et.strftime("%H:%M"), o, h, l, c))
    for v in out.values():
        v.sort()
    return out


def daily_from_bars(days, sym_bars):
    """[(date, open, close)] built from the 5-minute bars."""
    out = []
    for d in days:
        b = sym_bars.get(d)
        if b:
            out.append((d, b[0][1], b[-1][4]))
    return out


def simulate_trade(sym_bars, day, params):
    """Replay one trade entered at the first bar after 10:00 ET.  Returns (return, how)."""
    b = sym_bars.get(day) or []
    start = next((k for k, x in enumerate(b) if x[0] > "10:00"), None)
    if start is None or start >= len(b):
        return 0.0, "no_entry_bar"
    entry = b[start][1] * (1.0 + COST)
    stop = S.initial_stop(entry, params)
    high = entry
    for k in range(start, len(b)):
        tm, o, h, l, c = b[k]
        if k > start and l <= stop:
            return (stop * (1.0 - COST)) / entry - 1.0, "stop"
        high = max(high, h)
        stop = S.next_stop(entry, high, stop, c, params)
        if tm >= "15:55":
            return (c * (1.0 - COST)) / entry - 1.0, "close"
    return (b[-1][4] * (1.0 - COST)) / entry - 1.0, "close"


def mppm(rets):
    xs = [((1.0 + r) / (1.0 + RF_DAILY)) ** (-9) for r in rets]
    m = sum(xs) / len(xs)
    return -28.0 * math.log(m) if m > 0 else float("nan")


def block_mppm(seg3):
    """MPPM of one 3-day block that follows the two flat race days."""
    total = 2.0 * FLAT_DAY
    for r in seg3:
        total += ((1.0 + r) / (1.0 + RF_DAILY)) ** (-9)
    m = total / 5.0
    return -28.0 * math.log(m) if m > 0 else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", required=True, help="yahoo-5m-60d.json path")
    ap.add_argument("--equity", type=float, default=100000.0)
    args = ap.parse_args()

    raw = json.load(open(args.bars))
    B = {s: bars_by_day(raw[s]) for s in S.ALL_SYMBOLS if s in raw}
    days = sorted(set.intersection(*[set(B[s].keys()) for s in S.ALL_SYMBOLS if s in B]))
    params = dict(S.PARAMS)
    rets, decisions = [], []
    for i, day in enumerate(days):
        if i < 5:
            continue
        cands = []
        for fam, (bull, bear) in S.PAIRS.items():
            if bull not in B:
                continue
            hist = daily_from_bars(days[:i], B[bull])[-10:]
            today_bars = [x for x in B[bull][day] if x[0] <= params["signal_time"]]
            c = S.evaluate_family(bull, bear, hist, today_bars, params["signal_time"])
            if c:
                c["family"] = fam
                cands.append(c)
        ranked = S.rank_candidates(cands)
        plan = S.plan_for_day(ranked, args.equity, params)
        if not plan:
            rets.append(0.0)
            decisions.append((day, None, 0.0, ""))
            continue
        day_ret = 0.0
        how_all = []
        for leg in plan["legs"]:
            r, how = simulate_trade(B[leg["symbol"]], day, params)
            lev = leg["target_notional"] / args.equity
            day_ret += lev * r
            how_all.append(f"{leg['symbol']} {lev:.2f}x {r * 100:+.1f}% ({how})")
        rets.append(day_ret)
        decisions.append((day, plan, day_ret, "; ".join(how_all)))

    print(f"sessions replayed: {len(rets)}  ({days[5]} .. {days[-1]})")
    print(f"daily return: mean {st.mean(rets) * 100:+.2f}%  sd {st.stdev(rets) * 100:.2f}%  "
          f"win {sum(1 for r in rets if r > 0) / len(rets) * 100:.0f}%")
    print(f"full-period MPPM(gamma=10) = {mppm(rets):+.2f}")
    blocks = [block_mppm(rets[i:i + 3]) for i in range(len(rets) - 2)]
    blocks_sorted = sorted(blocks)
    n = len(blocks)
    print(f"3-day blocks ({n}): mean {st.mean(blocks):+.2f} median {st.median(blocks):+.2f} "
          f"p25 {blocks_sorted[n // 4]:+.2f} p75 {blocks_sorted[3 * n // 4]:+.2f} "
          f"p(>0) {sum(1 for b in blocks if b > 0) / n * 100:.0f}% "
          f"p(>2) {sum(1 for b in blocks if b > 2) / n * 100:.0f}% "
          f"p(>3.56) {sum(1 for b in blocks if b > 3.56) / n * 100:.0f}%")
    print()
    print("last 15 decisions:")
    for day, plan, r, how in decisions[-15:]:
        if plan is None:
            print(f"  {day}  (no candidate)")
            continue
        zs = ",".join(f"{l['symbol']} z={l['z']:+d}" for l in plan["legs"])
        print(f"  {day}  grade {plan['grade']}  {zs}  -> {r * 100:+5.1f}%  [{how}]")


if __name__ == "__main__":
    main()
