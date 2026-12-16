"""Lot executor for orders-mode algorithms: the algorithm decides, this module fills (paper or real) and books it.

A lot = one independent position (FuturesPosition row with lot_kind set). One coin can carry several lots at once
(listing short in book 1, another in book 2, an overlay long, the BNB hedge), exactly like the research engine (tools/tbt.py).

Paper mode: fills at the given price, cost 0.15% per side (research default incl. slippage); stops fill with 0.2% slip.
Real mode:  Binance market / limit orders (trading.binance_futures); short lots get exchange-side STOP_MARKET and
            TAKE_PROFIT_MARKET orders right after the fill - if those cannot be placed the lot is closed again at once,
            so no real position is ever left without protection. Fees are estimated at 0.05% (taker)."""
import json
import logging
import pandas as pd
from database import FuturesPosition, FuturesTrade, get_bkk_time
from trading import binance_futures as bf
from trading import state

logger = logging.getLogger("Lots")
PAPER_COST = 0.0015
REAL_FEE = 0.0005
STOP_SLIP = 0.002


def meta(lot):
    return json.loads(lot.meta_json) if lot.meta_json else {}


def set_meta(lot, m):
    lot.meta_json = json.dumps(m, default=str)


def side_sign(direction):
    return 1.0 if direction == "LONG" else -1.0


