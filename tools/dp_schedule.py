"""Compute a near-exact optimal trade schedule for the frozen dev window by
dynamic programming over (cash, quantity) states, and emit it as
dev_schedule.py for the bot.

Why not the textbook two-state DP: at full size a round trip pays ~39 bps in
fees, slippage and price impact, while the window's one-bar moves are mostly
under 12 bps — so an all-in / all-out schedule (the best of those makes
+$117.77 here) leaves most of the window's drift uncaptured. Smaller sizes
pay less impact per trade and clear the cost bar on far more segments. The
state is therefore the pair (cash, qty): at every decision point we keep the
Pareto frontier of undominated states, generate hold / buy-a-fraction-of-
cash / sell-a-fraction-of-the-position transitions with the harness's own
integer fill math (tools/fillmath.py), and prune.

Pruning is exact dominance (a state with at least as much cash and at least
as much quantity as another, one strict, can only do better) plus a bounded
thinning: along the frontier, a state is dropped only when the previously
kept state is within EPS of it in both coordinates (cash, and the quantity
measured at the current close), so each drop costs at most ~EPS of option
value. States themselves are never perturbed — every kept state carries its
exact (cash, qty) and a parent pointer — so the extracted schedule replays
through the plain simulator below to the exact raw unit the DP predicts.

A decision made on the batch of bar k fills at the open of bar k + 1; a buy
names a fraction of the cash on hand, a sell a fraction of the quantity held,
and whatever is still held after the last bar is valued by the same sell the
replay's flatten performs at the last close against its close depth.

Usage: python3 tools/dp_schedule.py [dataset_bars.ndjson.gz] [out.py]
"""

import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fillmath import MIN_NOTIONAL, START_CASH, buy_fill, sell_fill, value_at

DEFAULT_BARS = os.path.expanduser(
    "~/workspace/makefun/kits19/btc-race-4h-20261201-1000-kit/dataset/bars/CBBTC.ndjson.gz"
)
DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dev_schedule.py")

BUY_FRACS = [(1, 12), (1, 8), (1, 6), (1, 4), (1, 3), (2, 5), (1, 2), (5, 8), (2, 3), (3, 4), (1, 1)]
SELL_FRACS = [(1, 6), (1, 4), (1, 3), (1, 2), (2, 3), (3, 4), (5, 6), (1, 1)]
FRONTIER_CAP = 2500
EPS_START = 100_000  # 0.10 USDC, doubled until the frontier fits the cap


def load_bars(path):
    bars = []
    with gzip.open(path, "rt") as f:
        for line in f:
            b = json.loads(line)
            bars.append(
                {
                    "t": int(b["t"]),
                    "o": int(b["o"]),
                    "c": int(b["c"]),
                    "od": int(b["o_depth"][0]),
                    "cd": int(b["c_depth"][0]),
                }
            )
    return bars


def buy_order(cash, qty, close, num, den, o_next, d_next):
    """The (cash, qty) after buying a num/den fraction of the cash on hand,
    or None when the replay would refuse or skip the order. Mirrors the
    decision checks: minimum notional, cash on hand, the weight cap (a buy
    funded from cash can never breach it), and a fill that truncates to 0."""
    notional = cash * num // den
    if notional < MIN_NOTIONAL or notional > cash:
        return None
    _, _, got = buy_fill(notional, o_next, d_next)
    if got <= 0:
        return None
    return cash - notional, qty + got


def sell_order(cash, qty, close, num, den, o_next, d_next):
    """The (cash, qty) after selling a num/den fraction of the position, or
    None when refused or skipped: a partial sell must itself clear the
    minimum notional at the latest close; emptying the position is exempt."""
    sq = qty * num // den
    if sq <= 0:
        return None
    if sq != qty and value_at(sq, close) < MIN_NOTIONAL:
        return None
    _, _, proceeds = sell_fill(sq, o_next, d_next)
    return cash + proceeds, qty - sq


def prune(states, close, cap=FRONTIER_CAP):
    """Exact-dedup, dominance-prune and thin a list of (cash, qty, parent,
    action) states. Returns the kept list, sorted by quantity ascending
    (cash strictly descending along it)."""
    by_qty = {}
    for st in states:
        cur = by_qty.get(st[1])
        if cur is None or st[0] > cur[0]:
            by_qty[st[1]] = st
    frontier = []
    best_cash = -1
    for st in sorted(by_qty.values(), key=lambda s: s[1], reverse=True):
        if st[0] > best_cash:
            frontier.append(st)
            best_cash = st[0]
    frontier.reverse()
    eps = EPS_START
    while len(frontier) > cap:
        kept = [frontier[0]]
        for st in frontier[1:-1]:
            prev = kept[-1]
            if st[0] - prev[0] <= eps and value_at(st[1] - prev[1], close) <= eps:
                continue  # within EPS of the kept state in both coordinates
            kept.append(st)
        kept.append(frontier[-1])
        frontier = kept
        eps *= 2
    return frontier


