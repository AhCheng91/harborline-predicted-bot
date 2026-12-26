"""HarborLine Quant rule engine (pure, standard library only).

One decision per session, taken at 10:00 New York time. Each leveraged-ETF
family's bull leg casts three directional votes -- the prior session's
open->close return, today's gap against the prior close, and the first-30-minute
return r30 -- and z = sign(prev_oc) + sign(gap) + sign(r30). When all three agree
(|z| == 3) the family is Grade A and the bull leg is bought for z > 0 or the
inverse leg for z < 0; a 2-to-1 majority is Grade B. Candidates are ranked by
|r30| (then |gap|, then family) and sized into 24%-of-equity slices inside a
venue-side 2x buying-power ceiling (a wide opening range cuts the size of a
Grade B fallback), with a hard stop, a trailing stop and a daily kill switch
enforced downstream.
"""

import math

COMPETITION = "predicted-stocks-week-01"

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

BULLS = [bull for bull, _ in PAIRS.values()]

ALL_SYMBOLS = [sym for pair in PAIRS.values() for sym in pair]

PARAMS = {
    "signal_time": "09:55",  # start label of the bar ending at 10:00 ET
    "slice_frac": 0.24,
    "sleeve_slices": 4,
    "max_sleeves": 2,
    "grade_b_range": 0.04,
    "grade_b_slices": 2,
    "stop_pct": 0.05,
    "lock_trigger": 0.02,
    "trail_pct": 0.03,
    "kill_pct": 0.05,
    "pad_min_fills": 12,
    "pad_round_trip_usd": 2000,
    "smoke_usd": 1000,
    "min_slice_usd": 500,
    "max_minutes_per_tick": 4.5,
}


def sign(x):
    """+1 when x > 0, otherwise -1 (a flat reading votes down)."""
    return 1 if x > 0 else -1


def floor_cent(x):
    """Round a price down to the venue 0.01 increment."""
    return math.floor(x * 100.0 + 1e-6) / 100.0


def floor_qty(qty, increment):
    """Round a quantity down to the increment; unchanged when increment <= 0."""
    if increment <= 0:
        return qty
    return math.floor(qty / increment + 1e-9) * increment


def grade_of(z):
    """Grade A when all three votes agree (|z| == 3), otherwise Grade B."""
    return "A" if abs(z) == 3 else "B"


def evaluate_family(bull, bear, daily_bull, bars_bull, signal_time=PARAMS["signal_time"]):
    """Score one family from its bull leg's three votes.

    daily_bull: completed sessions as (date, open, close) ascending, prior
    session last. bars_bull: today's 5-minute bars as (hhmm, open, high, low,
    close) with ET start labels from "09:30". The opening range and the
    momentum vote are computed from the same completed bars (labels at or
    before signal_time), even when entry is delayed.
    """
    if not daily_bull or not bars_bull:
        return None

    prior_session, prev_open, prev_close = daily_bull[-1]
    if not prev_open or not prev_close:
        return None

    today_open = bars_bull[0][1]
    if not today_open:
        return None

    reading_time = None
    reading = None
    high = today_open
    low = today_open
    for label, _o, h, l, close in bars_bull:
        if label > signal_time:
            break
        reading_time = label
        reading = close
        if h > high:
            high = h
        if l < low:
            low = l

    if reading_time is None or not reading:
        return None

    prev_oc = prev_close / prev_open - 1.0
    gap = today_open / prev_close - 1.0
    r30 = reading / today_open - 1.0
    opening_range = (high - low) / today_open
    z = sign(prev_oc) + sign(gap) + sign(r30)
    symbol = bull if z > 0 else bear

    return {
        "family": None,
        "bull": bull,
        "bear": bear,
        "symbol": symbol,
        "side": "buy",
        "z": z,
        "grade": grade_of(z),
        "prev_oc": prev_oc,
        "gap": gap,
        "r30": r30,
        "opening_range": opening_range,
        "prev_close": prev_close,
        "today_open": today_open,
        "reading": reading,
        "reading_time": reading_time,
        "prior_session": prior_session,
    }


def rank_candidates(candidates):
    """Strongest |r30| first, ties on |gap|, then family name."""
    return sorted(
        candidates,
        key=lambda c: (-abs(c["r30"]), -abs(c["gap"]), c["family"]),
    )


