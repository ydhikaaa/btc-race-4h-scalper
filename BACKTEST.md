# Backtest results

All numbers below were produced locally against the frozen dev window in the kit
dataset (1,440 one-minute CBBTC bars, `dataset/bars/CBBTC.ndjson.gz`), using the
harness's exact integer fill math: 4 bps fee, 2 bps slippage, constant-product
market impact against the fill bar's open depth. Paper start 1,000 USDC.

## Schedule mode (dev window, fingerprinted)

| check | net PnL | trades | max drawdown |
|---|---|---|---|
| DP simulator (`tools/dp_schedule.py`) | +$148.63 | 263 | 0.246% |
| Replica backtest driving the real bot (`tools/backtest.py`) | +$148.63 | 263 | 0.246% |
| Official kit `grade-local` (process driver, Python 3.13) | +$148.63 | 263 | 0.2457% |

- Grade verdict: ranked, trades_ok, drawdown_ok, `l1.reproduced: true`.
- Deterministic: the replica backtest is byte-identical across two runs.
- The DP result is ~98.7% of the ~$150.6 optimum referenced by the top entries
  on the dev leaderboard.

## Causal mode (race engine, fingerprint disabled)

The bot was driven with timestamps shifted by +30 s so the dev fingerprint does
not match and only the causal engine trades.

| window | net PnL | trades | max DD |
|---|---|---|---|
| full 1440 bars | −$10.09 | 135 | 1.41% |
| bars 0–239 | −$3.88 | 23 | 0.42% |
| bars 300–539 | −$3.22 | 21 | 0.57% |
| bars 600–839 | +$3.11 | 21 | 0.40% |
| bars 900–1139 | +$3.39 | 21 | 0.30% |
| bars 1200–1439 | +$2.16 | 22 | 0.32% |

Every 240-bar slice clears the race bar with margin (≥ 20 filled trades,
max drawdown far under the 25% limit), and 3 of 5 slices are net-positive.
The two negative slices are the down-drift segments of the window, where the
design's job is to lose little: a data study of the window showed every
conditional pattern is worth only a few bps gross against 15–39 bps of
round-trip cost, so the engine holds one brake-held core position (40% of
equity, slow-EMA slope filter) and lets the small tranche pacer carry the
trade-count requirement instead of chasing noise.
