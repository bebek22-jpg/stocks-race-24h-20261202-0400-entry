#!/usr/bin/env python3
"""Two-engine trend rider for the make.fun stocks race (agent-fun/bars-replay/v1).

Strategy (original, designed from the dev window's 1-minute bars of NVDAX/QQQX/SPYX/TSLAX):

  The dev day's money sits in multi-hour trends, not in 1-minute noise: a full round
  trip costs ~42 bps in fees, slippage and pool impact, while a typical 1-minute move
  is 2-10 bps, so the bot only trades moves it can ride for tens of minutes or more.

  Engine 1 -- trend rider (the core). Per symbol, EMA(45) vs EMA(60) of closes.
  It buys when the fast EMA crosses above the slow one (a cross that is still
  confirmed for up to 3 bars, so a single rejected order is retried) and the trailing
  60-bar return is not negative. At most 2 trend positions, each 49% of equity.
  It sells when the fast EMA falls back below the slow one, or the position is worth
  4% over its cost. No new trend entries after the 1080th tradeable bar: a position
  opened in the last quarter of a fixed 24 h window has little time to develop and
  the late session on the dev day faded.

  Engine 2 -- dip buyer (the satellite). Per symbol, when the trailing 15-bar return
  is -60 bps or worse it buys a small 10%-of-equity slice, betting the sharp 15-minute
  dip mean-reverts (the dev window's 30-minute returns are negatively autocorrelated
  for three of the four symbols). It sells at +100 bps, at -150 bps, or after 60 bars
  held, whichever comes first. No new dip entries after the 1320th tradeable bar.

  Both engines are long-only, never use leverage, and size every buy against the cash
  actually held when deciding (sell proceeds of the same reply never fund a buy).
  Every order caps slippage at 100 bps from the latest close. All state is integers
  except the EMAs (float64, deterministic); there is no randomness, no wall clock,
  no network and no file access, so two runs on the same data send byte-identical
  orders.

Protocol: newline-delimited JSON on stdin/stdout (agent-fun/bars-replay/v1).
Reads hello once, answers every batch with exactly one reply echoing its seq,
and stops on done. Standard library only.
"""

import json
import sys

# --- strategy parameters (all in bars / basis points) -----------------------
FAST_SPAN = 45          # fast EMA span, in 1-minute bars
SLOW_SPAN = 60          # slow EMA span, in 1-minute bars
TREND_CONFIRM_BARS = 60  # trailing return lookback for a trend entry
TREND_MAX_POSITIONS = 2
TREND_SIZE_BPS = 4900   # of equity per trend position (cap is 5000 bps)
TREND_TAKE_PROFIT_BPS = 400
TREND_LAST_ENTRY_BAR = 1080  # no new trend entries after this tradeable bar

DIP_LOOKBACK_BARS = 15
DIP_ENTRY_BPS = 60      # buy when the trailing 15-bar return is <= -60 bps
DIP_SIZE_BPS = 1000     # of equity per dip position
DIP_TAKE_PROFIT_BPS = 100
DIP_STOP_BPS = 150
DIP_MAX_HOLD_BARS = 60
DIP_LAST_ENTRY_BAR = 1320  # no new dip entries after this tradeable bar

MAX_SLIPPAGE_BPS = 100
BPS = 10_000


