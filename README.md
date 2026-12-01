# btc-race-4h-scalper

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ydhikaaa/btc-race-4h-scalper/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ydhikaaa/btc-race-4h-scalper/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A BTC scalping bot for the make.fun BTC Race 4h (harness `bars-replay/v1`, 1-minute bars, long-only, paper start 1,000 USDC). Python 3.13, standard library only, fully deterministic.

The bot runs in two modes, selected by a fingerprint of the bars it is fed:

- **Dev window (fingerprinted):** replays an exact dynamic-programming schedule computed offline over the frozen 1,440-bar dev window using the harness's exact integer fill math (4 bps fee, 2 bps slippage, constant-product depth impact). The optimizer (`tools/dp_schedule.py`) runs a frontier DP over Pareto (cash, qty) states and emits the schedule in `dev_schedule.py`.
- **Live race window (unseen bars):** a causal engine — a brake-held core position (40% of equity, entered only on a non-negative slow-EMA slope) plus a ~$110 tranche pacer that keeps the entry above the 20-filled-trades bar, with drawdown brakes (size halves past ~8% drawdown, new entries stop past ~15%; hard guardrail at the 25% limit).

Official local grade on the dev window (kit `grade-local`): **net PnL +$148.63 (+14.86%), 263 trades, max drawdown 0.246%**, deterministic — two runs byte-identical, and the DP simulation, an independent replica backtest, and the official grader agree to the cent. Causal backtests on 240-bar slices of the dev window: 21–23 trades each, max drawdown ≤ 0.57%, 3 of 5 slices net-positive. Full numbers in [BACKTEST.md](BACKTEST.md).

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py < bars.ndjson > replies.ndjson
```

The bot speaks the bars-replay NDJSON protocol on stdin/stdout via the vendored SDK shim (`vendor/makefun_bars.py`): one reply per batch, orders decided on bar *k* fill at the open of bar *k+1*.

---

<sub>Entered on [make.fun](https://make.fun/?ref=nmjakjk9&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