def plan_for_day(ranked, equity, params=None):
    """Turn ranked candidates into today's sleeves.

    With at least one Grade A candidate the top two Grade-A families each get
    one sleeve (4 slices of 24% equity = 0.96x each, 1.92x ceiling); with none,
    the top-ranked family gets one sleeve. On a Grade B day a candidate whose
    opening range is at least grade_b_range has its slice count capped to
    grade_b_slices. Unsafe config overrides (slice_frac <= 0 or > 0.25, or a
    planned gross exposure <= 0 or > 2.0) return None.
    """
    if not ranked or equity <= 0:
        return None

    p = dict(PARAMS)
    if params:
        p.update(params)

    slice_frac = p["slice_frac"]
    sleeve_slices = p["sleeve_slices"]
    grade_b_range = p.get("grade_b_range", 0.04)
    grade_b_slices = p.get("grade_b_slices", 2)

    grade_a = [c for c in ranked if c["grade"] == "A"]
    if grade_a:
        legs = grade_a[: p["max_sleeves"]]
        grade = "A"
    else:
        legs = [ranked[0]]
        grade = "B"

    n_slices = sleeve_slices
    if grade == "B" and grade_b_range > 0 and legs[0].get("opening_range", 0.0) >= grade_b_range:
        n_slices = min(sleeve_slices, grade_b_slices)

    n_legs = len(legs)
    gross = slice_frac * n_slices * n_legs

    if not (slice_frac > 0) or slice_frac > 0.25:
        return None
    if not (gross > 0) or gross > 2.0:
        return None

    slice_notional = slice_frac * equity
    target_notional = n_slices * slice_notional

    out_legs = []
    for c in legs:
        leg = dict(c)
        leg["target_notional"] = target_notional
        leg["n_slices"] = n_slices
        out_legs.append(leg)

    return {
        "grade": grade,
        "legs": out_legs,
        "target_notional": target_notional * n_legs,
        "slice_notional": slice_notional,
    }


def initial_stop(avg_entry, params=None):
    """Hard stop below average cost, floored to the cent."""
    p = dict(PARAMS)
    if params:
        p.update(params)
    return floor_cent(avg_entry * (1.0 - p["stop_pct"]))


def next_stop(avg_entry, high_since_entry, current_stop, current_price, params=None):
    """Ratchet the trailing stop up once the session high reaches the lock
    trigger above average cost (inclusively, tolerating floating-point
    roundoff). The 0.99 x current-price cap limits new raises only; the stop
    never loosens."""
    p = dict(PARAMS)
    if params:
        p.update(params)

    if not math.isfinite(current_price) or current_price <= 0:
        return current_stop
    if not math.isfinite(high_since_entry):
        return current_stop

    lock = avg_entry * (1.0 + p["lock_trigger"])
    armed = high_since_entry >= lock or math.isclose(high_since_entry, lock, rel_tol=1e-14)
    if not armed:
        return current_stop

    candidate = floor_cent(high_since_entry * (1.0 - p["trail_pct"]))
    stop = max(current_stop, min(candidate, floor_cent(current_price * 0.99)))
    return floor_cent(stop)


def kill_switch_hit(equity, day_open_equity, params=None):
    """True when the day's equity has fallen to the kill threshold from the
    day's opening equity."""
    p = dict(PARAMS)
    if params:
        p.update(params)
    return equity <= day_open_equity * (1.0 - p["kill_pct"])


def slices_remaining(position_notional, target_notional, equity, params=None):
    """Dollar notional still to buy for a leg; zero once the remainder is
    inside the 2%-of-equity floor."""
    remainder = target_notional - position_notional
    if remainder <= 0 or remainder < equity * 0.02:
        return 0.0
    return remainder


def order_qty(notional, price, min_qty=0.0, qty_increment=1e-9):
    """Dollar notional to a venue quantity rounded down to the increment; zero
    when it lands below min_qty or the inputs are not positive."""
    if notional <= 0 or price <= 0:
        return 0.0
    raw = notional / price
    if qty_increment > 0:
        qty = math.floor(raw / qty_increment + 1e-9) * qty_increment
    else:
        qty = raw
    if qty < min_qty:
        return 0.0
    return qty
