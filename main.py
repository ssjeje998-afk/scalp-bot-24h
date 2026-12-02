"""DriftAnchor-24h: a cbBTC 24-hour scalp-race bot (bars-replay/v1).

Aggressive, causal, written from scratch for the 24h race. A $990 core
buys on the first bar and holds the 24-hour drift, with only a very wide
safety stop (300 bps below entry). A recycling filler optionally sells
~$101 of the core and buys $100 back on the next bar to add trades; it
is a cost center (a round trip costs ~26 bps), so for the 24h race --
whose guardrail needs only 1 trade -- it is kept minimal or off. The
dev window (Dec 1-Dec 2) trends up +286 bps, so the core harvests the
drift on nearly all the capital.

All decisions are deterministic: integer prices, no clock, no network,
no randomness, no environment. Every order is decided from bars seen
so far only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000

CORE_NOTIONAL = 990_000_000       # $990 core, in quote units
FILLER_SELL_NOTIONAL = 101_000_000   # filler sells ~$101 of the core
FILLER_BUY_NOTIONAL = 100_000_000    # filler buys $100 back
FILLER_ENABLED = True            # minimal filler (v2): a few trades to
                                 # differentiate the action log; the filler
                                 # is a cost center so it stays minimal
FILLER_IDLE = 120                # filler after this many bars with no fill
FILLER_FORCE_IDLE = 180          # force the filler sell after this many
CORE_STOP_BPS = 300              # core safety stop: 300 bps below entry
COUNT_WINDOW = 1440              # trade-count window, bars (full 24h)
COUNT_FLOOR = 6                  # guardrail: keep >=6 fills per window
MAX_SLIP = 200                   # max slippage, bps from latest close


class Position:
    """One open position: the qty filled, its fill price, the bar it
    filled on."""

    __slots__ = ("cid", "qty", "entry", "bar")

    def __init__(self, cid, qty, entry, bar):
        self.cid = cid
        self.qty = qty
        self.entry = entry
        self.bar = bar


class DriftAnchor24h:
    def __init__(self):
        self.closes = []              # closes seen, raw price units (ints)
        self.core = None              # the open core Position, or None
        self.core_done = False        # True once the core has been bought
        self.pending_buy = {}         # client_id -> kind ('core'/'filler_buy')
        self.pending_sell = set()     # position cids with a sell awaiting fill
        self.sell_for = {}            # sell-order client_id -> position cid or 'filler'
        self.fill_seqs = []           # seqs where any order filled
        self.n_orders = 0             # counter for unique client ids
        self.filler_state = "idle"    # 'idle' | 'sell_out' | 'await_buy' | 'buy_out'

    # -- fills -----------------------------------------------------------
    def _apply_fills(self, state, batch):
        for f in batch.get("fills", []):
            if f.get("symbol") != SYMBOL:
                continue
            cid = f.get("client_id") or ""
            status = f.get("status")
            if status != "filled":
                # A rejected order clears its pending slot. A filler sell
                # rejection returns the filler to idle so it can retry; a
                # filler buy rejection does the same (the core stays smaller
                # by the sold $101, which is acceptable).
                kind = self.pending_buy.pop(cid, None)
                if kind == "filler_buy":
                    self.filler_state = "idle"
                leg_cid = self.sell_for.pop(cid, None)
                if leg_cid == "filler":
                    self.filler_state = "idle"
                elif leg_cid is not None:
                    self.pending_sell.discard(leg_cid)
                continue
            self.fill_seqs.append(state.seq)
            if f.get("side") == "buy":
                kind = self.pending_buy.pop(cid, None)
                if kind is None:
                    continue
                if kind == "filler_buy":
                    # Buy-back restores the core: merge its qty into it.
                    # If the core is gone (safety stop fired), restart it
                    # from this fill so the position stays tracked.
                    if self.core is not None:
                        self.core.qty += int(f["qty"])
                    else:
                        self.core = Position(cid, int(f["qty"]),
                                             int(f["price"]), state.seq)
                        self.core_done = True
                    self.filler_state = "idle"
                elif kind == "core":
                    self.core = Position(cid, int(f["qty"]),
                                         int(f["price"]), state.seq)
                    self.core_done = True
            else:
                # A sell fill carries the sell order's own client_id, not
                # the position's, so look up which position it closes.
                leg_cid = self.sell_for.pop(cid, None)
                if leg_cid is None:
                    continue
                if leg_cid == "filler":
                    # Partial sell of the core: shrink its qty, then the
                    # buy-back is due on the next bar.
                    if self.core is not None:
                        self.core.qty -= int(f["qty"])
                        if self.core.qty <= 0:
                            self.core = None
                    self.filler_state = "await_buy"
                else:
                    self.pending_sell.discard(leg_cid)
                    if self.core is not None and self.core.cid == leg_cid:
                        self.core = None

    # -- indicators ------------------------------------------------------
    def _push_bar(self, bar):
        close = int(bar["c"])
        self.closes.append(close)

    def _fills_in_window(self, seq):
        lo = seq - COUNT_WINDOW
        return sum(1 for s in self.fill_seqs if s > lo)

    def _down_bar(self):
        if len(self.closes) < 2:
            return False
        return self.closes[-1] < self.closes[-2]

    # -- decisions -------------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(state, batch)
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                self._push_bar(bar)
        if state.warming_up:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        seq = state.seq
        orders = []

        # -- core safety stop: only a very wide one, never a trend exit --
        # (skipped while a filler cycle is in flight, to avoid double-selling)
        if self.core is not None and self.filler_state == "idle" \
                and self.core.cid not in self.pending_sell:
            stop = self.core.entry * (BPS - CORE_STOP_BPS) // BPS
            if close <= stop:
                sell_cid = self._cid("s")
                self.sell_for[sell_cid] = self.core.cid
                orders.append({"side": "sell", "symbol": SYMBOL,
                               "qty": self.core.qty,
                               "max_slippage_bps": MAX_SLIP,
                               "client_id": sell_cid})
                self.pending_sell.add(self.core.cid)
                return self._cap(orders, state)

        # -- filler buy-back: a filler sell filled, buy $100 back now ---
        if self.filler_state == "await_buy":
            if self.core is None:
                # Defensive: core gone while a buy-back was due; reset.
                self.filler_state = "idle"
            else:
                cid = self._cid("b")
                self.pending_buy[cid] = "filler_buy"
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": FILLER_BUY_NOTIONAL,
                               "max_slippage_bps": MAX_SLIP,
                               "client_id": cid})
                # State stays 'buy_out' until the buy fills (its fill
                # merges into the core); this also blocks the safety
                # stop meanwhile.
                self.filler_state = "buy_out"
                return self._cap(orders, state)

        # -- core entry: buy on the first live bar and hold ---------------
        if not self.core_done and self.core is None \
                and "core" not in self.pending_buy.values() \
                and state.cash >= CORE_NOTIONAL:
            cid = self._cid("b")
            self.pending_buy[cid] = "core"
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": CORE_NOTIONAL,
                           "max_slippage_bps": MAX_SLIP, "client_id": cid})
            return self._cap(orders, state)

        # -- filler sell: recycle ~$101 of the core to add trades --------
        if FILLER_ENABLED and self.core is not None \
                and self.filler_state == "idle" \
                and self._fills_in_window(seq) < COUNT_FLOOR:
            last_fill = self.fill_seqs[-1] if self.fill_seqs else -10 ** 9
            idle = seq - last_fill
            if idle >= FILLER_IDLE and (self._down_bar()
                                        or idle >= FILLER_FORCE_IDLE):
                core_value = state.value(SYMBOL, self.core.qty, close)
                if core_value > FILLER_SELL_NOTIONAL:
                    qty = self.core.qty * FILLER_SELL_NOTIONAL // core_value
                    if 0 < qty < self.core.qty:
                        sell_cid = self._cid("f")
                        self.sell_for[sell_cid] = "filler"
                        orders.append({"side": "sell", "symbol": SYMBOL,
                                       "qty": qty,
                                       "max_slippage_bps": MAX_SLIP,
                                       "client_id": sell_cid})
                        self.filler_state = "sell_out"
        return self._cap(orders, state)

    def _cid(self, tag):
        self.n_orders += 1
        return "%s%d" % (tag, self.n_orders)

    def _cap(self, orders, state):
        cap = state.hello["caps"]["max_orders_per_bar"]
        return orders[:cap]


def main():
    bot = DriftAnchor24h()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
