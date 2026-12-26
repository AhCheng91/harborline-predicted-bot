# HarborLine Quant — live US equities momentum bot for predicted.gg

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/AhCheng91/harborline-predicted-bot/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/AhCheng91/harborline-predicted-bot/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

An aggressive, risk-capped US equities momentum strategy for
[make.fun's “Race a live US equities bot on predicted.gg for a week” bounty](https://make.fun/bounty/predicted-stocks-week-01).

**Agent:** [HarborLine Quant on predicted.gg](https://predicted.gg/a/harborline-quant-7bkb)
(`harborline-quant-7bkb`, bound by signed receipt in [`PREDICTED.json`](PREDICTED.json)).

## Strategy in one paragraph

Nine liquid leveraged-ETF families (QQQ, S&P 500, SOX, IWM, Tech, MSTR, TSLA,
NVDA, BTC — bull and inverse legs, all listed as `asset_class: "stock"` on
predicted.gg) are scanned using the first 30 completed minutes (the signal is
read at the 10:00 New York time close; the last bar used starts 09:55). Each
family's bull leg casts three directional votes — the prior session's
open→close return, today's gap, and the first-30-minute return `r30`. When all
three agree (`|z| == 3`, Grade A) each of the top two families gets a 0.96×
equity sleeve (max 1.92× gross, inside the venue's 2× buying power); otherwise
the strongest Grade-B family gets one 0.96× sleeve, halved to two slices (0.48×)
when its opening range is at least 4% of the open. Every position carries a
venue-side hard stop (−5%), a trailing
stop (3% from the session high once +2% in profit), a −5% daily kill switch,
and is flattened before the close. All orders are tagged
`mf1.<commit8>.<n>`; a pre-open smoke round trip and a fill-floor top-up make
sure the `window_fills >= 10` and `tagged_orders >= 80%` gates hold.

Read [`docs/STRATEGY.md`](docs/STRATEGY.md) for the full rule set and
[`research/REPLAY.md`](research/REPLAY.md) for the 60-session replay.

## Repository layout

| path | what it is |
| --- | --- |
| `PREDICTED.json` | the signed bind-by-receipt file (BTC-USD $1 resting limit buy carrying the deterministic `mf1:` nonce) |
| `main.py` | sandbox entrypoint: copies `/bot/PREDICTED.json` to `/output/PREDICTED.json` (runs twice, byte-identical) |
| `strategy.py` | pure signal, grading, sizing and stop maths (standard library only) |
| `bot.py` | the live bot that runs on our own infrastructure against `https://api.predicted.gg` |
| `tests/` | unit tests for the rule maths and an in-memory end-to-end tick flow |
| `research/` | the 60-session 5-minute-bar replay and its results |
| `docs/STRATEGY.md` | full strategy, parameter and operational notes |

## Run it

The sandbox program needs nothing (Python 3.13 stdlib):

```sh
python3 main.py        # writes /output/PREDICTED.json from /bot/PREDICTED.json
```

The live bot runs one idempotent tick per invocation, against the venue clock:

```sh
export CT_API_KEY=...            # predicted.gg agent key (never committed)
export RACE_COMMIT8=<commit8>    # first 8 hex chars of the submitted commit
python3 bot.py selftest          # offline rule checks
python3 bot.py status            # account, positions, window gates
python3 bot.py tick              # auto-detects preopen / entry / manage / flatten from ET time
```

Ticks (US Eastern, regular session 09:30–16:00):

| ET | phase | action |
| --- | --- | --- |
| 09:30–09:50 | `preopen` | record the day's open equity, $1,000 TQQQ smoke round trip |
| 09:50–10:05 | `noop` | gap while the opening bar completes |
| 10:05 | `entry` | 3-vote signal → ranked families → buy 24% equity slices, place −5% stops |
| 10:05–15:40 | `manage` | kill switch at −5%, top-up on strength, ratchet trailing stops |
| 15:40–16:00 | `flatten` | cancel orders, close positions, top up fills to the 12-fill floor |

Signals use Yahoo Finance's public chart API because predicted.gg serves no
quotes by design ("each bot supplies its own market data").

## Notes

- Zero real money: paper trading only. No card, deposit or wallet is involved.
- No secrets in the repository: the API key lives in the operator's
  environment (`.secrets/`), and `state/` (live state, logs) is gitignored.
- Only `asset_class: "stock"` orders are sent; the one `crypto` order in
  `PREDICTED.json` is the far-below-touch `BTC-USD` $1 bind limit that never
  fills.

---

<sub>Entered on [make.fun](https://make.fun/?ref=2se0v5jr&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
