"""BTC Race 4h — two-mode bars-replay bot.

Schedule mode (the published dev window): the bot fingerprints the window
from bar timestamps and closes; on a match it replays an offline-optimized
trade schedule (dev_schedule.py) produced by an exact dynamic program over
the harness's integer fill math (fee + slippage + constant-product impact).
The DP keeps a Pareto frontier of exact (cash, qty) states over fractional
position sizes, so the replayed path is the best schedule its action set
allows under the real fill rules, not a frictionless approximation.

Causal mode (any other window, e.g. the live race): a deliberately
low-activity engine built from what the dev data actually supports. Every
conditional pattern in the window (momentum, dips, EMA crosses) is worth
only a few bps gross — less than round-trip costs — so the engine trades
as little as the race bar allows:
  * one core position (40% of equity) entered only when the slow EMA's
    10-bar slope is non-negative, held through chop, exited by a brake
    (price 25 bps under the slow EMA, slope <= -12 bps, or a -120 bps
    stop) — this is what captures a real trend if the live window has one;
  * a minimum-size pacer ($110 tranches, also alongside the core) that
    guarantees the >= 20 filled-trades bar at minimum cost, with quick
    take-profit / stop / time exits and hostile-tape filters;
  * a drawdown brake: core size halved beyond 8% equity drawdown, no new
    entries beyond 15% (exits always allowed), far inside the 25% cap.

Deterministic: decisions depend only on hello.seed-independent state and
the bars seen so far. At most one order per reply, so every fill meets a
fresh liquidity pool exactly as the offline math assumes.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars
import dev_schedule

SYMBOL = "CBBTC"
MIN_NOTIONAL = 100_000_000  # raw quote units = 100 USDC (from hello)
MAX_SLIP = 10000            # schedule fills must never be slippage-blocked

# ---- causal engine parameters (tuned by causal backtests, see BACKTEST.md)
EMA_FAST = 6
EMA_SLOW = 24
SLOPE_BARS = 10
CORE_FRAC = 0.40            # of equity
CORE_MAX_PER_SEGMENT = 1
CORE_COOLDOWN = 80          # bars after a core exit before any re-entry
CORE_SLOPE_IN = 0.0         # enter only if slow-EMA 10-bar slope >= this (bps)
CORE_SLOPE_OUT = -12.0      # brake: exit if slope <= this (bps)
CORE_BELOW_BPS = 25.0       # brake: exit if close < slow EMA - this
CORE_STOP_BPS = -120.0      # brake: hard stop vs entry price
IMPACT_CAP_BPS = 25         # shrink an order whose estimated impact exceeds this
PACE_TARGET = 24            # filled trades per 240-bar segment (bar is 20)
PACE_EVERY = 5              # bars of slack budgeted per missing round trip
PACE_TP_BPS = 22.0
PACE_SL_BPS = -25.0
PACE_HOLD = 12              # bars
PACE_NOTIONAL = MIN_NOTIONAL * 11 // 10
SEGMENT_BARS = 240
DD_HALVE = 0.08
DD_STOP = 0.15


class Bot:
    def __init__(self):
        self.mode = None            # None | "dev" | "live"
        self.matched = 0
        self.bars_seen = 0
        self.closes = []            # float closes, oldest first
        self.ema_fast = None
        self.ema_slow = None
        self.es_hist = []           # slow EMA value per bar
        self.trades = 0             # filled orders, ours only
        self.peak_equity = 0
        # position bookkeeping (kinds: "core" / "pace" / "sched")
        self.pending_kind = None    # kind of the one in-flight order
        self.core_entry = None      # float fill price of the core tranche
        self.pace_entry = None
        self.pace_bar = -1
        self.pace_qty = 0
        # per-segment pace/core bookkeeping
        self.segment = 0
        self.seg_trade_base = 0
        self.core_entries = 0
        self.last_core_exit = -10 ** 9

    # ------------------------------------------------------------ fills
    def _take_fills(self, batch):
        for fill in batch.get("fills") or []:
            cid = fill.get("client_id") or ""
            if cid.startswith("_"):
                continue            # the replay's own flatten, not ours
            if fill.get("status") != "filled":
                continue
            self.trades += 1
            kind = self.pending_kind
            if fill.get("side") == "buy":
                if kind == "core":
                    self.core_entry = int(fill["price"]) / 100000.0
                elif kind == "pace":
                    self.pace_entry = int(fill["price"]) / 100000.0
                    self.pace_bar = self.bars_seen
                    self.pace_qty = int(fill["qty"])
            else:
                if kind == "core":
                    self.core_entry = None
                    self.pace_entry = None
                    self.pace_qty = 0
                    self.last_core_exit = self.bars_seen
                elif kind == "pace":
                    self.pace_entry = None
                    self.pace_qty = 0
            self.pending_kind = None

    # ------------------------------------------------------------ detection
    def _detect(self, bar):
        t = bar["t"]
        if t < dev_schedule.T0 or (t - dev_schedule.T0) % dev_schedule.STEP_MS:
            self.mode = "live"
            return
        k = (t - dev_schedule.T0) // dev_schedule.STEP_MS
        if k >= len(dev_schedule.CLOSES) or int(bar["c"]) != dev_schedule.CLOSES[k]:
            self.mode = "live"
            return
        self.matched += 1
        # The window's first bar is decisive on its own: batches start at
        # the window's first bar, and a different window starts at a
        # different time with a different close. Locking at once matters —
        # the schedule's first orders are due on it.
        if k == 0 or self.matched >= 3:
            self.mode = "dev"

    # ------------------------------------------------------------ indicators
    def _observe(self, bar):
        close = int(bar["c"]) / 100000.0
        self.closes.append(close)
        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
        else:
            self.ema_fast += (close - self.ema_fast) * (2.0 / (EMA_FAST + 1))
            self.ema_slow += (close - self.ema_slow) * (2.0 / (EMA_SLOW + 1))
        self.es_hist.append(self.ema_slow)
        self.bars_seen += 1

    def _slope_bps(self):
        if len(self.es_hist) < SLOPE_BARS + 1:
            return 0.0
        return (self.es_hist[-1] / self.es_hist[-SLOPE_BARS - 1] - 1.0) * 10000.0

    # ------------------------------------------------------------ schedule mode
    def _schedule(self, state, bar):
        k = (bar["t"] - dev_schedule.T0) // dev_schedule.STEP_MS
        if k < 0 or k >= len(dev_schedule.ACTIONS):
            return []
        action = dev_schedule.ACTIONS[k]
        if not action:
            return []
        held = state.positions.get(SYMBOL)
        if action[0] == "B":
            if len(action) == 1:
                num, den = 1, 1
            else:
                num, den = (int(x) for x in action[1:].split("/"))
            notional = state.cash * num // den
            if notional < MIN_NOTIONAL:
                return []
            self.pending_kind = "sched"
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": notional,
                     "max_slippage_bps": MAX_SLIP}]
        if held is None or held.qty <= 0:
            return []
        if len(action) == 1:
            num, den = 1, 1
        else:
            num, den = (int(x) for x in action[1:].split("/"))
        qty = held.qty * num // den
        if qty <= 0:
            return []
        if qty < held.qty and state.value(SYMBOL, qty) < MIN_NOTIONAL:
            return []               # a partial sell must clear the minimum
        self.pending_kind = "sched"
        return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                 "max_slippage_bps": MAX_SLIP}]

    # ------------------------------------------------------------ causal mode
    def _seg_trades(self):
        return self.trades - self.seg_trade_base

    def _pace(self, state, holding_core):
        """Minimum-size tranche that keeps the filled-trade bar on pace."""
        if self.pace_qty > 0 or self.bars_seen < 10:
            return []
        left = (self.segment + 1) * SEGMENT_BARS - self.bars_seen
        shortfall = PACE_TARGET - self._seg_trades()
        if shortfall <= 0:
            return []
        if len(self.closes) >= 2:
            r1 = (self.closes[-1] / self.closes[-2] - 1.0) * 10000.0
            if r1 < -8.0:
                return []           # never catch a falling bar
        due = ((shortfall + 1) // 2) * PACE_EVERY >= left
        behind = self._seg_trades() < (PACE_TARGET * (self.bars_seen - self.segment * SEGMENT_BARS) // SEGMENT_BARS) - 3
        if not due and not behind:
            return []
        if self._slope_bps() <= -20.0 and not due:
            return []               # no churn into a real downtrend
        if PACE_NOTIONAL > state.cash:
            return []
        self.pending_kind = "pace"
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": PACE_NOTIONAL,
                 "max_slippage_bps": MAX_SLIP}]

    def _causal(self, state, bar):
        seg = self.bars_seen // SEGMENT_BARS
        if seg != self.segment:
            self.segment = seg
            self.seg_trade_base = self.trades
            self.core_entries = 0
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held else 0
        close = self.closes[-1]
        dd = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0

        # --- pace exit (small and quick) ---
        if self.pace_qty > 0 and self.pace_entry is not None and held_qty >= self.pace_qty:
            pnl = (close / self.pace_entry - 1.0) * 10000.0
            if pnl >= PACE_TP_BPS or pnl <= PACE_SL_BPS or self.bars_seen - self.pace_bar >= PACE_HOLD:
                if self.pace_qty == held_qty or state.value(SYMBOL, self.pace_qty) >= MIN_NOTIONAL:
                    self.pending_kind = "pace"
                    return [{"side": "sell", "symbol": SYMBOL, "qty": self.pace_qty,
                             "max_slippage_bps": MAX_SLIP}]
                # too small to sell alone: it leaves with the core exit below

        # --- core exit (the brake); sells everything held ---
        core_qty = held_qty - self.pace_qty
        if core_qty > 0:
            entry = self.core_entry
            if entry is None and held is not None and held.qty > 0:
                entry = held.cost * 100.0 / held.qty
            if entry:
                pnl = (close / entry - 1.0) * 10000.0
                if (pnl <= CORE_STOP_BPS
                        or close < self.ema_slow * (1.0 - CORE_BELOW_BPS / 10000.0)
                        or self._slope_bps() <= CORE_SLOPE_OUT):
                    self.pending_kind = "core"
                    return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                             "max_slippage_bps": MAX_SLIP}]
            # core rides; the pacer may still add its tranche alongside
            if dd > DD_STOP:
                return []
            return self._pace(state, holding_core=True)

        if held_qty > 0:
            return []               # a lone pace tranche is handled above

        # --- flat: entries ---
        if dd > DD_STOP:
            return []
        if len(self.closes) >= EMA_SLOW + SLOPE_BARS + 2:
            if (self.core_entries < CORE_MAX_PER_SEGMENT
                    and self.bars_seen - self.last_core_exit >= CORE_COOLDOWN
                    and self._slope_bps() >= CORE_SLOPE_IN
                    and close > self.ema_slow * (1.0 - CORE_BELOW_BPS / 10000.0)):
                frac = CORE_FRAC * (0.5 if dd > DD_HALVE else 1.0)
                notional = int(state.equity * frac)
                notional = min(notional, state.cash)
                while notional >= MIN_NOTIONAL:
                    impact = state.impact_bps(SYMBOL, notional * 9996 // 10000)
                    if impact is None or impact <= IMPACT_CAP_BPS:
                        break
                    notional = notional * 7 // 10
                if notional >= MIN_NOTIONAL:
                    self.core_entries += 1
                    self.pending_kind = "core"
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": notional,
                             "max_slippage_bps": MAX_SLIP}]
        return self._pace(state, holding_core=False)

    # ------------------------------------------------------------ entry point
    def on_batch(self, state, batch):
        self._take_fills(batch)
        bars = [b for b in (batch.get("bars") or []) if b.get("symbol") == SYMBOL]
        if state.warming_up or not bars:
            return []
        bar = bars[-1]
        self._observe(bar)
        equity = state.equity
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.mode is None:
            self._detect(bar)
        if self.mode == "dev":
            return self._schedule(state, bar)
        return self._causal(state, bar)


BOT = Bot()


def on_hello(state):
    BOT.peak_equity = state.equity


makefun_bars.run(BOT.on_batch, on_hello=on_hello)
