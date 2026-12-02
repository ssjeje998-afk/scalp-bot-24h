"""DriftAnchor-24h: a long-only BTC 24-hour scalp-race bot (bars-replay/v1).

Strategy
--------
* Symbol CBBTC, starting capital 1,000 USDC. Long only, no shorts, no leverage.
* Core: buy $990 on the first live bar and hold to the end of the 24-hour
  window (1,440 one-minute bars). The only exit is a safety stop: sell the
  whole core if the latest close falls 300 bps below the core's entry price.
  There is never a trend exit.
* Filler (minimal, because the 24h race guardrail needs only 1 trade and a
  round trip costs ~26 bps): when fewer than 6 fills have landed in the last
  1,440 bars AND no fill has landed in the last 120 bars, sell ~$101 of the
  core and buy $100 back on the next bar (2 fills per cycle). The sell waits
  for a down bar (latest close below the previous close) and is forced after
  180 idle bars. The buy-back merges into the core. The filler never runs
  while a filler cycle is in flight or while the safety stop is pending.

Determinism: integer prices only, no clock, no network, no randomness, no
environment. Every decision follows from the bars seen so far.
"""

import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Parameters (quote units: 1 USDC = 1,000,000 quote units).
CORE_NOTIONAL = 990_000_000          # $990 core buy on the first live bar
FILLER_SELL_NOTIONAL = 101_000_000   # ~$101 filler sell
FILLER_BUY_NOTIONAL = 100_000_000    # $100 filler buy-back
FILLER_ENABLED = True
FILLER_IDLE = 120                    # filler arms after this many bars without a fill
FILLER_FORCE_IDLE = 180              # filler sell forced after this many idle bars
CORE_STOP_BPS = 300                  # safety stop: 300 bps below the core entry
COUNT_WINDOW = 1440                  # rolling window for the fill count (bars)
COUNT_FLOOR = 6                      # filler arms while fills in the window < this
MAX_SLIP = 200                       # max_slippage_bps on every order

BPS = 10_000


