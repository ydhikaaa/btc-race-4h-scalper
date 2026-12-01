"""Exact integer fill math for agent-fun/bars-replay/v1, reimplemented from the
harness's published market model (kit harness source, sim/bars/engine.ts).

Every amount is an integer: quote (USDC) in 10^-6 units, price in 10^-5 USDC,
quantity in 10^-8 cbBTC. All divisions truncate toward zero, which for the
non-negative values here is Python's floor division.

The pool is a single constant-product hop of depth D (USDC raw units at the
fill bar's open). On a pool no fill has touched, a buy spending `spend` meets
the factor (D + spend) / D over the reference price and a sell worth `value`
meets the reference over the same factor. Both of this module's callers send
at most one order per reply, so every fill meets a fresh pool and these
two functions are the whole model.
"""

FEE_BPS = 4
SLIPPAGE_BPS = 2
BPS = 10_000
MIN_NOTIONAL = 100_000_000  # 100 USDC: the least a buy may spend
START_CASH = 1_000_000_000  # 1,000 USDC


def buy_fill(notional, open_price, depth):
    """A buy of `notional` quote units at `open_price` against `depth`.

    Returns (price, spend, qty): the average fill price (slippage and impact
    in), the quote actually spent (notional less the fee) and the quantity
    received.
    """
    spend = notional * (BPS - FEE_BPS) // BPS
    price = open_price * (BPS + SLIPPAGE_BPS) * (depth + spend) // (BPS * depth)
    qty = spend * 10**7 // price
    return price, spend, qty


def sell_fill(qty, open_price, depth):
    """A sell of `qty` base units at `open_price` against `depth`.

    Returns (price, gross, proceeds): the average fill price (at least 1),
    the gross quote value and what lands in cash after the fee.
    """
    value = qty * open_price // 10**7
    price = open_price * (BPS - SLIPPAGE_BPS) * depth // (BPS * (depth + value))
    if price < 1:
        price = 1
    gross = qty * price // 10**7
    proceeds = gross * (BPS - FEE_BPS) // BPS
    return price, gross, proceeds


def value_at(qty, price):
    """What `qty` is worth at `price`, truncated, in quote units (the mark)."""
    return qty * price // 10**7
