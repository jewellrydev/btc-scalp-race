# BTC scalp race bot (make.fun, slug btc-race-4h-20261129-1500).
#
# Strategy, from the dev-window evidence (1,440 one-minute CBBTC bars):
# the series is close to a random walk at 1-60 minute horizons and a full-size
# round trip costs ~26 bps, so every active signal tested (EMA cross, momentum,
# RSI/Bollinger, dip-buying, spike fading) loses money after costs. The only
# reliable profit on the dev window is the drift itself (+$6.39 for
# buy-and-hold). This bot therefore:
#   * scales into a $900 long core in nine $100 tranches, one per bar from the
#     first bar, and holds it (a $100 tranche is the minimum notional, so
#     splitting the entry is cost-neutral: the engine prices the orders of one
#     reply together, and each tranche is a real filled order);
#   * keeps a $100 cash reserve for two small mean-reversion lots that are
#     nearly break-even after costs (deep-dip buys and a pace filler), plus a
#     spike fade that sells one core tranche into a +30 bps 15-minute spike
#     and buys it back 8 bars later (the measured 15-minute reversion after a
#     +50 bps spike is about -19 bps, and the fade is near break-even at
#     +30 bps while firing often enough to add real trades);
#   * protects the core with a -250 bps trailing stop on the close price
#     (the dev window's worst peak-to-trough fall is about -227 bps, so the
#     stop never fires on dev) and re-enters 60 bars later if the 60-minute
#     return is back above +20 bps.
# Deterministic: no clock, no environment, no unseeded randomness. The bot
# only reads the bars the harness sends it.

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MICRO = 100_000_000          # one $100 tranche, in micro USDC (the minimum notional)
CORE_TRANCHES = 9            # $900 core, $100 cash left for the micro lots
CORE_TRAIL_BPS = 250         # catastrophic trailing stop on the close price
FADE_THR_BPS = 30            # sell a core tranche when the 15-minute return tops this
FADE_HOLD_BARS = 8           # buy the tranche back after this many bars ...
FADE_REBUY_BPS = -5          # ... or sooner on a 15-minute pullback past this
DIP_THR_BPS = -25            # buy a dip lot when the 15-minute return drops below this
DIP_TP_BPS = 30
DIP_SL_BPS = -25
DIP_MAX_BARS = 90
FILL_THR_BPS = -15           # pace-filler buy, only when behind the trade pace
FILL_TP_BPS = 12
FILL_SL_BPS = -15
FILL_MAX_BARS = 20
FILL_GAP = 4                 # filler fires only when this many trades behind pace
PACE_BARS = 12               # one trade per this many bars is the pace target
HISTORY_BARS = 61            # closes needed before any signal trade
SLIP_BPS = 100               # max slippage the harness allows us to state


