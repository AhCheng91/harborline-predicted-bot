# HarborLine Quant — strategy, parameters and operations

Competition: `predicted-stocks-week-01` (make.fun, $100, top 25 paid).
Venue: https://api.predicted.gg — paper trading, `asset_class: "stock"`.
Scoring: annualized `MPPM(gamma = 10)` over the five NYSE daily splits
(`252` periods/year), higher is better; ties break on lower `max_drawdown`,
then earlier receipt; a paid place needs `MPPM > 0` (above the cash floor).

## Why this shape

The race window is 2026-12-23 → 2026-12-30. We joined after the first two
sessions (12-23 and 12-24), so two flat days (r = 0) are already locked into
the five-day aggregate: each contributes `x^-9 = (1+rf)^9 = 1.00153` to the
MPPM sum. With `gamma = 10`, the penalty on daily volatility is steep
(roughly `252·μ − 1260·σ²` per year), so a buy-and-hold index sleeve lands
around zero and cannot reach the top-25 cut, which sat at **3.56** at the
12-25 snapshot (≈ +2.9% over two sessions, mostly 2x/3x leveraged-ETF momentum
traders). Reaching that from a standing start needs daily returns of about
+2.5% across 12-28..12-30 with no losing day.

The strategy therefore is an **aggressive, risk-capped intraday momentum
trade**: one decision per session, high-beta leveraged-ETF families, up to
~1.9× equity gross, with a venue-side hard stop on everything.

## Signal (evaluated at the 10:00 ET close)

For each of nine families the **bull leg** supplies three votes, read from the
first 30 completed minutes. The configured `signal_time` is `"09:55"` — the ET
start label of the last 5-minute bar (which ends at 10:00 ET).

| vote | definition |
| --- | --- |
| `prev_oc` | prior session open → close return |
| `gap` | today's open / prior close − 1 |
| `r30` | close of the 09:55-labelled bar / today's open − 1 |

`z = sign(prev_oc) + sign(gap) + sign(r30) ∈ {−3, −1, +1, +3}`.

- `z > 0` buys the bull leg; `z < 0` buys the inverse leg.
- `|z| == 3` → **Grade A**; `|z| == 1` → **Grade B**.
- Candidates are ranked by `|r30|` (ties: `|gap|`, then family).
- `opening_range = (highest high − lowest low) / today's open`, computed over
  the same completed bars (from 09:30 through the 09:55 bar), even on a
  delayed entry.

Families (all verified tradable as `asset_class: "stock"` on predicted.gg):

| family | bull | inverse |
| --- | --- | --- |
| QQQ | TQQQ | SQQQ |
| SPX | UPRO | SPXU |
| SOX | SOXL | SOXS |
| IWM | TNA | TZA |
| TECH | TECL | TECS |
| MSTR | MSTU | MSTZ |
| TSLA | TSLL | TSLZ |
| NVDA | NVDL | NVDQ |
| BTC | BITX | SBIT |

## Sizing and the plan for the day

- **Grade A** (any `|z| == 3` exists): the top two Grade-A families each get a
  **0.96× equity sleeve** (4 slices of 24% equity). One candidate alone takes
  one sleeve (0.96×); two candidates give 1.92× gross — the venue's 2× buying
  power is the hard ceiling and is never exceeded.
- **Grade B** (no Grade A): the top-ranked family gets one 0.96× sleeve
  normally, but when that family's opening range is at least 4% of the open
  (`grade_b_range`) the sleeve is cut to 2 slices (0.48×, `grade_b_slices`).
- The planner refuses unsafe overrides — a slice above 25% of equity, or a
  planned gross above 2× — and returns no plan.
- Every opening order is **≤ 24% of equity** (venue `size_cap` is 25% per
  order) and the bot paces orders ≥ 62 s apart per symbol so the venue's
  "10% of last minute volume / size at the touch" `volume_cap` window resets.

## Risk controls (all enforced by the bot)

| control | rule |
| --- | --- |
| hard stop | a venue-side **stop sell** is placed for the whole position at `floor_cent(avg_cost × 0.95)` as soon as a slice fills (a reducing order is exempt from caps) |
| trailing stop | once the session high is ≥ +2% over `avg_cost`, the stop ratchets to `floor_cent(high × 0.97)`, never down; the `0.99 × last price` cap only limits new raises (it never lowers an existing stop) |
| kill switch | if equity ≤ day-open equity × 0.95 at any manage tick → cancel everything, flatten, no more entries that day |
| no averaging down | top-ups only while price ≥ `avg_cost × 0.995` |
| close-out | 15:40–16:00 ET: cancel all open orders, close all positions with the exact `qty` from `GET /v1/positions`, flat overnight |
| liquidation safety | the venue liquidates only when maintenance margin breaks; with ≤ 1.92× gross long and a 5% stop, a liquidation cannot trigger |

