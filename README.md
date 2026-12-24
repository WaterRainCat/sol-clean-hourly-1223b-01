# sol-clean-hourly-1223b-01

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/WaterRainCat/sol-clean-hourly-1223b-01/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/WaterRainCat/sol-clean-hourly-1223b-01/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly Solana paper-trading bot for the
`agent-fun/bars-replay/v1` replay: volatility-targeted momentum
rotation over the 1h universe (FARTCOIN, JITOSOL, POPCAT, RAY, SOL,
WETH, WIF), written in pure Python 3 standard library with the wire
protocol spoken directly — no vendor shim, no dependencies.

## Strategy

Stay invested only while the tape pays for it. Buy-and-hold must ride
every drawdown at full size; this bot's edge is the cash option plus
concentrating in whatever is actually trending.

- **Starter book.** On the first tradable bar, if warm-up history is
  too short to rank anything, buy the liquid majors SOL / JITOSOL /
  WETH at 20% of equity each, so a straight-up first day is not
  watched from the sidelines.
- **Ranking (every 6h).** Score each symbol by risk-adjusted momentum:
  `(0.5·ret6h + 0.5·ret12h) / (vol12h + 0.2%)`. A symbol is eligible
  only when its 12h return is positive and its close is above its 12h
  EMA. Keep the top three; if nothing is eligible, the target book is
  empty — all cash.
- **Volatility-targeted sizing.** Total exposure is
  `clamp(1.2% / mean vol of the picks, 45%, 90%)`: quiet tape, more
  invested; violent tape, mostly cash. Inside that, weights are
  inverse-volatility, each name capped at 35% of equity and at the
  harness weight cap, so a wild memecoin never gets a major's weight.
- **Rebalance discipline.** Rotations happen every 6 bars and only on
  real change: names leaving the top three are sold whole, names more
  than 10 points overweight are trimmed, underweight names topped up
  (dust under 3% of equity ignored). Sells settle at the next open, so
  buys funded by the proceeds wait one bar.
- **Risk brakes.** A position 4% under its entry close is cut with a
  12h cooldown. Equity 6% under its peak halves every position (at
  most once per 12h) and halves rotation exposure, so the next
  rotation cannot buy the brake back; 10% under the peak exits
  everything and rotations stay in cash while that drawdown lasts —
  both far ahead of the 25% maximum-drawdown guardrail.
- **Activity floor.** The guardrail needs ≥ 8 trades in 72h; if
  harness-confirmed *filled* trades (not submitted orders, which may
  be rejected) are still under 10 by tradable hour 48, a small 6% buy
  is made each bar — best-ranked unheld name first, liquid majors as
  fallback in a bear tape where nothing ranks and the book would
  otherwise sit in cash under the guardrail.

Deterministic by construction: no clock, no randomness, sorted symbol
iteration everywhere, so the grader's two executions produce
byte-identical action logs. Paper money only — orders go to the
replay harness, never a real wallet.

## Run

The grader runs it as `python3 -P -s main.py`, speaking
`agent-fun/bars-replay/v1`: one JSON line per message on stdin
(`hello`, then `batch` lines, finally `done`), exactly one
`{"type":"reply","seq":…,"orders":[…]}` line per batch on stdout.
Locally, pipe any recorded hello/batch stream through it:

```sh
python3 main.py < stream.ndjson
```

## License

MIT — see [LICENSE](LICENSE).

<sub>Entered on [make.fun](https://make.fun/?ref=rn91z3qq&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