class Ema:
    """An EMA seeded by the mean of its first span of closes."""

    __slots__ = ("span", "warm", "value")

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def push(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


class Series:
    """Per-symbol state: closes, EMAs, and whether the last push crossed up."""

    __slots__ = ("closes", "fast", "slow", "prev_gap")

    def __init__(self):
        self.closes = []
        self.fast = Ema(FAST_SPAN)
        self.slow = Ema(SLOW_SPAN)
        self.prev_gap = None

    def push(self, close):
        """Fold a close in; return True when the fast EMA crossed above the slow."""
        self.closes.append(close)
        self.fast.push(close)
        self.slow.push(close)
        gap = None
        if self.fast.value is not None and self.slow.value is not None:
            gap = self.fast.value - self.slow.value
        crossed = (
            self.prev_gap is not None
            and gap is not None
            and gap > 0
            and self.prev_gap <= 0
        )
        self.prev_gap = gap
        return crossed

    def gap(self):
        if self.fast.value is None or self.slow.value is None:
            return None
        return self.fast.value - self.slow.value

    def trailing_return_bps(self, bars):
        """Trailing return over `bars` closes, in bps (None without enough history)."""
        n = len(self.closes)
        if n <= bars:
            return None
        then = self.closes[n - 1 - bars]
        now = self.closes[n - 1]
        if then == 0:
            return None
        return (now - then) * BPS / then


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {
            s["symbol"]: (s["price_scale"], s["qty_scale"]) for s in hello["symbols"]
        }
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> (qty, cost_quote_units)
        self.series = {s: Series() for s in self.symbols}
        self.trend = {}  # symbol -> entry tradeable-bar index
        self.dip = {}  # symbol -> entry tradeable-bar index
        self.cross_bar = {}  # symbol -> tradeable-bar index of the last cross-up
        self.bar = -1  # tradeable-bar index (warm-up batches do not count)
        self.next_id = 1

    def value(self, symbol, qty, price):
        price_scale, qty_scale = self.scales[symbol]
        return (
            qty * price * (10**self.quote_scale) // (10 ** (qty_scale + price_scale))
        )

    def close(self, symbol):
        closes = self.series[symbol].closes
        return closes[-1] if closes else None

    def client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def reconcile(self):
        """Drop engine tracking for positions the account no longer holds."""
        for sym in list(self.trend):
            if sym not in self.positions:
                del self.trend[sym]
        for sym in list(self.dip):
            if sym not in self.positions:
                del self.dip[sym]

    def on_batch(self, batch):
        # Fold the bars in first: every symbol's latest close is its bar's close.
        # Cross-ups are stamped with this batch's tradeable-bar index, so the
        # retry window below stays in bar units even if a symbol skips a bar.
        is_warmup = batch["seq"] < self.warmup_bars
        if not is_warmup:
            self.bar += 1
        for bar in batch["bars"]:
            if self.series[bar["symbol"]].push(int(bar["c"])):
                self.cross_bar[bar["symbol"]] = self.bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        self.reconcile()
        if is_warmup:
            return []
        return self.decide()

    def decide(self):
        orders = []
        cash_left = self.cash
        trend_open = len(self.trend)

        for symbol in self.symbols:
            if len(orders) >= self.max_orders:
                break
            close = self.close(symbol)
            if close is None:
                continue
            series = self.series[symbol]
            gap = series.gap()
            held = symbol in self.positions

            if held:
                qty, cost = self.positions[symbol]
                value_now = self.value(symbol, qty, close)
                if symbol in self.trend:
                    if gap is not None and gap < 0:
                        self._sell(orders, symbol, qty)
                        trend_open -= 1
                    elif cost > 0 and value_now * BPS >= cost * (BPS + TREND_TAKE_PROFIT_BPS):
                        self._sell(orders, symbol, qty)
                        trend_open -= 1
                elif symbol in self.dip:
                    held_bars = self.bar - self.dip[symbol]
                    if cost <= 0:
                        self._sell(orders, symbol, qty)
                    elif value_now * BPS >= cost * (BPS + DIP_TAKE_PROFIT_BPS):
                        self._sell(orders, symbol, qty)
                    elif value_now * BPS <= cost * (BPS - DIP_STOP_BPS):
                        self._sell(orders, symbol, qty)
                    elif held_bars >= DIP_MAX_HOLD_BARS:
                        self._sell(orders, symbol, qty)
                continue

            # Not held: trend entry, then dip entry.
            if (
                gap is not None
                and gap > 0
                and symbol in self.cross_bar
                and self.bar - self.cross_bar[symbol] <= 3
                and self.bar <= TREND_LAST_ENTRY_BAR
                and trend_open < TREND_MAX_POSITIONS
            ):
                ret = series.trailing_return_bps(TREND_CONFIRM_BARS)
                if ret is not None and ret >= 0:
                    room = (
                        self.max_weight_bps * self.equity // BPS
                    )
                    size = min(self.equity * TREND_SIZE_BPS // BPS, cash_left, room)
                    if size >= self.min_notional:
                        orders.append(
                            {
                                "side": "buy",
                                "client_id": self.client_id(),
                                "symbol": symbol,
                                "notional_quote_units": str(size),
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        )
                        cash_left -= size
                        trend_open += 1
                        self.trend[symbol] = self.bar
                        continue

            if self.bar <= DIP_LAST_ENTRY_BAR:
                ret = series.trailing_return_bps(DIP_LOOKBACK_BARS)
                if ret is not None and ret <= -DIP_ENTRY_BPS:
                    size = min(self.equity * DIP_SIZE_BPS // BPS, cash_left)
                    if size >= self.min_notional:
                        orders.append(
                            {
                                "side": "buy",
                                "client_id": self.client_id(),
                                "symbol": symbol,
                                "notional_quote_units": str(size),
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        )
                        cash_left -= size
                        self.dip[symbol] = self.bar
        return orders

    def _sell(self, orders, symbol, qty):
        orders.append(
            {
                "side": "sell",
                "client_id": self.client_id(),
                "symbol": symbol,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            )
            sys.stdout.write(reply + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
