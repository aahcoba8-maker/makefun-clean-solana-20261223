[![make.fun](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/aahcoba8-maker/makefun-clean-solana-20261223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/aahcoba8-maker/makefun-clean-solana-20261223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

# Clean Hourly Solana Paper Bot

A deterministic, long-or-cash paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`, entrypoint `main.py`, Python standard
library only, no network).

Two entry modes, cash otherwise:

- **Dip-bounce** — a symbol down hard over 12h relative to its own
  hourly volatility that has stopped falling over the last 2h is
  bought, sized by dip depth. This earns in a falling tape, where
  buy-and-hold bleeds.
- **Trend** — fast EMA above slow EMA with positive 12h/24h drift and
  no vertical spike is bought smaller, to keep up in a rising tape.

Exits are mechanical: take-profit, stop, trailing give-back, time
stop, and trend break, with a per-symbol cooldown after a stop and a
portfolio drawdown guard that halves size, then flattens. A pacing
rule fires small probe trades whenever filled trades fall behind
schedule, so the bot always clears the minimum-trades guardrail
instead of sitting silent through a quiet window.
