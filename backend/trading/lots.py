"""Lot executor for orders-mode algorithms: the algorithm decides, this module fills (paper or real) and books it.

A lot = one independent position (FuturesPosition row with lot_kind set). One coin can carry several lots at once
(listing short in book 1, another in book 2, an overlay long, the BNB hedge), exactly like the research engine (tools/tbt.py).

Paper mode: fills at the given price, cost 0.15% per side (research default incl. slippage); stops fill with 0.2% slip.
Real mode:  Binance market / limit orders (trading.binance_futures); short lots get exchange-side STOP_MARKET and
            TAKE_PROFIT_MARKET orders right after the fill - if Binance refuses them the lot is closed again at once; if the
            connection is lost the guard job (v15_core.guard, every 20 s) finishes the work. Fees are estimated at 0.05% (taker)."""
import json
import logging
import time
import uuid
from database import FuturesPosition, FuturesTrade, get_bkk_time
from trading import binance_futures as bf
from trading import state

logger = logging.getLogger("Lots")
PAPER_COST = 0.0015
REAL_FEE = 0.0005
STOP_SLIP = 0.002
# Lower leverage locks more margin. Shorts after news / listings earn most per dollar locked (research e576), so the overlay and the
# legs may only lower a coin's leverage while this share of the wallet stays free: one V10 news short + one N2 short, both at 1x.
LOW_PRIORITY, RESERVE = ("overlay", "legs"), 0.5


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
        row = FuturesTrade(portfolio_id=self.p.id, symbol=lot.symbol, direction=lot.direction, action=action, amount=qty,
                                 price=price, profit_pct=pct, profit_usd=pnl, commission=fee,
                                 net_profit_usd=(pnl - fee) if pnl is not None else None,
                                 reason=self._details(lot, action, qty, price, fee, reason, ticket, m), ticket_id=ticket,
                                 asset_class="crypto", margin_type="cross")
        self.db.add(row)
        return row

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
    # Write-ahead journal ("intents"): every market order is written to the database BEFORE it is sent and removed in the same
    # commit that books its fill. If the connection or the server dies in between, resolve_intents() asks Binance what
    # happened to that exact order id and books it once. An order is never sent a second time on a guess.
    def _ps(self, direction):
        return direction  # hedge mode: positionSide LONG / SHORT

    def _open_side(self, direction):
        return "BUY" if direction == "LONG" else "SELL"

    def _close_side(self, direction):
        return "SELL" if direction == "LONG" else "BUY"

    def new_id(self):
        return f"fw{self.p.id}-{uuid.uuid4().hex[:20]}"

    def intents(self):
        return state.get(self.db, "intents", self.p.id, default={}) or {}

    def _drop_intent(self, cid):
        """No commit: goes together with the booking."""
        d = self.intents()
        if d.pop(cid, None) is not None:
            state.put(self.db, "intents", d, self.p.id, commit=False)

    def _busy(self, **match):
        """True while an earlier order with these fields has no known result yet."""
        return any(all(i.get(k) == v for k, v in match.items()) for i in self.intents().values())

    def _send(self, op, sym, side, direction, qty, data, with_state=None):
        """Journal, then send a market order. Returns (client id, fill). with_state(): extra state saved in the same commit as the journal."""
        cid = self.new_id()
        d = self.intents()
        d[cid] = dict(op=op, sym=sym, direction=direction, t=time.time(), kind=data.get("kind"), lot_id=data.get("lot_id"), data=data)
        state.put(self.db, "intents", d, self.p.id, commit=False)
        if with_state:
            with_state()
        self.db.commit()
        try:
            return cid, bf.market_order(sym, side, self._ps(direction), qty, client_id=cid)
        except bf.BinanceUnknown as e:
            self.log(f"[REAL] {op} {direction} {sym}: {e} -> will ask Binance for order {cid}, not sending it again")
            raise
        except bf.BinanceError:
            self._drop_intent(cid)
            self.db.commit()
            raise

    def resolve_intents(self, min_age=15):
        """Find out what happened to orders whose answer was lost. min_age > recvWindow (10 s): after that an unseen order cannot execute any more."""
        if not self.real:
            return
        for cid, i in self.intents().items():
            if time.time() - i["t"] < min_age:
                continue
            try:
                o = bf.find_order(i["sym"], cid)
            except bf.BinanceError as e:
                self.log(f"[REAL] order {cid} on {i['sym']} still unknown: {e}")
                continue
            filled = float(o.get("executedQty", 0) or 0) if o else 0.0
            if o and o.get("status") not in bf.FINAL:
                continue
            if filled <= 0:
                self.log(f"[REAL] order {cid} on {i['sym']} was never executed")
                self._drop_intent(cid)
                self.db.commit()
                continue
            price = float(o.get("avgPrice") or 0)
            self.log(f"[REAL] recovered {i['op']} {i['direction']} {i['sym']} {filled:.6g} @ {price:.6g}")
            dt, ticket = i["data"], str(o["orderId"])
            lot = self.db.get(FuturesPosition, i["lot_id"]) if i.get("lot_id") else None
            if i["op"] == "open" or (i["op"] == "add" and lot is None):
                self._new_lot(i["sym"], i["direction"], filled, price, dt["kind"], dt["book"], dt.get("sl_pct"), dt.get("tp_pct"),
                              dt.get("extra"), dt.get("reason"), ticket, cid=cid)
            elif i["op"] == "add":
                self._apply_add(lot, filled, price, dt.get("reason"), ticket, cid, dt.get("reset_exits"))
            elif lot is not None:
                self._apply_close(lot, price, dt.get("reason"), filled, ticket, cid)
            else:
                self.log(f"[ALERT] close of {i['sym']} filled but its lot is gone")
                self._drop_intent(cid)
                self.db.commit()

    def _protect(self, lot, m):
        """Place the MISSING exchange SL / TP orders of a lot. Returns False if Binance refuses one (the caller closes the lot).
        No clear answer -> the leg stays missing and the guard job tries again within seconds."""
        if not self.real or (lot.sl is None and lot.tp is None):
            return True
        side = self._close_side(lot.direction)
        for k, trig, typ in (("sl_algo", lot.sl, "STOP_MARKET"), ("tp_algo", lot.tp, "TAKE_PROFIT_MARKET")):
            if trig is None or m.get(k):
                continue
            cid = self.new_id()
            try:
                m[k] = bf.conditional_order(lot.symbol, side, lot.direction, lot.amount, trig, typ, client_id=cid)
            except bf.BinanceUnknown as e:
                self.log(f"[REAL] {typ} of {lot.symbol}: {e} -> will be placed again")
                self._stale(cid)               # if it did reach Binance it must not stay behind
            except bf.BinanceError as e:
                self.log(f"[REAL] could not place {typ} for {lot.symbol}: {e}")
                return False
        return True

    def _stale(self, algo_id):
        """Remember a conditional order that must be cancelled later."""
        d = state.get(self.db, "stale_algos", self.p.id, default=[]) or []
        state.put(self.db, "stale_algos", d + [[algo_id, time.time()]], self.p.id, commit=False)

    def cancel_stale(self):
        d = state.get(self.db, "stale_algos", self.p.id, default=[]) or []
        if not self.real or not d:
            return
        keep = []
        for a, t in d:
            try:
                bf.cancel_conditional(a)
                done = time.time() - t > 15    # younger: it may still arrive
            except bf.BinanceError as e:
                done = not isinstance(e, bf.BinanceUnknown) and time.time() - t > 3600
            if not done:
                keep.append([a, t])
        state.put(self.db, "stale_algos", keep, self.p.id)

    def _unprotect(self, m):
        for k in ("sl_algo", "tp_algo"):
            if m.get(k):
                try:
                    bf.cancel_conditional(m[k])
                except bf.BinanceError as e:
                    self.log(f"[REAL] cancel {k} {m[k]} failed: {e} -> will try again")
                    self._stale(m[k])
                m[k] = None

    def missing_protection(self, lot):
        m = meta(lot)
        return bool((lot.sl is not None and not m.get("sl_algo")) or (lot.tp is not None and not m.get("tp_algo")))

    def heal_protection(self, prices=None):
        """Every real lot with a stop / take-profit level must have it on the exchange."""
        if not self.real:
            return
        for lot in self.lots():
            if not self.missing_protection(lot) or self._busy(lot_id=lot.id):
                continue
            m = meta(lot)
            ok = self._protect(lot, m)
            set_meta(lot, m)
            self.db.commit()
            if not ok:
                self.close(lot, (prices or {}).get(lot.symbol, lot.avg_entry_price), "no exchange stop -> closed")

    def _ensure_symbol(self, sym):
        done = state.get(self.db, "binance_symbol_setup", default={}) or {}
        if sym not in done:
            done[sym] = bf.ensure_symbol(sym, 10)
            state.put(self.db, "binance_symbol_setup", done)

    def lower_leverage(self, sym, notional, kind):
        """After a -2027 refusal: lower the coin's leverage so that its open lots + this order fit. True = worth another try."""
        done = state.get(self.db, "binance_symbol_setup", default={}) or {}
        now = done.get(sym, 10)
        held = sum(l.amount * l.avg_entry_price for l in self.lots() if l.symbol == sym)
        need, floor = held + notional, 1
        if kind in LOW_PRIORITY:
            try:
                acc = bf.account()
            except bf.BinanceError as e:
                self.log(f"[REAL] {sym}: free margin not known ({e}) -> leverage stays {now}x")
                return False
            free, keep = float(acc.get("availableBalance") or 0), RESERVE * float(acc.get("totalMarginBalance") or 0)
            room = free + held / now - keep
            floor = need / room if room > 0 else float("inf")
            if floor >= now or floor > 9:
                self.log(f"[REAL] {sym}: lower leverage would lock margin kept for news shorts (free ${free:,.0f}, kept ${keep:,.0f}) -> leverage stays {now}x")
                return False
        lev = bf.lower_leverage(sym, now, need, floor)
        if lev is None:
            self.log(f"[REAL] {sym}: position limit at {now}x leverage, no lower leverage helps" + (f" (not under {floor:.1f}x: the rest is kept for news shorts)" if floor > 1 else ""))
            return False
        done[sym] = lev
        state.put(self.db, "binance_symbol_setup", done)
        self.log(f"[REAL] {sym}: position limit at {now}x leverage -> {lev}x, sending the same size again")
        return True

    def _send_entry(self, op, sym, direction, q, price, data, with_state=None):
        """_send for an order that opens or adds. Refused with -2027 = not executed: same size again at lower leverage,
        step by step until Binance takes it or 1x is refused too."""
        args = (op, sym, self._open_side(direction), direction, q, data)
        while True:
            try:
                return self._send(*args, with_state)
            except bf.BinanceError as e:
                if e.code != bf.OVER_LIMIT or isinstance(e, bf.BinanceUnknown) or not self.lower_leverage(sym, q * price, data["kind"]):
                    raise
            with_state = None             # saved with the first journal entry

    # ---------- actions ----------
    def open(self, sym, direction, notional, price, kind, book, sl_pct=None, tp_pct=None, extra=None, reason=None):
        """Open a new lot at market. notional in USDT (> 0). Returns the lot or None."""
        if not notional or notional <= 0 or not price or price != price:
            return None
        if not self.real:
            return self._new_lot(sym, direction, notional / price, price, kind, book, sl_pct, tp_pct, extra, reason, None)
        try:
            self._ensure_symbol(sym)
            q = bf.round_qty(sym, notional / price, price)
        except bf.TooSmall as e:
            self.log(f"NOT OPENED {kind} {direction} {sym} ${notional:,.2f}: {e}")
            return None
        except bf.BinanceError as e:
            self.log(f"[REAL] NOT OPENED {kind} {direction} {sym} ${notional:,.2f}: {bf.why(e)}")
            return None
        return self.open_qty(sym, direction, q, price, kind, book, sl_pct, tp_pct, extra, reason)

    def open_qty(self, sym, direction, q, price, kind, book, sl_pct=None, tp_pct=None, extra=None, reason=None, with_state=None):
        """Real mode: market order for an already rounded quantity, then book it."""
        if self._busy(op="open", sym=sym, direction=direction, kind=kind):
            self.log(f"NOT OPENED {kind} {direction} {sym}: an earlier order has no known result yet")
            return None
        data = dict(kind=kind, book=book, sl_pct=sl_pct, tp_pct=tp_pct, extra=extra, reason=reason)
        try:
            cid, f = self._send_entry("open", sym, direction, q, price, data, with_state)
        except bf.BinanceError as e:
            self.log(f"[REAL] NOT OPENED {kind} {direction} {sym} ${q * price:,.2f}: {bf.why(e)}")
            return None
        return self._new_lot(sym, direction, f["qty"], f["price"] or price, kind, book, sl_pct, tp_pct, extra, reason, f["order_id"], cid=cid)

    def _new_lot(self, sym, direction, qty, price, kind, book, sl_pct, tp_pct, extra, reason, ticket, cid=None, with_state=None):
        """Book a filled entry. The lot is committed first and protected right after, so it can never be forgotten."""
        s = side_sign(direction)
        lot = FuturesPosition(portfolio_id=self.p.id, symbol=sym, direction=direction, amount=qty, avg_entry_price=price,
                              sl=price * (1 - s * sl_pct) if sl_pct else None, tp=price * (1 + s * tp_pct) if tp_pct else None,
                              leverage=1.0, ticket_id=ticket, lot_kind=kind, book=book, entry_time=get_bkk_time(),
                              asset_class="crypto", margin_type="cross")
        m = {"best": price, "held": 0, "added": 0, "fresh": False, **(extra or {})}
        fee = qty * price * self.fee_rate
        self.p.balance_usd -= fee
        self.db.add(lot)
        self.db.flush()
        set_meta(lot, m)
        row = self._book_trade(lot, "OPEN", qty, price, fee, reason=reason, ticket=ticket, m=m)
        if cid:
            self._drop_intent(cid)
        if with_state:
            with_state(lot)
        self.db.commit()
        ok = self._protect(lot, m)
        set_meta(lot, m)
        row.reason = self._details(lot, "OPEN", qty, price, fee, reason, ticket, m)      # now with the SL / TP order ids
        self.db.commit()
        if not ok:
            self.close(lot, price, "no exchange stop -> closed")
            return None
        self.log(f"OPEN {kind} b{book} {direction} {sym} {qty:.6g} @ {price:.6g} (${qty * price:,.2f})")
        return lot

    def close(self, lot, price, reason, qty=None, filled=False):
        """Close a lot (or part of it with qty). filled=True: the exchange already closed it (SL/TP) at `price`.
        Returns the net P&L, or None if nothing was closed (the exchange stops then stay in place)."""
        qty = lot.amount if qty is None else min(qty, lot.amount)
        if not self.real or filled:
            return self._apply_close(lot, price, reason, qty)
        if self._busy(lot_id=lot.id):
            self.log(f"close {lot.symbol}: an earlier order has no known result yet")
            return None
        full = qty >= lot.amount - 1e-12
        data = dict(kind=lot.lot_kind, lot_id=lot.id, reason=reason)
        args = ("close", lot.symbol, self._close_side(lot.direction), lot.direction)
        try:
            q = qty if full else bf.round_qty(lot.symbol, qty, price)
            try:
                cid, f = self._send(*args, q, data)
            except bf.BinanceUnknown:
                return None
            except bf.BinanceError as e:
                m = meta(lot)
                if not full or not (m.get("sl_algo") or m.get("tp_algo")):
                    raise
                self.log(f"[REAL] close {lot.symbol} refused: {e} -> once more without its stop orders")
                self._unprotect(m)
                set_meta(lot, m)
                self.db.commit()
                cid, f = self._send(*args, q, data)
        except bf.TooSmall as e:
            self.log(f"skip partial close {lot.symbol}: {e}")
            return None
        except bf.BinanceError as e:
            self.log(f"[REAL] close {lot.symbol} failed: {e}")
            if not isinstance(e, bf.BinanceUnknown):
                m = meta(lot)
                self._protect(lot, m)          # keep the protection if the close did not go through
                set_meta(lot, m)
                self.db.commit()
            return None
        return self._apply_close(lot, f["price"] or price, reason, f["qty"], f["order_id"], cid)

    def _apply_close(self, lot, price, reason, qty, ticket=None, cid=None):
        qty = min(qty, lot.amount)
        m = meta(lot)
        full = qty >= lot.amount - 1e-12
        pnl = side_sign(lot.direction) * qty * (price - lot.avg_entry_price)
        fee = qty * price * self.fee_rate
        self.p.balance_usd += pnl - fee
        self._book_trade(lot, "CLOSE", qty, price, fee, pnl=pnl, reason=reason, ticket=ticket)
        if cid:
            self._drop_intent(cid)
        if full:
            for k in ("sl_algo", "tp_algo"):   # saved with the booking, cancelled right after: a crash here cannot leave them behind
                if m.get(k):
                    self._stale(m[k])
            self.log(f"CLOSE {lot.lot_kind} b{lot.book} {lot.direction} {lot.symbol} @ {price:.6g} pnl ${pnl - fee:,.2f} ({reason})")
            self.db.delete(lot)
            self.db.commit()
            self.cancel_stale()
        else:
            lot.amount -= qty
            self.db.commit()
            if self.real and (lot.sl is not None or lot.tp is not None):      # the stops must match the smaller lot
                self._unprotect(m)
                self._protect(lot, m)
            set_meta(lot, m)
            self.db.commit()
        return pnl - fee

    def add(self, lot, notional, price, reason):
        """Pyramid: add to an open lot at market; exit levels stay those of the first entry (research e219)."""
        if not self.real:
            return self._apply_add(lot, notional / price, price, reason)
        try:
            q = bf.round_qty(lot.symbol, notional / price, price)
        except (bf.TooSmall, bf.BinanceError) as e:
            self.log(f"NOT ADDED {lot.lot_kind} {lot.symbol}: {bf.why(e) if isinstance(e, bf.BinanceError) else e}")
            return False
        return self.add_qty(lot, q, price, reason)

    def add_qty(self, lot, q, price, reason, reset_exits=None, with_state=None):
        if self._busy(lot_id=lot.id):
            self.log(f"add to {lot.symbol}: an earlier order has no known result yet")
            return False
        data = dict(kind=lot.lot_kind, book=lot.book, lot_id=lot.id, reason=reason, reset_exits=reset_exits,
                    sl_pct=(reset_exits or [None, None])[0], tp_pct=(reset_exits or [None, None])[1])
        try:
            cid, f = self._send_entry("add", lot.symbol, lot.direction, q, price, data, with_state)
        except bf.BinanceError as e:
            self.log(f"NOT ADDED {lot.lot_kind} {lot.symbol}: {bf.why(e) if isinstance(e, bf.BinanceError) else e}")
            return False
        return self._apply_add(lot, f["qty"], f["price"] or price, reason, f["order_id"], cid, reset_exits)

    def _apply_add(self, lot, qty, price, reason, ticket=None, cid=None, reset_exits=None, with_state=None):
        """reset_exits = [sl_pct, tp_pct]: still the same entry (rest of a limit order), so the exits follow the average price."""
        m = meta(lot)
        new_amt = lot.amount + qty
        lot.avg_entry_price = (lot.amount * lot.avg_entry_price + qty * price) / new_amt
        lot.amount = new_amt
        if reset_exits:
            s = side_sign(lot.direction)
            lot.sl, lot.tp = lot.avg_entry_price * (1 - s * reset_exits[0]), lot.avg_entry_price * (1 + s * reset_exits[1])
        else:
            m["added"] = 1
        fee = qty * price * self.fee_rate
        self.p.balance_usd -= fee
        set_meta(lot, m)
        self._book_trade(lot, "OPEN", qty, price, fee, reason=reason, ticket=ticket, m=m)
        if cid:
            self._drop_intent(cid)
        if with_state:
            with_state(lot)
        self.db.commit()
        if self.real:
            self._unprotect(m)
            ok = self._protect(lot, m)
            set_meta(lot, m)
            self.db.commit()
            if not ok:
                self.close(lot, price, "no exchange stop after add -> closed")
                return False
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
            if self.close(lot, price, reason) is None:
                return                         # not closed: do not open the other side on top of it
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
        """Trailing stop: the new order is placed first, then the old one is cancelled, so the lot is never without a stop."""
        m = meta(lot)
        old_sl, old_id = lot.sl, m.get("sl_algo")
        lot.sl = new_sl
        if self.real:
            m["sl_algo"] = None
            if not self._protect(lot, m):
                lot.sl = old_sl
                m["sl_algo"] = old_id
                set_meta(lot, m)
                self.db.commit()
                if old_id is None:
                    self.close(lot, lot.avg_entry_price, "stop could not be placed")
                return                         # the old stop is still on the exchange; next bar tries again
            if m.get("sl_algo") is None:       # no clear answer: keep the old one
                lot.sl, m["sl_algo"] = old_sl, old_id
            elif old_id:
                self._stale(old_id)
        set_meta(lot, m)
        self.db.commit()
        if self.real:
            self.cancel_stale()

    def reconcile_real(self, prices):
        """Book lots that Binance closed on its own (stop-loss / take-profit triggered). Real mode only."""
        if not self.real:
            return
        for lot in self.lots():
            if self._busy(lot_id=lot.id):
                continue
            for k, why in (("sl_algo", "STOP LOSS (exchange)"), ("tp_algo", "TAKE PROFIT (exchange)")):
                m = meta(lot)
                if not m.get(k):
                    continue
                try:
                    fill = bf.conditional_fill(m[k])
                except bf.BinanceError as e:
                    self.log(f"[REAL] cannot check {k} of {lot.symbol}: {e}")
                    continue
                if fill is None:
                    continue
                m[k] = None                    # this order is finished; heal_protection() places a new one if a lot remains
                set_meta(lot, m)
                if fill.get("dead"):
                    self.log(f"[REAL] {k} of {lot.symbol} ended without a fill -> placing it again")
                    self.db.commit()
                    continue
                self.close(lot, fill["price"], why, qty=min(fill["qty"], lot.amount), filled=True)
                break
        self.heal_protection(prices)

    def check_positions(self, prices, others=()):
        """Compare the book with Binance. `others` = lots of other real portfolios on the same account.
        A coin that is completely gone on Binance (closed by hand / liquidated) is booked as closed; any other difference is only reported."""
        if not self.real:
            return
        try:
            acc = bf.account()
            if not acc.get("positions"):
                return
            ex = bf.position_qty(acc)
        except bf.BinanceError as e:
            self.log(f"[REAL] cannot compare positions with Binance: {e}")
            return
        mine, total = {}, {}
        for l in self.lots():
            mine.setdefault((l.symbol, l.direction), []).append(l)
        for l in list(others) + self.lots():
            total[(l.symbol, l.direction)] = total.get((l.symbol, l.direction), 0.0) + l.amount
        pend = {(i["sym"], i["direction"]) for i in self.intents().values()}
        for key in sorted(set(total) | set(ex)):
            a, b = total.get(key, 0.0), ex.get(key, 0.0)
            if key in pend or abs(a - b) <= 1e-6 * max(a, b):
                continue
            if b == 0 and key in mine:
                time.sleep(1)
                try:
                    again = bf.account()
                except bf.BinanceError:
                    continue
                if not again.get("positions") or bf.position_qty(again).get(key):
                    continue
                self.log(f"[ALERT] {key[1]} {key[0]} is gone on Binance (closed by hand or liquidated) -> booked as closed at the last price")
                for l in mine[key]:
                    self.close(l, prices.get(l.symbol, l.avg_entry_price), "position gone on Binance", filled=True)
            else:
                self.log(f"[ALERT] {key[1]} {key[0]}: Binance has {b:.6g}, the bot knows {a:.6g} -> please check by hand")
        eq, w = self.equity(prices), float(acc.get("totalMarginBalance") or 0)
        if w > 0:
            d = eq / w - 1
            self.log(f"[ACCOUNT] Binance ${w:,.2f} | bot ${eq:,.2f} ({d:+.1%})" + ("  [ALERT] more than 5% apart" if abs(d) > 0.05 else ""))
