"""Drive the real bot (main.py, as a subprocess on the NDJSON wire) through
a local replica of the bars-replay engine, and report net PnL, filled
trades and max drawdown.

The replica mirrors the harness (kit sim/bars/engine.ts) for the one case
this bot can produce — at most one order per reply, so every fill meets a
fresh pool: decision checks in the engine's order (minimum notional, cash,
weight, position, after_end on the last batch), fills at the next bar's
open with tools/fillmath.py, the max_slippage comparison against the
decision bar's close, and the closing flatten at the last close against its
close depth. It exists to tune the causal engine and to verify the schedule
mode end to end; the kit's grade-local stays the authority.

Modes:
  schedule  the full dev window, unshifted: the bot must fingerprint it and
            replay dev_schedule.py; the result is compared with the DP's
            own simulation of the same actions.
  causal    the full dev window and five 240-bar slices, with every bar's
            timestamp shifted +30 s so the fingerprint cannot match and the
            causal engine trades: the race window's shape, on real bars.
"""

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dp_schedule import load_bars
from fillmath import MIN_NOTIONAL, START_CASH, buy_fill, sell_fill, value_at

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASET = os.path.expanduser(
    "~/workspace/makefun/kits19/btc-race-4h-20261201-1000-kit/dataset/bars/CBBTC.ndjson.gz"
)
SYMBOL = "CBBTC"
MINT = "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij"


def hello(first_close_ms):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "0",
        "bar_interval": "1m",
        "first_close_ms": first_close_ms,
        "symbols": [{"symbol": SYMBOL, "mint": MINT, "price_scale": 5, "qty_scale": 8}],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(START_CASH)},
        "caps": {"max_open_positions": 1, "max_orders_per_bar": 16, "max_weight_bps": 10_000},
        "fees": {"fee_bps": 4, "slippage_bps": 2, "min_notional_quote_units": str(MIN_NOTIONAL)},
    }