class Bot:
    def __init__(self):
        self.closes = []              # CBBTC closes, ints, one per bar seen
        self.lots = []                # [qty, fill_price, kind, fill_bar]
        self.pending = {}             # client_id -> ("buy", kind) | ("sell", kind, qty)
        self.next_id = 1
        self.first_seq = None
        self.trades = 0
        self.fade = None              # (price, seq) of an open fade sale
        self.core_peak = 0            # highest close seen while the core is held
        self.last_core_exit = None    # seq of the last trailing-stop exit
        self.qty_scale = 8
        self.price_scale = 5
        self.quote_scale = 6
        self.min_notional = MICRO

    # -- bookkeeping -----------------------------------------------------
    def _new_id(self, prefix):
        cid = "%s%d" % (prefix, self.next_id)
        self.next_id += 1
        return cid

    def _sync_fills(self, batch):
        for f in batch.get("fills", []):
            if f.get("symbol") != SYMBOL:
                continue
            cid = f.get("client_id")
            info = self.pending.pop(cid, None)
            if info is None or f.get("status") != "filled":
                continue
            self.trades += 1
            qty = int(f["qty"])
            price = int(f["price"])
            bar = int(f["fill_bar"])
            if info[0] == "buy":
                self.lots.append([qty, price, info[1], bar])
            else:
                kind = info[1]
                dq = qty
                for lot in list(self.lots):
                    if dq <= 0:
                        break
                    if lot[2] == kind:
                        take = min(dq, lot[0])
                        lot[0] -= take
                        dq -= take
                        if lot[0] == 0:
                            self.lots.remove(lot)
                while dq > 0 and self.lots:
                    take = min(dq, self.lots[0][0])
                    self.lots[0][0] -= take
                    dq -= take
                    if self.lots[0][0] == 0:
                        self.lots.pop(0)

    def _qty_of(self, kind):
        return sum(lot[0] for lot in self.lots if lot[2] == kind)

    def _total_qty(self):
        return sum(lot[0] for lot in self.lots)

    def _value(self, qty, price):
        return qty * price * 10 ** self.quote_scale // 10 ** (self.qty_scale + self.price_scale)

    def _buy(self, kind):
        cid = self._new_id("b")
        self.pending[cid] = ("buy", kind)
        return {"side": "buy", "symbol": SYMBOL, "client_id": cid,
                "notional_quote_units": MICRO, "max_slippage_bps": SLIP_BPS}

    def _sell(self, state, kind):
        """Sell one lot of this kind. A partial sell must be worth at least
        the minimum notional at the latest close, unless it empties the whole
        position, so top the quantity up from other lots when needed."""
        for lot in self.lots:
            if lot[2] == kind:
                qty = lot[0]
                price = state.close(SYMBOL)
                total = self._total_qty()
                if price is not None and self._value(qty, price) < self.min_notional and qty < total:
                    need = self.min_notional * 10 ** (self.qty_scale + self.price_scale) // (price * 10 ** self.quote_scale) + 1
                    qty = min(total, max(qty, need))
                cid = self._new_id("s")
                self.pending[cid] = ("sell", kind, qty)
                return {"side": "sell", "symbol": SYMBOL, "client_id": cid,
                        "qty": qty, "max_slippage_bps": SLIP_BPS}
        return None

    # -- decision --------------------------------------------------------
    def on_batch(self, state, batch):
        if self.first_seq is None:
            self.first_seq = batch["seq"]
            sym = state.hello["symbols"][0]
            self.qty_scale = int(sym["qty_scale"])
            self.price_scale = int(sym["price_scale"])
            self.quote_scale = int(state.hello["capital"]["quote_scale"])
            self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if state.warming_up:
            return []
        self._sync_fills(batch)
        close = state.close(SYMBOL)
        if close is None:
            return []  # no bar for CBBTC this minute: nothing to decide on
        self.closes.append(close)
        seq = batch["seq"]
        cash = state.cash
        core_n = len([lot for lot in self.lots if lot[2] == "core"])
        # Core scale-in: needs no history, starts on the first bar.
        if core_n < CORE_TRANCHES and self.last_core_exit is None and cash >= MICRO:
            return [self._buy("core")]
        if len(self.closes) < HISTORY_BARS:
            return []
        c = close

        def ret(n):
            return (c * 10000 // self.closes[-1 - n]) - 10000

        r60 = ret(60)
        r15 = ret(15)
        # Core re-entry, 60+ bars after a trailing-stop exit, trend back up.
        if (core_n < CORE_TRANCHES and self.last_core_exit is not None
                and seq - self.last_core_exit >= 60 and r60 > 20 and cash >= MICRO):
            return [self._buy("core")]
        core_qty = self._qty_of("core")
        # Catastrophic trailing stop, on price (not on position value: a fade
        # sale shrinks the position without moving its price).
        if core_qty > 0:
            self.core_peak = max(self.core_peak, c)
        else:
            self.core_peak = 0
        if core_qty > 0 and c * 10000 <= self.core_peak * (10000 - CORE_TRAIL_BPS):
            order = self._sell(state, "core")
            if order is not None:
                if core_qty - int(order["qty"]) <= 0:
                    self.last_core_exit = seq
                return [order]
        # Fade: sell one core tranche into a big 15-minute spike.
        if r15 > FADE_THR_BPS and core_qty > 0 and self.fade is None:
            order = self._sell(state, "core")
            if order is not None:
                self.fade = (c, seq)
                return [order]
        # Fade rebuy: after the hold, or on a pullback.
        if self.fade is not None:
            _, fade_seq = self.fade
            if seq - fade_seq >= FADE_HOLD_BARS or r15 < FADE_REBUY_BPS:
                self.fade = None
                if cash >= MICRO:
                    return [self._buy("core")]
        # Exits for the micro lots (all due lots in one reply).
        orders = []
        for lot in list(self.lots):
            held = seq - lot[3]
            if lot[2] == "dip":
                if (c * 10000 >= lot[1] * (10000 + DIP_TP_BPS)
                        or c * 10000 <= lot[1] * (10000 + DIP_SL_BPS)
                        or held >= DIP_MAX_BARS):
                    order = self._sell(state, "dip")
                    if order is not None:
                        orders.append(order)
            elif lot[2] == "fill":
                if (c * 10000 >= lot[1] * (10000 + FILL_TP_BPS)
                        or c * 10000 <= lot[1] * (10000 + FILL_SL_BPS)
                        or held >= FILL_MAX_BARS):
                    order = self._sell(state, "fill")
                    if order is not None:
                        orders.append(order)
        if orders:
            return orders
        # Micro buys.
        target = max(0, (seq - self.first_seq) // PACE_BARS)
        behind_by = target - self.trades
        if cash >= MICRO and r60 > -40:
            if self._qty_of("dip") < 2 and r15 < DIP_THR_BPS:
                return [self._buy("dip")]
            if behind_by >= FILL_GAP and self._qty_of("fill") < 1 and r15 < FILL_THR_BPS:
                return [self._buy("fill")]
        return []


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)
