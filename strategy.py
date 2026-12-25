"""HarborLine Quant — momentum signal, grading and risk rules.

Pure, standard-library-only functions shared by the live bot (bot.py) and the
historical replay (research/replay_60d.py).  No network or file I/O here.

Strategy in one paragraph
-------------------------
Nine liquid leveraged-ETF families are scanned every session at 10:00 New York
time.  For the bull leg of each family three directional votes are taken:

    prev_oc  = prior session's open -> close return
    gap      = today's open / prior close - 1
    r30      = price at 10:00 / today's open - 1

    z = sign(prev_oc) + sign(gap) + sign(r30)      in {-3, -1, +1, +3}

|z| == 3 is a Grade A signal (all three votes agree), |z| == 1 is Grade B.
A positive z buys the bull leg (e.g. TQQQ); a negative z buys the inverse leg
(e.g. SQQQ).  The strongest |r30| candidate is traded.  Grade A is sized to a
2.0x equity notional target (8 slices of 24% equity), Grade B to 1.0x
(4 slices).  Every position carries a venue-side hard stop, a trailing stop
once it is 2% in profit, a daily kill switch at -5% equity, and is flattened
before the close.  See docs/STRATEGY.md.
"""

from __future__ import annotations

import math

SLUG = "predicted-stocks-week-01"

# family -> (bull leg, inverse leg) — every symbol is listed on predicted.gg
# as asset_class "stock" (verified 2026-12-26 against GET /v1/instruments).
PAIRS = {
    "QQQ": ("TQQQ", "SQQQ"),
    "SPX": ("UPRO", "SPXU"),
    "SOX": ("SOXL", "SOXS"),
    "IWM": ("TNA", "TZA"),
    "TECH": ("TECL", "TECS"),
    "MSTR": ("MSTU", "MSTZ"),
    "TSLA": ("TSLL", "TSLZ"),
    "NVDA": ("NVDL", "NVDQ"),
    "BTC": ("BITX", "SBIT"),
}

BULL_LEGS = [p[0] for p in PAIRS.values()]
ALL_SYMBOLS = [s for pair in PAIRS.values() for s in pair]

# --- parameters (also the defaults of config.json) -------------------------
PARAMS = {
    "signal_time": "10:00",       # ET; last 5-minute bar used for r30
    "slice_frac": 0.24,           # per opening order: 24% of equity (< 25% venue size_cap)
    "sleeve_slices": 4,           # one sleeve = 4 slices = 0.96x equity notional
    "max_sleeves": 2,             # at most two Grade-A sleeves -> 1.92x gross ceiling
    "stop_pct": 0.05,             # initial hard stop: entry * (1 - 5%)
    "lock_trigger": 0.02,         # arm the trailing stop after +2% high
    "trail_pct": 0.03,            # trailing distance from the session high
    "kill_pct": 0.05,             # flatten the day when equity is -5% vs the day's open equity
    "pad_min_fills": 12,          # top up with tiny round trips below this many window fills
    "pad_round_trip_usd": 2000.0, # notional of one padding round trip
    "smoke_usd": 1000.0,          # pre-open API smoke round trip
    "min_slice_usd": 500.0,       # never send an opening order smaller than this
    "max_minutes_per_tick": 4.5,  # stop adding slices after this many minutes in one tick
}


def sign(x: float) -> int:
    """+1 for a positive reading, -1 otherwise (a flat reading votes down)."""
    return 1 if x > 0 else -1


def floor_cent(x: float) -> float:
    """Round a price down to the venue's 0.01 price increment."""
    return math.floor(x * 100.0 + 1e-9) / 100.0


def floor_qty(qty: float, increment: float) -> float:
    """Round a quantity down to the instrument's qty_increment."""
    if increment <= 0:
        return qty
    steps = math.floor(qty / increment + 1e-12)
    return steps * increment


def grade_of(z: int) -> str:
    return "A" if abs(z) == 3 else "B"