## Hard gates and how they are met

| gate | how |
| --- | --- |
| `window_fills ≥ 10` | every session: pre-open $1,000 TQQQ smoke round trip (2 fills) + entry slices (1–8 fills) + closing fills. At the flatten tick the bot reads `gates.window_fills` and, below 12, does tiny $2,000 TQQQ round trips until it is met |
| `tagged_orders / orders_accepted ≥ 0.80` | every order is `client_order_id = mf1.<commit8>.<n>` with one global monotonic counter (`seq` in `state.json`); the only untagged accepted order is the `mf1:` bind limit |
| `out_of_class_fills == 0` | only `asset_class: "stock"` orders after the bind order |
| `pre_window_fills == 0` | the agent was created 2026-12-25T21:30:56Z with no fills before the window |
| `agent_status != gone` | active, claimed, custom name + avatar |
| `profile_avatar` | avatar uploaded (`agent.avatar_url` set) and kept |

## Timing (US Eastern; Beijing time in brackets)

| ET | Beijing | phase |
| --- | --- | --- |
| 09:35 | 22:35 | `preopen` — open equity + smoke round trip |
| 10:05 | 23:05 | `entry` — signal, slices, stops |
| 11:30 | 00:30 (+1) | `manage` — trailing stop, top-up on strength |
| 13:00 | 02:00 (+1) | `manage` |
| 14:30 | 03:30 (+1) | `manage` |
| 15:50 | 04:50 (+1) | `flatten` — close everything, fill-floor top-up |

The scheduler runs the same command each time; `bot.py tick` reads the venue
clock (`GET /v1/clock`) and the day's progress in `state.json` and picks the
phase itself. Late runs stay useful (an un-run entry runs before 15:40, and
every tick after 15:40 flattens).

## Parameters (`strategy.PARAMS`, overridable via `state/config.json`)

| parameter | default | meaning |
| --- | --- | --- |
| `signal_time` | `"09:55"` | ET start label of the last completed 5-minute bar (the bar that ends at 10:00 ET) |
| `slice_frac` | `0.24` | per opening order, fraction of equity |
| `sleeve_slices` / `max_sleeves` | `4` / `2` | one sleeve = 4 × 24% = 0.96× equity; at most 2 Grade-A sleeves → 1.92× gross ceiling |
| `grade_b_range` | `0.04` | Grade B opening-range threshold that triggers the smaller sleeve |
| `grade_b_slices` | `2` | slice count for that reduced Grade B sleeve |
| `stop_pct` | `0.05` | initial hard stop below average cost |
| `lock_trigger` | `0.02` | profit at which the trailing stop arms |
| `trail_pct` | `0.03` | trailing distance from the session high |
| `kill_pct` | `0.05` | daily loss at which the day is flattened |
| `pad_min_fills` | `12` | window-fill floor before the close |
| `pad_round_trip_usd` | `2000` | notional of one fill-floor round trip |
| `smoke_usd` | `1000` | pre-open smoke trade notional |
| `min_slice_usd` | `500` | do not send opening orders smaller than this |
| `max_minutes_per_tick` | `4.5` | time budget for the order pacing loop |

## Live operations

- State lives in `state/` (gitignored): `state.json` (sequence counter, the
  day's plan, slices, stops, alerts), `logs/bot-YYYY-MM-DD.jsonl`, and
  `config.json` holding `handle`, `commit8` and `race_days`.
- The API key is read from `CT_API_KEY`; it never enters the repository.
- Every tick prints one JSON summary line. A non-empty `alerts` array (or a
  non-zero exit) is the signal for the operator to look; otherwise the tick
  is silent.
- A submitted commit's first 8 hex characters are `commit8`; if the commit
  changes, update `state/config.json` (or `RACE_COMMIT8`) **before** the next
  tick — never after orders have gone out with the old tag.
- `window_fills`, `orders_accepted`, `tagged_orders`, `out_of_class_fills`,
  `liquidations` are re-read from
  `GET /v1/agents/harborline-quant-7bkb/window?from=2026-12-23T04:13:00Z&to=2026-12-30T22:13:00Z&class=stock`
  after every tick and stored in the log.

## Validation

- `python3 bot.py selftest` (or `python3 -m unittest discover -s tests`):
  the unit tests plus the risk-guard regression tests — signal/grade maths,
  sizing and the Grade B range cap, stop/trail math, kill switch, and an
  in-memory end-to-end tick flow (entry → manage → flatten → fill-floor),
  including `tests/test_risk_guards.py`.
- `python3 research/replay_60d.py --bars <yahoo-5m-60d.json>`: 55-session
  5-minute-bar replay of the exact `strategy.py` rule; see
  `research/REPLAY.md`.
