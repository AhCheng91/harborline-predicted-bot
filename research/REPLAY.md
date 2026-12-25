# 60-session replay of the HarborLine Quant rule

`research/replay_60d.py` replays exactly the `strategy.py` logic on 5-minute
bars from Yahoo Finance's public chart API (`range=60d&interval=5m`) for all
18 pair symbols:

- every session at 10:00 ET: `evaluate_family` → `rank_candidates` →
  `plan_for_day`
- enter at the next 5-minute bar open with 8 bps slippage + fees per side
- hard stop at entry × 0.95; trailing stop 3% from the session high once +2%
- exit at the 15:55 ET bar close (flat overnight)
- 3-day blocks are scored with the two already-elapsed flat race days in
  front (each contributes `x^-9 = (1+rf)^9` to the MPPM sum), i.e. the exact
  situation a three-session entry faces in `predicted-stocks-week-01`

```
python3 research/replay_60d.py --bars /path/to/yahoo-5m-60d.json
```

## Result (run 2026-12-26, 55 sessions 2026-10-08 → 2026-12-24)

| metric | value |
| --- | --- |
| daily return (leveraged, per the sizing rule) | mean +1.08%, sd 4.84%, win 55% |
| full-period annualized MPPM (γ=10) | +0.16 |
| 3-day block MPPM (two flat days + 3 sessions) | mean +0.40, median +0.87 |
| 3-day block quartiles | p25 −2.16, p75 +2.86 |
| P(block MPPM > 0) | 58% |
| P(block MPPM > 2) | 38% |
| P(block MPPM > 3.56 — the 12-25 top-25 cut) | 17% |

The last 15 decisions:

```
2026-12-04  grade A  MSTZ z=-3, SBIT z=-3  -> +13.6%  [MSTZ 0.96x +5.1% (stop); SBIT 0.96x +9.1% (stop)]
2026-12-07  grade A  TSLZ z=-3, SOXS z=-3  ->  -3.7%  [TSLZ 0.96x -2.4% (close); SOXS 0.96x -1.5% (close)]
2026-12-08  grade A  TSLZ z=-3            ->  -9.8%  [TSLZ 1.92x -5.1% (stop)]
2026-12-09  grade B  SOXS z=-1            ->  +2.6%  [SOXS 0.96x +2.7% (stop)]
2026-12-10  grade B  TSLL z=+1            ->  -4.9%  [TSLL 0.96x -5.2% (stop)]
2026-12-11  grade A  MSTZ z=-3, SBIT z=-3  ->  -1.4%  [MSTZ 0.96x +1.4% (close); SBIT 0.96x -2.9% (close)]
2026-12-14  grade A  TECL z=+3, TSLL z=+3  ->  -6.7%  [TECL 0.96x -5.1% (stop); TSLL 0.96x -1.9% (close)]
2026-12-15  grade A  MSTZ z=-3, SBIT z=-3  ->  -2.7%  [MSTZ 0.96x -0.8% (stop); SBIT 0.96x -2.0% (close)]
2026-12-16  grade A  MSTZ z=-3            ->  +2.7%  [MSTZ 1.92x +1.4% (stop)]
2026-12-17  grade A  SOXL z=+3, NVDL z=+3  -> +12.7%  [SOXL 0.96x +7.7% (close); NVDL 0.96x +5.5% (close)]
2026-12-18  grade B  TSLL z=+1            ->  +2.7%  [TSLL 0.96x +2.8% (close)]
2026-12-21  grade B  SOXS z=-1            ->  -4.9%  [SOXS 0.96x -5.1% (stop)]
2026-12-22  grade A  SOXS z=-3, TECS z=-3  ->  -5.5%  [SOXS 0.96x -4.0% (close); TECS 0.96x -1.8% (close)]
2026-12-23  grade B  SOXL z=+1            ->  +5.0%  [SOXL 0.96x +5.2% (close)]
2026-12-24  grade A  BITX z=+3, MSTU z=+3  ->  -0.5%  [BITX 0.96x -0.8% (stop); MSTU 0.96x +0.3% (stop)]
```

## Caveats

- 55 sessions is a short, choppy sample (Oct–Dec 2026 included several large
  drawdowns in leveraged ETFs); the block distribution is wide (p25 −2.16,
  p75 +2.86) and the P(>3.56) figure is an in-sample estimate, not a promise.
- The replay assumes fills at the next 5-minute open with 8 bps per side.
  Live, the first slice fills at ~10:05 ET and later slices are added only on
  strength while price ≥ average cost, so a losing day carries somewhat less
  exposure than the replay models and a winning day adds at higher prices.
- The venue's own 1-minute `volume_cap` could thin very small-print names
  (TECS, TSLZ, NVDQ); the bot paces orders 62 s apart and the deepest names
  (TQQQ, SQQQ, SOXL, SOXS; ~US$0.7–3M per minute) absorb a 24% slice easily.
- Yahoo quotes are delayed; the replay uses the same bar closes the live bot
  computes its signals from.