class Book:
    def __init__(self, db, portfolio, real, log):
        self.db, self.p, self.real, self.log = db, portfolio, real, log
        self.fee_rate = REAL_FEE if real else PAPER_COST

    # ---------- queries ----------
    def lots(self, kind=None):
        q = self.db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == self.p.id, FuturesPosition.lot_kind.isnot(None))
        rows = q.all()
        return [r for r in rows if kind is None or r.lot_kind in (kind if isinstance(kind, (list, tuple, set)) else [kind])]

    def unrealized(self, prices):
        u = 0.0
        for l in self.lots():
            px = prices.get(l.symbol)
            if px is not None and px == px:
                u += side_sign(l.direction) * l.amount * (px - l.avg_entry_price)
        return u

    def equity(self, prices):
        return self.p.balance_usd + self.unrealized(prices)

    # ---------- booking ----------
    def _book_trade(self, lot, action, qty, price, fee, pnl=None, reason=None, ticket=None, m=None):
        pct = None
        if pnl is not None and lot.avg_entry_price:
            pct = side_sign(lot.direction) * (price / lot.avg_entry_price - 1) * 100
        self.db.add(FuturesTrade(portfolio_id=self.p.id, symbol=lot.symbol, direction=lot.direction, action=action, amount=qty,
                                 price=price, profit_pct=pct, profit_usd=pnl, commission=fee,
                                 net_profit_usd=(pnl - fee) if pnl is not None else None,
                                 reason=self._details(lot, action, qty, price, fee, reason, ticket, m), ticket_id=ticket,
                                 asset_class="crypto", margin_type="cross"))

    def _details(self, lot, action, qty, price, fee, reason, ticket, m=None):
        """Trade details shown on the history page (JSON in the reason column)."""
        m = m if m is not None else meta(lot)
        d = {"reason": reason, "mode": "REAL (Binance)" if self.real else "PAPER", "type": lot.lot_kind, "book": lot.book or None}
        if action == "OPEN" and lot.sl:
            d["stop_loss_price"] = float(lot.sl)
            d["est_loss_usd"] = abs(float(lot.sl) - price) * qty
        if action == "OPEN" and lot.tp:
            d["take_profit_price"] = float(lot.tp)
        d["fee_usd"] = round(fee, 4)
        if ticket:
            d["binance_order_id"] = ticket
        if self.real and action == "OPEN":
            d["sl_order_id"] = m.get("sl_algo")
            d["tp_order_id"] = m.get("tp_algo")
        if action == "CLOSE":
            d["entry_price"] = lot.avg_entry_price
            d["days_held"] = round(int(m.get("held", 0)) / 6, 1)
        tidy = lambda v: float(f"{v:.6g}") if isinstance(v, float) else v      # 0.5993999999 -> 0.5994
        return json.dumps({k: tidy(v) for k, v in d.items() if v is not None}, default=str)

    # ---------- real-mode helpers ----------
    def _ps(self, direction):
        return direction  # hedge mode: positionSide LONG / SHORT

    def _open_side(self, direction):
        return "BUY" if direction == "LONG" else "SELL"

    def _close_side(self, direction):
        return "SELL" if direction == "LONG" else "BUY"

    def _protect(self, lot, m):
        """Place exchange SL / TP for a real short (or long) lot. Returns True if protection is in place."""
        if not self.real or (lot.sl is None and lot.tp is None):
            return True
        side = self._close_side(lot.direction)
        try:
            if lot.sl is not None:
                m["sl_algo"] = bf.conditional_order(lot.symbol, side, lot.direction, lot.amount, lot.sl, "STOP_MARKET")
            if lot.tp is not None:
                m["tp_algo"] = bf.conditional_order(lot.symbol, side, lot.direction, lot.amount, lot.tp, "TAKE_PROFIT_MARKET")
            return True
        except bf.BinanceError as e:
            self.log(f"[REAL] could not place stop/take-profit for {lot.symbol}: {e}")
            return False

    def _unprotect(self, m):
        for k in ("sl_algo", "tp_algo"):
            if m.get(k):
                try:
                    bf.cancel_conditional(m[k])
                except bf.BinanceError as e:
                    self.log(f"[REAL] cancel {k} {m[k]} failed: {e}")
                m[k] = None

    def _ensure_symbol(self, sym):
        done = state.get(self.db, "binance_symbol_setup", default={}) or {}
        if sym not in done:
            done[sym] = bf.ensure_symbol(sym, 10)
            state.put(self.db, "binance_symbol_setup", done)

    # ---------- actions ----------
    def open(self, sym, direction, notional, price, kind, book, sl_pct=None, tp_pct=None, extra=None, reason=None):
        """Open a new lot at market. notional in USDT (> 0). Returns the lot or None."""
        if not notional or notional <= 0 or not price or price != price:
            return None
        qty = notional / price
        ticket = None
        if self.real:
            try:
                self._ensure_symbol(sym)
                q = bf.round_qty(sym, qty, price)
                f = bf.market_order(sym, self._open_side(direction), self._ps(direction), q)
            except bf.TooSmall as e:
                self.log(f"skip {kind} {sym}: {e}")
                return None
            except bf.BinanceError as e:
                self.log(f"[REAL] open {direction} {sym} rejected: {e}")
                return None
            qty, price, ticket = f["qty"], f["price"] or price, f["order_id"]
        return self._new_lot(sym, direction, qty, price, kind, book, sl_pct, tp_pct, extra, reason, ticket)

    def _new_lot(self, sym, direction, qty, price, kind, book, sl_pct, tp_pct, extra, reason, ticket):
        s = side_sign(direction)
        lot = FuturesPosition(portfolio_id=self.p.id, symbol=sym, direction=direction, amount=qty, avg_entry_price=price,
                              sl=price * (1 - s * sl_pct) if sl_pct else None, tp=price * (1 + s * tp_pct) if tp_pct else None,
                              leverage=1.0, ticket_id=ticket, lot_kind=kind, book=book, entry_time=get_bkk_time(),
                              asset_class="crypto", margin_type="cross")
        m = dict(best=price, held=0, added=0, fresh=False, **(extra or {}))
        fee = qty * price * self.fee_rate
        self.p.balance_usd -= fee
        self.db.add(lot)
        self.db.flush()
        if not self._protect(lot, m):
            set_meta(lot, m)
            self._book_trade(lot, "OPEN", qty, price, fee, reason=reason, ticket=ticket)
            self.close(lot, price, "no exchange stop -> closed")
            return None
        set_meta(lot, m)
        self._book_trade(lot, "OPEN", qty, price, fee, reason=reason, ticket=ticket, m=m)
        self.db.commit()
        self.log(f"OPEN {kind} b{book} {direction} {sym} {qty:.6g} @ {price:.6g} (${qty * price:,.2f})")
        return lot

    def close(self, lot, price, reason, qty=None, filled=False):
        """Close a lot (or part of it with qty). filled=True: the exchange already closed it (SL/TP) at `price`."""
        qty = lot.amount if qty is None else min(qty, lot.amount)
        m = meta(lot)
        close_ticket = None
        if self.real and not filled:
            if qty >= lot.amount - 1e-12:
                self._unprotect(m)
            try:
                f = bf.market_order(lot.symbol, self._close_side(lot.direction), self._ps(lot.direction), bf.round_qty(lot.symbol, qty, price) if qty < lot.amount else qty)
                qty, price, close_ticket = f["qty"], f["price"] or price, f["order_id"]
            except bf.TooSmall as e:
                self.log(f"skip partial close {lot.symbol}: {e}")
                return 0.0
            except bf.BinanceError as e:
                self.log(f"[REAL] close {lot.symbol} failed: {e}")
                if qty >= lot.amount - 1e-12 and not (m.get("sl_algo") or m.get("tp_algo")):
                    self._protect(lot, m)          # keep the protection if the close did not go through
                set_meta(lot, m)
                self.db.commit()
                return 0.0
        pnl = side_sign(lot.direction) * qty * (price - lot.avg_entry_price)
        fee = qty * price * self.fee_rate
        self.p.balance_usd += pnl - fee
        self._book_trade(lot, "CLOSE", qty, price, fee, pnl=pnl, reason=reason, ticket=close_ticket)
        if qty >= lot.amount - 1e-12:
            self.log(f"CLOSE {lot.lot_kind} b{lot.book} {lot.direction} {lot.symbol} @ {price:.6g} pnl ${pnl - fee:,.2f} ({reason})")
            self.db.delete(lot)
        else:
            lot.amount -= qty
            set_meta(lot, m)
        self.db.commit()
        return pnl - fee

    def add(self, lot, notional, price, reason):
        """Pyramid: add to an open lot at market; exit levels stay those of the first entry (research e219)."""
        qty = notional / price
        m = meta(lot)
        if self.real:
            try:
                q = bf.round_qty(lot.symbol, qty, price)
                f = bf.market_order(lot.symbol, self._open_side(lot.direction), self._ps(lot.direction), q)
            except (bf.TooSmall, bf.BinanceError) as e:
                self.log(f"add to {lot.symbol} skipped: {e}")
                return False
            qty, price = f["qty"], f["price"] or price
            self._unprotect(m)
        new_amt = lot.amount + qty
        lot.avg_entry_price = (lot.amount * lot.avg_entry_price + qty * price) / new_amt
        lot.amount = new_amt
        fee = qty * price * self.fee_rate
        self.p.balance_usd -= fee
        m["added"] = 1
        if self.real and not self._protect(lot, m):
            set_meta(lot, m)
            self.close(lot, price, "no exchange stop after add -> closed")
            return False
        set_meta(lot, m)
        self.db.add(FuturesTrade(portfolio_id=self.p.id, symbol=lot.symbol, direction=lot.direction, action="OPEN", amount=qty,
                                 price=price, commission=fee, reason=self._details(lot, "OPEN", qty, price, fee, reason, None, m),
                                 asset_class="crypto", margin_type="cross"))
        self.db.commit()
        self.log(f"ADD {lot.symbol} {qty:.6g} @ {price:.6g}")
        return True

    def set_target(self, sym, kind, target_qty, price, band_usd, reason):
        """Overlay / hedge: one signed lot per (kind, symbol). Trade only if |target - current| * price > band_usd
        (or target is 0 while holding). Mirrors the research engine's rebalance band."""
        cur = [l for l in self.lots(kind) if l.symbol == sym]
        lot = cur[0] if cur else None
        held = side_sign(lot.direction) * lot.amount if lot else 0.0
        diff = target_qty - held
        if not (abs(diff) * price > band_usd or (target_qty == 0 and held != 0)):
            return
        if lot is not None and (target_qty == 0 or (held > 0) != (target_qty > 0)):
            self.close(lot, price, reason)
            lot, held = None, 0.0
            if target_qty == 0:
                return
        if lot is None:
            self.open(sym, "LONG" if target_qty > 0 else "SHORT", abs(target_qty) * price, price, kind, 0, extra=None, reason=reason)
        elif abs(target_qty) > abs(held):
            self.add(lot, (abs(target_qty) - abs(held)) * price, price, reason)
        else:
            self.close(lot, price, reason, qty=abs(held) - abs(target_qty))

    def move_stop(self, lot, new_sl):
        m = meta(lot)
        lot.sl = new_sl
        if self.real and m.get("sl_algo"):
            try:
                bf.cancel_conditional(m["sl_algo"])
                m["sl_algo"] = bf.conditional_order(lot.symbol, self._close_side(lot.direction), lot.direction, lot.amount, new_sl, "STOP_MARKET")
            except bf.BinanceError as e:
                self.log(f"[REAL] trailing stop update {lot.symbol} failed: {e}; trying to restore")
                try:
                    m["sl_algo"] = bf.conditional_order(lot.symbol, self._close_side(lot.direction), lot.direction, lot.amount, new_sl, "STOP_MARKET")
                except bf.BinanceError as e2:
                    self.log(f"[REAL] {lot.symbol} has NO exchange stop: {e2} -> closing")
                    set_meta(lot, m)
                    self.close(lot, lot.avg_entry_price, "stop could not be restored")
                    return
        set_meta(lot, m)

    def reconcile_real(self, prices):
        """Book lots that Binance closed on its own (stop-loss / take-profit triggered). Real mode only."""
        if not self.real:
            return
        for lot in self.lots():
            m = meta(lot)
            for k, why in (("sl_algo", "STOP LOSS (exchange)"), ("tp_algo", "TAKE PROFIT (exchange)")):
                if not m.get(k):
                    continue
                try:
                    fill = bf.conditional_fill(m[k])
                except bf.BinanceError as e:
                    self.log(f"[REAL] cannot check {k} of {lot.symbol}: {e}")
                    continue
                if fill is None:
                    continue
                if fill.get("dead"):
                    self.log(f"[REAL] {k} of {lot.symbol} ended without a fill -> placing it again")
                    m[k] = None
                    set_meta(lot, m)
                    if not self._protect(lot, m):
                        self.close(lot, prices.get(lot.symbol, lot.avg_entry_price), "protection lost")
                        break
                    set_meta(lot, m)
                    self.db.commit()
                    continue
                other = "tp_algo" if k == "sl_algo" else "sl_algo"
                if m.get(other):
                    try:
                        bf.cancel_conditional(m[other])
                    except bf.BinanceError:
                        pass
                set_meta(lot, m)
                self.close(lot, fill["price"], why, qty=min(fill["qty"], lot.amount), filled=True)
                break