def evaluate_family(bull, bear, daily_bull, bars_bull, signal_time="10:00"):
    """Return one candidate dict for a family, or None if data is insufficient.

    daily_bull: list of (date, open, close) for COMPLETED sessions, ascending;
                the last item is the prior session.
    bars_bull:  list of (hhmm, open, high, low, close) 5-minute bars of the
                current session, ET clock labels (first label "09:30").
    """
    if len(daily_bull) < 1 or not bars_bull:
        return None
    prev_date, prev_open, prev_close = daily_bull[-1]
    if not prev_open or not prev_close:
        return None
    today_open = bars_bull[0][1]
    if not today_open:
        return None
    window = [b for b in bars_bull if b[0] <= signal_time]
    if not window:
        return None
    reading = window[-1][4]
    if not reading:
        return None

    prev_oc = prev_close / prev_open - 1.0
    gap = today_open / prev_close - 1.0
    r30 = reading / today_open - 1.0
    z = sign(prev_oc) + sign(gap) + sign(r30)
    symbol = bull if z > 0 else bear
    return {
        "family": None,  # filled by the caller
        "bull": bull,
        "bear": bear,
        "symbol": symbol,
        "side": "long_bull" if z > 0 else "long_inverse",
        "z": z,
        "grade": grade_of(z),
        "prev_oc": prev_oc,
        "gap": gap,
        "r30": r30,
        "prev_close": prev_close,
        "today_open": today_open,
        "reading": reading,
        "reading_time": window[-1][0],
        "prior_session": prev_date,
    }


def rank_candidates(candidates):
    """Rank by |r30| (the strongest first-half-hour impulse first).

    Ties break on |gap| then family name so the ordering is deterministic.
    """
    return sorted(
        candidates,
        key=lambda c: (-abs(c["r30"]), -abs(c["gap"]), c["family"]),
    )


def plan_for_day(ranked, equity, params=None):
    """Pick the day's trade(s) from the ranked candidates.

    Grade A (at least one |z| == 3 candidate): every Grade A family among the
    top two by |r30| gets one 0.96x equity sleeve (max 1.92x gross, inside the
    venue's 2x buying power).
    Grade B (no Grade A candidate): one 0.96x sleeve on the top-ranked family.
    Returns {"grade", "legs", "target_notional", "slice_notional"} or None.
    """
    p = dict(PARAMS)
    if params:
        p.update(params)
    if not ranked or equity <= 0:
        return None
    slice_notional = equity * p["slice_frac"]
    sleeve = slice_notional * p["sleeve_slices"]  # 0.96 x equity
    grade_a = [c for c in ranked if c["grade"] == "A"]
    if grade_a:
        chosen = grade_a[:p["max_sleeves"]]
        grade = "A"
    else:
        chosen = ranked[:1]
        grade = "B"
    legs = []
    for c in chosen:
        leg = dict(c)
        leg["target_notional"] = min(sleeve, equity * 1.92)
        leg["n_slices"] = p["sleeve_slices"]
        legs.append(leg)
    return {"grade": grade, "legs": legs,
            "target_notional": sum(l["target_notional"] for l in legs),
            "slice_notional": slice_notional}


def initial_stop(avg_entry: float, params=None) -> float:
    p = dict(PARAMS)
    if params:
        p.update(params)
    return floor_cent(avg_entry * (1.0 - p["stop_pct"]))


def next_stop(avg_entry: float, high_since_entry: float, current_stop: float,
              current_price: float, params=None) -> float:
    """Trailing stop: ratchet up only, never above current_price * 0.99."""
    p = dict(PARAMS)
    if params:
        p.update(params)
    stop = current_stop if current_stop and current_stop > 0 else initial_stop(avg_entry, p)
    if high_since_entry >= avg_entry * (1.0 + p["lock_trigger"]):
        trailed = floor_cent(high_since_entry * (1.0 - p["trail_pct"]))
        ceiling = floor_cent(current_price * 0.99)
        trailed = min(trailed, ceiling)
        if trailed > stop:
            stop = trailed
    return floor_cent(stop)


def kill_switch_hit(equity: float, day_open_equity: float, params=None) -> bool:
    p = dict(PARAMS)
    if params:
        p.update(params)
    return bool(day_open_equity > 0 and equity <= day_open_equity * (1.0 - p["kill_pct"]))


def slices_remaining(position_notional: float, target_notional: float, equity: float,
                     params=None) -> float:
    """Dollar notional still to buy (0 when the target is reached)."""
    p = dict(PARAMS)
    if params:
        p.update(params)
    remaining = target_notional - position_notional
    floor_ = equity * 0.02
    return remaining if remaining >= floor_ else 0.0


def order_qty(notional: float, price: float, min_qty: float = 0.0,
              qty_increment: float = 1e-9) -> float:
    """Convert a dollar notional into a venue quantity (rounded down)."""
    if price <= 0 or notional <= 0:
        return 0.0
    q = floor_qty(notional / price, qty_increment)
    if q < min_qty:
        return 0.0
    return q