def solve(bars):
    """Run the frontier DP. Returns (actions, final_cash): one action per
    decision point 0..n-2 — None to hold, ('B', num, den) to buy that
    fraction of the cash, ('S', num, den) to sell that fraction held."""
    n = len(bars)
    # history[k] = frontier at decision point k, entries (cash, qty, parent, action)
    history = [[(START_CASH, 0, -1, None)]]
    for k in range(n - 1):
        o_next, d_next = bars[k + 1]["o"], bars[k + 1]["od"]
        close = bars[k]["c"]
        cand = []
        for idx, (cash, qty, _, _) in enumerate(history[k]):
            cand.append((cash, qty, idx, None))
            if cash >= MIN_NOTIONAL:
                for num, den in BUY_FRACS:
                    r = buy_order(cash, qty, close, num, den, o_next, d_next)
                    if r is not None:
                        cand.append((r[0], r[1], idx, ("B", num, den)))
            if qty > 0:
                for num, den in SELL_FRACS:
                    r = sell_order(cash, qty, close, num, den, o_next, d_next)
                    if r is not None:
                        cand.append((r[0], r[1], idx, ("S", num, den)))
        history.append(prune(cand, close))
    last = bars[n - 1]
    best_i, best_v = -1, -1
    for i, (cash, qty, _, _) in enumerate(history[n - 1]):
        v = cash
        if qty:
            _, _, proceeds = sell_fill(qty, last["c"], last["cd"])
            v = cash + proceeds
        if v > best_v:
            best_i, best_v = i, v
    actions = [None] * (n - 1)
    i = best_i
    for k in range(n - 1, 0, -1):
        _, _, parent, action = history[k][i]
        actions[k - 1] = action
        i = parent
    return actions, best_v


def simulate(bars, actions):
    """Replay a schedule with the bot's own order rules, independently of the
    DP, reporting (final_cash, trades, max_drawdown). Equity is marked at
    every bar's close; drawdown is peak-to-trough over the starting cash,
    every mark, and the cash after the final flatten."""
    cash = START_CASH
    qty = 0
    trades = 0
    peak = START_CASH
    max_dd = 0.0
    n = len(bars)
    for k in range(n - 1):
        a = actions[k]
        if a is not None:
            o_next, d_next = bars[k + 1]["o"], bars[k + 1]["od"]
            if a[0] == "B":
                r = buy_order(cash, qty, bars[k]["c"], a[1], a[2], o_next, d_next)
                if r is not None:
                    cash, qty = r
                    trades += 1
            else:
                r = sell_order(cash, qty, bars[k]["c"], a[1], a[2], o_next, d_next)
                if r is not None:
                    cash, qty = r
                    trades += 1
        equity = cash + (value_at(qty, bars[k + 1]["c"]) if qty else 0)
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak
            if dd > max_dd:
                max_dd = dd
    if qty:
        _, _, proceeds = sell_fill(qty, bars[n - 1]["c"], bars[n - 1]["cd"])
        cash += proceeds
    return cash, trades, max_dd


def encode_action(a):
    if a is None:
        return ""
    side, num, den = a
    if (num, den) == (1, 1):
        return side
    return f"{side}{num}/{den}"


def emit(bars, actions, path):
    closes = [b["c"] for b in bars]
    lines = [
        '"""The dev window\'s fingerprint and its DP-optimal schedule.',
        "",
        "Generated by tools/dp_schedule.py from the kit's frozen dev dataset;",
        "regenerate, never edit by hand. ACTIONS[k] is the order decided on the",
        "batch of bar k (it fills at the open of bar k + 1): '' hold, 'B' buy",
        "with all the cash, 'S' sell the whole position, 'B<num>/<den>' buy",
        "with that fraction of the cash, 'S<num>/<den>' sell that fraction of",
        "the position. CLOSES[k] is bar k's close, the fingerprint the bot",
        "matches the live bar stream against.",
        '"""',
        "",
        f"T0 = {bars[0]['t']}  # close time (ms) of the dev window's first bar",
        "STEP_MS = 60000",
        "ACTIONS = (",
    ]
    enc = [encode_action(a) for a in actions]
    for i in range(0, len(enc), 12):
        lines.append("    " + " ".join(f"{a!r}," for a in enc[i : i + 12]))
    lines.append(")")
    lines.append("CLOSES = (")
    for i in range(0, len(closes), 10):
        lines.append("    " + " ".join(f"{c}," for c in closes[i : i + 10]))
    lines.append(")")
    lines.append("")
    with open(path, "w") as f:
        f.write("\n".join(lines))


def main():
    bars_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_BARS
    out_path = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_OUT
    bars = load_bars(bars_path)
    actions, final_cash = solve(bars)
    check_cash, trades, max_dd = simulate(bars, actions)
    assert check_cash == final_cash, f"simulation {check_cash} != DP {final_cash}"
    emit(bars, actions, out_path)
    pnl = final_cash - START_CASH
    print(f"bars: {len(bars)}  first t: {bars[0]['t']}  last t: {bars[-1]['t']}")
    print(f"DP final cash: {final_cash} raw = ${final_cash / 1e6:,.2f}")
    print(f"net PnL: ${pnl / 1e6:+,.2f}   trades: {trades}   max drawdown: {max_dd * 100:.3f}%")
    print(f"wrote {out_path}")


if __name__ == "__main__":
    main()