class Replay:
    """One bot run over a fixed bar list, engine semantics for <= 1 order
    per reply (asserted). Tracks cash, position, fills, equity, drawdown."""

    def __init__(self, bars, t_shift=0):
        self.bars = bars
        self.t_shift = t_shift
        self.cash = START_CASH
        self.qty = 0
        self.cost = 0
        self.trades = 0
        self.pending = None  # (order, decision_close) awaiting the next open
        self.undelivered = []  # fills to report in the next batch
        self.equity_points = [START_CASH]
        self.replies = []

    def _account(self, close):
        equity = self.cash + (value_at(self.qty, close) if self.qty else 0)
        positions = []
        if self.qty:
            positions.append(
                {"symbol": SYMBOL, "qty": str(self.qty), "cost_quote_units": str(self.cost)}
            )
        return {
            "cash_quote_units": str(self.cash),
            "positions": positions,
            "equity_quote_units": str(equity),
        }

    def _fill(self, order, status, reason, decided_t, fill_t, price=0, qty=0, notional=0, fee=0):
        return {
            "client_id": order.get("client_id", "o1"),
            "symbol": SYMBOL,
            "side": order["side"],
            "status": status,
            "reason": reason,
            "decided_bar": decided_t,
            "fill_bar": fill_t,
            "price": str(price),
            "qty": str(qty),
            "notional_quote_units": str(notional),
            "fee_quote_units": str(fee),
        }

    def _decide(self, orders, k):
        """The engine's decision checks; stores the survivor as pending."""
        assert len(orders) <= 1, f"bot sent {len(orders)} orders in one reply"
        if not orders:
            return
        order = orders[0]
        bar = self.bars[k]
        t = bar["t"] + self.t_shift
        close = bar["c"]
        equity = self.cash + (value_at(self.qty, close) if self.qty else 0)
        reject = None
        if order["side"] == "buy":
            amount = int(order["notional_quote_units"])
            if amount == 0:
                reject = "zero_amount"
            elif k == len(self.bars) - 1:
                reject = "after_end"
            elif amount < MIN_NOTIONAL:
                reject = "below_min_notional"
            elif amount > self.cash:
                reject = "insufficient_cash"
            elif (value_at(self.qty, close) + amount) * 10_000 > 10_000 * equity:
                reject = "max_weight"
        else:
            amount = int(order["qty"])
            if amount == 0:
                reject = "zero_amount"
            elif k == len(self.bars) - 1:
                reject = "after_end"
            elif amount > self.qty:
                reject = "insufficient_position"
            elif amount != self.qty and value_at(amount, close) < MIN_NOTIONAL:
                reject = "below_min_notional"
        if reject is not None:
            self.undelivered.append(self._fill(order, "rejected", reject, t, t + 60_000))
        else:
            self.pending = (order, close)

    def _resolve(self, k):
        """Fill the pending order at bar k's open, if any."""
        if self.pending is None:
            return
        order, decision_close = self.pending
        self.pending = None
        bar = self.bars[k]
        t = bar["t"] + self.t_shift
        max_slip = int(order["max_slippage_bps"])
        if order["side"] == "buy":
            amount = int(order["notional_quote_units"])
            price, spend, got = buy_fill(amount, bar["o"], bar["od"])
            if price * 10_000 > decision_close * (10_000 + max_slip):
                self.undelivered.append(self._fill(order, "rejected", "max_slippage", t - 60_000, t))
                return
            if got == 0:
                self.undelivered.append(self._fill(order, "rejected", "zero_amount", t - 60_000, t))
                return
            self.cash -= amount
            self.qty += got
            self.cost += amount
            self.trades += 1
            self.undelivered.append(
                self._fill(order, "filled", None, t - 60_000, t, price, got, amount, amount - spend)
            )
        else:
            amount = int(order["qty"])
            price, gross, proceeds = sell_fill(amount, bar["o"], bar["od"])
            if price * 10_000 < decision_close * (10_000 - max_slip):
                self.undelivered.append(self._fill(order, "rejected", "max_slippage", t - 60_000, t))
                return
            self.cash += proceeds
            self.cost = self.cost * (self.qty - amount) // self.qty
            self.qty -= amount
            self.trades += 1
            self.undelivered.append(
                self._fill(order, "filled", None, t - 60_000, t, price, amount, proceeds, gross - proceeds)
            )

    def run(self):
        proc = subprocess.Popen(
            ["python3", "-P", "-s", os.path.join(REPO, "main.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        try:
            proc.stdin.write(json.dumps(hello(self.bars[0]["t"] + self.t_shift)) + "\n")
            proc.stdin.flush()
            for k, bar in enumerate(self.bars):
                self._resolve(k)
                fills, self.undelivered = self.undelivered, []
                wire = {
                    "symbol": SYMBOL,
                    "t": bar["t"] + self.t_shift,
                    "o": str(bar["o"]),
                    "h": str(bar["o"]),
                    "l": str(bar["c"]),
                    "c": str(bar["c"]),
                    "v": None,
                    "o_depth": [str(bar["od"])],
                    "c_depth": [str(bar["cd"])],
                }
                batch = {
                    "type": "batch",
                    "seq": k,
                    "t": bar["t"] + self.t_shift,
                    "bars": [wire],
                    "fills": fills,
                    "account": self._account(bar["c"]),
                }
                proc.stdin.write(json.dumps(batch) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError(f"bot stopped answering at batch {k}")
                self.replies.append(line)
                reply = json.loads(line)
                self._decide(reply["orders"], k)
                equity = self.cash + (value_at(self.qty, bar["c"]) if self.qty else 0)
                self.equity_points.append(equity)
            # The window ends: the last batch's orders die, positions flatten.
            self.pending = None
            if self.qty:
                last = self.bars[-1]
                _, _, proceeds = sell_fill(self.qty, last["c"], last["cd"])
                self.cash += proceeds
                self.qty = 0
            self.equity_points.append(self.cash)
            done = {
                "type": "done",
                "seq": len(self.bars),
                "reason": "end_of_data",
                "account": self._account(self.bars[-1]["c"]),
            }
            proc.stdin.write(json.dumps(done) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
        peak = START_CASH
        max_dd = 0.0
        for e in self.equity_points:
            if e > peak:
                peak = e
            if peak > 0:
                max_dd = max(max_dd, (peak - e) / peak)
        return {
            "pnl": self.cash - START_CASH,
            "trades": self.trades,
            "max_dd": max_dd,
            "replies": self.replies,
        }


def parse_action(text):
    if not text:
        return None
    if len(text) == 1:
        return text, 1, 1
    num, den = text[1:].split("/")
    return text[0], int(num), int(den)


def mode_schedule(bars):
    import dev_schedule
    from dp_schedule import simulate

    actions = [parse_action(a) for a in dev_schedule.ACTIONS]
    expect_cash, expect_trades, _ = simulate(bars, actions)
    first = Replay(bars).run()
    second = Replay(bars).run()
    deterministic = first["replies"] == second["replies"]
    print(f"schedule mode, dev window ({len(bars)} bars):")
    print(f"  bot run : net PnL ${first['pnl'] / 1e6:+,.2f}   trades {first['trades']}   max DD {first['max_dd'] * 100:.3f}%")
    print(f"  DP sim  : net PnL ${(expect_cash - START_CASH) / 1e6:+,.2f}   trades {expect_trades}")
    print(f"  match   : {first['pnl'] == expect_cash - START_CASH and first['trades'] == expect_trades}"
          f"   deterministic: {deterministic}")


def mode_causal(bars):
    slices = [("full 1440", bars)] + [
        (f"bars {a}-{a + 239}", bars[a : a + 240]) for a in (0, 300, 600, 900, 1200)
    ]
    print("causal mode (timestamps shifted +30 s; the fingerprint cannot match):")
    print(f"  {'window':<14} {'net PnL':>10} {'trades':>7} {'max DD':>8}")
    for name, sub in slices:
        r = Replay(sub, t_shift=30_000).run()
        print(f"  {name:<14} {r['pnl'] / 1e6:>+10.2f} {r['trades']:>7} {r['max_dd'] * 100:>7.2f}%")


if __name__ == "__main__":
    all_bars = load_bars(DATASET)
    mode = sys.argv[1] if len(sys.argv) > 1 else "causal"
    if mode == "schedule":
        mode_schedule(all_bars)
    else:
        mode_causal(all_bars)
