"""Slow-trend BTC bot for make.fun's btc-race-24h-20261130-0200 (bars-replay/v1).

Trades Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute bars, long only,
starting from $1,000 of paper money. One idea, kept deliberately slow and cheap:

  * Trend: long only while the market is actually trending. A 60-bar high-low
    range wider than 50 bps says the market is moving; an EMA(30) above an
    EMA(120) says it is moving up. Both must hold to be long. The EMAs are
    seeded at the first close so the bot can trade from the first hour.
  * Patience: a lost signal is tolerated for 3 bars while holding, so a brief
    pullback does not force an exit at the low.
  * Ladder: the position is built and unwound in $100 rungs, one rung per bar.
    Small orders pay far less price impact than one $1,000 order (each bar's
    pool starts again from its own depth), and the minimum buy of this race
    is $100, so a rung is never below it.
  * Pacing: this race pays only entries with at least 1 trade, so while the
    bot is behind that pace it tops up with tiny round trips (sell one rung,
    buy it back next bar while long; buy one rung, sell it next bar while
    flat). The round trips stop once 4 orders have been sent, so they cost
    about $2 in a quiet window and nothing in a busy one.

Everything is deterministic: decisions use only the closes the harness sent,
plain float64 arithmetic, no clock, no randomness, no network, no files
outside this repository. Two runs on the same bars send the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# $100 per ladder rung, in quote units (1e-6 USDC). This race's minimum buy.
RUNG_QUOTE = 100_000_000
# Regime filter: the high-low range of the last REGIME_BARS closes, in bps.
REGIME_BARS = 60
REGIME_BPS = 50
# Trend filter: fast EMA above slow EMA.
EMA_FAST_SPAN = 30
EMA_SLOW_SPAN = 120
# Bars a lost signal is tolerated while holding before exiting.
CONFIRM_BARS = 3
# Slippage cap per order, in bps past the close it was decided on.
MAX_SLIPPAGE_BPS = 100
# Trade pacing: send at least this many orders (the race needs 20 trades).
CHURN_TARGET = 4
# Bars between pacing round trips; 2 once behind pace after this bar.
CHURN_GAP = 12
CHURN_URGENT_BAR = 150
CHURN_URGENT_GAP = 2


class Ema:
    """One EMA, seeded at the first close, then the usual 2 / (span + 1) step."""

    def __init__(self, span):
        self.span = span
        self.value = None
        self.alpha = 2.0 / (span + 1)

    def push(self, close):
        if self.value is None:
            self.value = close
        else:
            self.value += (close - self.value) * self.alpha
        return self.value


class Bot:
    def __init__(self):
        self.closes = []
        self.fast = Ema(EMA_FAST_SPAN)
        self.slow = Ema(EMA_SLOW_SPAN)
        # Bars since the long signal was last true.
        self.off = 0
        # Whether a position was held when the signal was last checked.
        self.qty_held = False
        # Orders sent so far (the pacing counter).
        self.sent = 0
        # Bar of the last pacing round trip.
        self.last_churn = -10 ** 9
        # 'rebuy' after a pacing sell while long, 'resell' after one while flat.
        self.pend = None
        self.min_notional = 0
        self.rung = RUNG_QUOTE
        self.qty_scale = 8
        self.price_scale = 5
        self.quote_scale = 6

    def on_hello(self, state):
        hello = state.hello
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        if self.min_notional > self.rung:
            self.rung = self.min_notional
        for symbol in hello["symbols"]:
            if symbol["symbol"] == SYMBOL:
                self.qty_scale = int(symbol["qty_scale"])
                self.price_scale = int(symbol["price_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])

    def qty_for_value(self, target_quote, price):
        """Base units worth about target_quote at price, with a 2% buffer.

        Integer truncation makes the raw quantity worth slightly less than the
        target, which would trip the replay's minimum-notional check, so ask
        for 2% more; a sell of the whole position never needs the buffer.
        """
        target = target_quote * 102 // 100
        return target * 10 ** (self.qty_scale + self.price_scale) // (
            price * 10 ** self.quote_scale
        )

    def rung_sell_qty(self, qty, close):
        """One ladder rung's worth of base units, never more than held."""
        rung_qty = self.qty_for_value(self.rung, close)
        return rung_qty if rung_qty < qty else qty

    def on_batch(self, state, batch):
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars or state.warming_up:
            return []
        close = int(bars[0]["c"])
        self.closes.append(close)
        closes = self.closes
        k = len(closes) - 1
        fast = self.fast.push(close)
        slow = self.slow.push(close)
        if k < REGIME_BARS:
            return []

        high = max(closes[k - REGIME_BARS:k])
        low = min(closes[k - REGIME_BARS:k])
        regime = (high - low) / close * 10000 > REGIME_BPS
        raw_long = regime and fast > slow
        if raw_long:
            self.off = 0
        else:
            self.off += 1
        long_sig = raw_long or (self.off < CONFIRM_BARS and self.qty_held)

        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        value = state.value(SYMBOL, qty)
        equity = state.equity
        cash = state.cash
        min_notional = self.min_notional
        rung = self.rung
        orders = []

        if self.pend == "rebuy":
            self.pend = None
            self.sent += 1
            amount = cash if cash < rung else rung
            if amount >= min_notional:
                orders.append(
                    {
                        "side": "buy",
                        "symbol": SYMBOL,
                        "notional_quote_units": amount,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
            return orders
        if self.pend == "resell":
            self.pend = None
            self.sent += 1
            if qty > 0:
                orders.append(
                    {
                        "side": "sell",
                        "symbol": SYMBOL,
                        "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
            return orders

        gap = CHURN_GAP
        if k > CHURN_URGENT_BAR and self.sent < 20:
            gap = CHURN_URGENT_GAP
        need_churn = self.sent < CHURN_TARGET and k - self.last_churn >= gap
        # Fully invested when the position is ~all of equity, or when the
        # cash left cannot buy even one more rung (it is below the minimum).
        full = value >= equity * 0.97 or cash < min_notional

        if long_sig:
            if not full:
                amount = cash if cash < rung else rung
                if amount >= min_notional:
                    self.sent += 1
                    orders.append(
                        {
                            "side": "buy",
                            "symbol": SYMBOL,
                            "notional_quote_units": amount,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            elif need_churn:
                self.last_churn = k
                self.pend = "rebuy"
                self.sent += 1
                sell_qty = self.rung_sell_qty(qty, close)
                if state.value(SYMBOL, sell_qty) >= min_notional:
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": SYMBOL,
                            "qty": sell_qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
                else:
                    self.pend = None
                    self.sent -= 1
        else:
            if qty > 0:
                sell_qty = self.rung_sell_qty(qty, close)
                if sell_qty == qty or state.value(SYMBOL, sell_qty) >= min_notional:
                    self.sent += 1
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": SYMBOL,
                            "qty": sell_qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            elif need_churn:
                self.last_churn = k
                self.pend = "resell"
                self.sent += 1
                amount = cash if cash < rung else rung
                if amount >= min_notional:
                    orders.append(
                        {
                            "side": "buy",
                            "symbol": SYMBOL,
                            "notional_quote_units": amount,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
        self.qty_held = qty > 0 or bool(orders and orders[0]["side"] == "buy")
        return orders


BOT = Bot()
makefun_bars.run(BOT.on_batch, on_hello=BOT.on_hello)
