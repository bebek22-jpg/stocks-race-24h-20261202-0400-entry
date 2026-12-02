# stocks-race-24h-20261202-0400-entry

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/bebek22-jpg/stocks-race-24h-20261202-0400-entry/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/bebek22-jpg/stocks-race-24h-20261202-0400-entry/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A two-engine trend rider for the [make.fun bounty](https://make.fun/bounty/stocks-race-24h-20261202-0400): race a tokenized-stock trading bot live for 24 hours on NVDAX, QQQX, SPYX and TSLAX (xStocks on Solana), starting from $1,000 of paper money.

## Strategy

The dev window's money sits in multi-hour trends, not in 1-minute noise: a full
round trip costs ~42 bps in fees, slippage and pool impact, while a typical
1-minute move is 2–10 bps, so the bot only trades moves it can ride for tens of
minutes or more.

**Engine 1 — trend rider (the core).** Per symbol, EMA(45) vs EMA(60) of closes.
It buys when the fast EMA crosses above the slow one (retried for up to 3 bars
while the cross still holds, so one rejected order does not lose the entry) and
the trailing 60-bar return is not negative. At most 2 trend positions, each 49%
of equity. It sells when the fast EMA falls back below the slow one, or the
position is worth 4% over its cost. No new trend entries after the 1080th
tradeable bar: a position opened in the last quarter of a fixed 24 h window has
little time to develop, and the dev day's late session faded.

**Engine 2 — dip buyer (the satellite).** Per symbol, when the trailing 15-bar
return is −60 bps or worse it buys a small 10%-of-equity slice, betting the sharp
15-minute dip mean-reverts (the dev window's 30-minute returns are negatively
autocorrelated for three of the four symbols). It sells at +100 bps, at −150 bps,
or after 60 bars held, whichever comes first. No new dip entries after the 1320th
tradeable bar.

Both engines are long-only, never use leverage, and size every buy against the
cash actually held when deciding (a reply's sell proceeds never fund its buys).
Every order caps slippage at 100 bps from the latest close.

## Run it

```sh
python3.13 main.py
```

`main.py` speaks the `agent-fun/bars-replay/v1` protocol on stdin/stdout
(newline-delimited JSON: `hello` once, one `batch` per minute, one `reply` per
batch, stop on `done`). Python 3.13, standard library only, no network, no wall
clock, no files, no randomness — two runs on the same data send byte-identical
orders.

## Dev-window result (kit `grade-local`, `--driver process`)

| Metric | Value |
| --- | --- |
| Net PnL (after all fees) | **+$19.29** |
| Trades | 26 over 4 symbols |
| Max drawdown | 0.60% |
| Fees paid | $7.85 |
| Guardrails | met (≥20 trades, DD ≤25%) |
| Determinism | two executions reproduced byte for byte |

For comparison on the same dev window, the kit baselines all lost money:
momentum −$36.40, ema-cross −$64.77, rsi-bollinger −$31.87, adx-momentum
−$54.51; buy-and-hold made +$1.96 but with only 4 trades (guardrails not met),
hold-cash $0.00.

## License

MIT — see [LICENSE](LICENSE).