class DriftAnchor24h:
    """Stateful bot: one core position plus a minimal filler cycle."""

    def __init__(self):
        # Volume-weighted entry price of the core (int), None until the first
        # core buy fill lands. A filler buy-back merges into it.
        self.entry = None
        # True once the initial core buy fill has landed (never re-bought
        # after a safety stop).
        self.core_bought = False
        # client_id -> role ("core_buy", "filler_sell", "filler_buy",
        # "stop_sell") for orders sent and not yet filled/rejected.
        self.pending = {}
        # Seqs (state.seq) at which a fill landed, in order.
        self.fill_seqs = []
        # Filler cycle: "idle" | "armed" | "sell_sent" | "buy_due" | "buy_sent".
        self.filler = "idle"
        # True while a safety-stop sell is sent and not yet filled/rejected.
        self.stop_pending = False
        # Previous batch's close, for the filler down-bar check.
        self.prev_close = None

    # -- helpers ---------------------------------------------------------

    def _held_qty(self, state):
        holding = state.positions.get(SYMBOL)
        return holding.qty if holding is not None else 0

    def _last_fill_seq(self):
        return self.fill_seqs[-1] if self.fill_seqs else -1

    def _idle_bars(self, state):
        """Bars since the last fill landed (bars since the start if none)."""
        return state.seq - self._last_fill_seq()

    def _fills_in_window(self, state):
        """Fills landed in the last COUNT_WINDOW bars (this bar included)."""
        floor = state.seq - COUNT_WINDOW
        return sum(1 for s in self.fill_seqs if s > floor)

    def _qty_for_notional(self, state, notional, price):
        """Position qty worth ``notional`` quote units at ``price`` (int)."""
        sym = state.symbols.get(SYMBOL)
        if sym is None or price is None or price <= 0:
            return 0
        quote_scale = int(state.hello["capital"]["quote_scale"])
        return (
            notional * 10 ** (int(sym["qty_scale"]) + int(sym["price_scale"]))
            // (price * 10 ** quote_scale)
        )

    def _send(self, state, order):
        """Record a pending order and return it as a one-order reply."""
        self.pending[order["client_id"]] = order["_role"]
        del order["_role"]
        return [order]

    def _buy(self, state, notional, role):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIP,
            "client_id": state.client_id(),
            "_role": role,
        }

    def _sell(self, state, qty, role):
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIP,
            "client_id": state.client_id(),
            "_role": role,
        }

    # -- fill handling ---------------------------------------------------

    def _apply_fills(self, state, batch):
        """Fold this batch's fills into the bot's books.

        A buy fill creates/merges the core position (updating the weighted
        entry price); a sell fill shrinks or closes it. A rejected order
        clears its pending slot. Every landed fill records its seq.
        """
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            cid = fill.get("client_id")
            role = self.pending.pop(cid, None)
            status = fill.get("status")
            if status == "filled":
                self.fill_seqs.append(state.seq)
                side = fill.get("side")
                qty = int(fill.get("qty", 0))
                price = int(fill.get("price", 0))
                if side == "buy":
                    self._merge_buy(state, qty, price)
                    if role == "core_buy":
                        self.core_bought = True
                    elif role == "filler_buy":
                        self.filler = "idle"
                elif side == "sell":
                    if role == "filler_sell":
                        self.filler = "buy_due"
                    elif role == "stop_sell":
                        self.stop_pending = False
                    if self._held_qty(state) <= 0:
                        self.entry = None
            else:
                # Rejected: clear the pending slot; the filler returns to
                # idle, the stop clears so it can be re-sent, and the core
                # buy will be retried on the next bar.
                if role == "filler_sell" or role == "filler_buy":
                    self.filler = "idle"
                elif role == "stop_sell":
                    self.stop_pending = False

    def _merge_buy(self, state, qty, price):
        """Merge a buy fill into the core's weighted entry price."""
        if qty <= 0 or price <= 0:
            return
        if self.entry is None:
            self.entry = price
            return
        held = self._held_qty(state)  # post-fill quantity (account is current)
        old_qty = held - qty
        if old_qty > 0:
            self.entry = (old_qty * self.entry + qty * price) // held
        else:
            self.entry = price

    # -- main decision ---------------------------------------------------

    def on_batch(self, state, batch):
        self._apply_fills(state, batch)
        close = state.close(SYMBOL)
        orders = self._decide(state, close)
        self.prev_close = close
        return orders

    def _decide(self, state, close):
        # Warm-up or no close yet: no orders.
        if state.warming_up or close is None:
            return []
        cap = int(state.hello["caps"]["max_orders_per_bar"])
        if cap < 1:
            return []
        held_qty = self._held_qty(state)

        # Safety stop: sell the whole core if the latest close is 300 bps
        # below the core's entry price. It outranks everything and cancels
        # any armed filler.
        if (
            self.core_bought
            and self.entry is not None
            and held_qty > 0
            and not self.stop_pending
            and close * BPS <= self.entry * (BPS - CORE_STOP_BPS)
        ):
            self.stop_pending = True
            self.filler = "idle"
            return self._send(state, self._sell(state, held_qty, "stop_sell"))
        if self.stop_pending:
            return []

        # Core buy: $990 on the first live bar; retried if rejected, never
        # re-bought after a stop-out.
        if not self.core_bought and self.entry is None and held_qty == 0:
            if "core_buy" not in self.pending.values():
                return self._send(state, self._buy(state, CORE_NOTIONAL, "core_buy"))
            return []

        # Filler: arm when the rolling fill count is below the floor and no
        # fill has landed for FILLER_IDLE bars. Only while holding the core
        # and no cycle is in flight.
        if FILLER_ENABLED and held_qty > 0 and self.filler == "idle":
            if (
                self._fills_in_window(state) < COUNT_FLOOR
                and self._idle_bars(state) >= FILLER_IDLE
            ):
                self.filler = "armed"

        # Filler sell: wait for a down bar, forced after FILLER_FORCE_IDLE
        # idle bars. Sells ~$101 of the core.
        if self.filler == "armed":
            down_bar = self.prev_close is not None and close < self.prev_close
            if down_bar or self._idle_bars(state) >= FILLER_FORCE_IDLE:
                qty = self._qty_for_notional(state, FILLER_SELL_NOTIONAL, close)
                if 0 < qty < held_qty:
                    self.filler = "sell_sent"
                    return self._send(state, self._sell(state, qty, "filler_sell"))
                # Cannot size a valid sell; stay armed and try again.
                return []
            return []

        # Filler buy-back: $100 on the bar after the filler sell filled;
        # merges into the core.
        if self.filler == "buy_due":
            self.filler = "buy_sent"
            return self._send(state, self._buy(state, FILLER_BUY_NOTIONAL, "filler_buy"))

        # A filler order is in flight; wait for its fill.
        return []


def main():
    bot = DriftAnchor24h()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
