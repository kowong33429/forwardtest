"""Real-money order flow of the v15 family against a fake Binance (no network, no keys): lost connections, limit fills between
ticks, partial fills, restarts, funding and position checks. The fake sits under binance_futures._request, so the real client,
lot book and strategy execution code all run."""
import itertools

import pandas as pd
import pytest

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
SYM = "NEWUSDT"
T0 = pd.Timestamp("2026-12-01 00:00")


class FakeBinance:
    def __init__(self, bf):
        self.bf, self.n = bf, itertools.count(1)
        self.px = {SYM: 10.0, "BNBUSDT": 600.0, "BTCUSDT": 90000.0}
        self.orders, self.algos, self.pos, self.income = {}, {}, {}, []
        self.lose = None       # fn(method, path, params) -> None | "before" (never arrived) | "after" (executed, answer lost)
        self.refuse = None     # fn(method, path, params) -> None | error code
        self.margin_balance = 0

    def fill(self, o, qty=None):
        qty = o["qty"] - o["executedQty"] if qty is None else qty
        o["avgPrice"] = o["price"] or self.px[o["symbol"]]
        o["executedQty"] += qty
        o["status"] = "FILLED" if o["executedQty"] >= o["qty"] - 1e-9 else "PARTIALLY_FILLED"
        k = (o["symbol"], o["positionSide"])
        opening = (o["side"] == "SELL") == (o["positionSide"] == "SHORT")
        self.pos[k] = self.pos.get(k, 0.0) + (qty if opening else -qty)

    def request(self, method, path, params=None, signed=True):
        p = {k: v for k, v in (params or {}).items() if v is not None}
        lost = self.lose(method, path, p) if self.lose else None
        if lost == "before":
            raise self.bf.BinanceUnknown(-9002, "lost")
        code = self.refuse(method, path, p) if self.refuse else None
        if code:
            raise self.bf.BinanceError(code, "refused")
        r = self.handle(method, path, p)
        if lost == "after":
            raise self.bf.BinanceUnknown(-9002, "lost")
        return r

    def find(self, book, p, ours, theirs):
        for o in book.values():
            if str(o.get("id")) == str(p.get(theirs)) or (p.get(ours) and o["cid"] == p[ours]):
                return o
        raise self.bf.BinanceError(-2013, "Order does not exist.")

    def handle(self, method, path, p):
        if path.endswith("/positionSide/dual"):
            return {"dualSidePosition": True}
        if path.endswith("/marginType") or path.endswith("/leverage"):
            return {}
        if path.endswith("/account"):
            return {"totalMarginBalance": self.margin_balance, "positions": [
                {"symbol": s, "positionSide": d, "positionAmt": str(-q if d == "SHORT" else q)} for (s, d), q in self.pos.items()] + [
                {"symbol": "XRPUSDT", "positionSide": "LONG", "positionAmt": "0"}]}
        if path.endswith("/income"):
            return [r for r in self.income if r["time"] >= p["startTime"]]
        if path.endswith("/algoOrder"):
            if method == "POST":
                i = str(next(self.n))
                self.algos[i] = dict(id=i, cid=p.get("clientAlgoId"), symbol=p["symbol"], type=p["type"], qty=float(p["quantity"]),
                                     trigger=float(p["triggerPrice"]), status="NEW", actual="")
                return {"algoId": i}
            a = self.find(self.algos, p, "clientAlgoId", "algoId")
            if method == "DELETE":
                a["status"] = "CANCELED"
            return {"algoId": a["id"], "symbol": a["symbol"], "algoStatus": a["status"], "actualOrderId": a["actual"]}
        if path.endswith("/order"):
            if method == "POST":
                assert p.get("newClientOrderId"), "every order must carry our own id"
                i = str(next(self.n))
                o = self.orders[i] = dict(id=i, cid=p["newClientOrderId"], symbol=p["symbol"], side=p["side"], positionSide=p["positionSide"],
                                          type=p["type"], qty=float(p["quantity"]), price=float(p.get("price", 0)), status="NEW", executedQty=0.0, avgPrice=0)
                if o["type"] == "MARKET":
                    self.fill(o)
            else:
                o = self.find(self.orders, p, "origClientOrderId", "orderId")
                if method == "DELETE" and o["status"] in ("NEW", "PARTIALLY_FILLED"):
                    o["status"] = "CANCELED"
            return dict(o, orderId=o["id"])
        raise AssertionError(f"unexpected call {method} {path}")

    # ---- views ----
    def short(self):
        return round(self.pos.get((SYM, "SHORT"), 0.0), 6)

    def stops(self, typ="STOP_MARKET"):
        return [a for a in self.algos.values() if a["status"] == "NEW" and a["type"] == typ and a["symbol"] == SYM]

    def limit(self):
        return next(o for o in self.orders.values() if o["type"] == "LIMIT")


@pytest.fixture
def bot(backend_modules, monkeypatch):
    D = backend_modules["database"]
    from algorithms import v15_core as V
    from trading import binance_futures as bf, lots, market, state
    fx = FakeBinance(bf)
    clock = {"t": 1_000_000.0, "now": T0}
    monkeypatch.setattr(market, "now", lambda: clock["now"])
    monkeypatch.setattr(bf, "_request", fx.request)
    monkeypatch.setattr(bf, "configured", lambda: True)
    for mod in (bf, lots, V):
        monkeypatch.setattr(mod.time, "time", lambda: clock["t"])
        monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    filt = {"LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001", "maxQty": "1000000"}, "PRICE_FILTER": {"tickSize": "0.0001"}, "MIN_NOTIONAL": {"notional": "5"}}
    monkeypatch.setattr(bf, "_filters", lambda sym: filt)
    monkeypatch.setattr(V, "spot_group_same", lambda *a: False)
    monkeypatch.setattr(market, "premium_close", lambda *a: float("nan"))
    db = D.SessionLocal()
    for p in db.query(D.Portfolio).filter(D.Portfolio.file_name.in_(V.ORDER_FILES)).all():
        p.is_deleted = 1
    port = D.Portfolio(algorithm_name="QA-AUTO-real-v10", file_name="small_v10.py", algo_type="crypto", trading_type="future",
                       execution_type="real", balance_usd=300.0, initial_balance=300.0, is_paused=0)
    db.add(port)
    db.commit()

    class Bot:
        pid, logs, cfg = port.id, [], None      # cfg None = SMALL V10

        def snap(self, bar, news=False, e3=False, W=None, n2=()):
            t = T0 + bar * market.BAR
            b = pd.DataFrame([dict(open=fx.px[SYM], high=fx.px[SYM], low=fx.px[SYM], close=fx.px[SYM])], index=[t])
            return dict(bar=t, ok=True, close=dict(fx.px), W=W or {}, F={}, news=[dict(source="upbit", base="NEW", sym=SYM, t=t)] if news else [],
                        sig=dict(e3=[SYM] if e3 else [], e6=[], flow=[], reshort=[], pyramid=[]), adv={s: 1e9 for s in fx.px},
                        lvol={s: 0 for s in fx.px}, onb={s: pd.Timestamp("2026-01-01") for s in fx.px}, bars={SYM: b}, n2=[dict(e, bar=t + e.get("late", 0) * market.BAR, t=t) for e in n2], base={s: s[:-4] for s in fx.px})

        def tick(self, bar, **kw):
            """A fresh DB session per tick, like the real engine; an exception is swallowed like engine.run_orders_portfolio does."""
            clock["t"] += 100
            clock["now"] = T0 + (bar + 1) * market.BAR + pd.Timedelta(seconds=20)
            s = self.snap(bar, **kw)
            monkeypatch.setattr(V, "snapshot", lambda *a, **k: s)
            d = D.SessionLocal()
            try:
                V.run_portfolio(d, d.get(D.Portfolio, self.pid), self.cfg or V.SMALL_V10, self.logs.append)
            except (RuntimeError, KeyError) as e:
                d.rollback()
                self.logs.append(f"ERROR {e}")
            finally:
                d.close()

        def guard(self, minutes=0):
            clock["t"] += 20 + 60 * minutes
            clock["now"] += pd.Timedelta(seconds=20 + 60 * minutes)
            d = D.SessionLocal()
            V.guard(d, self.logs.append)
            d.close()

        def rows(self, kind=None):
            d = D.SessionLocal()
            q = d.query(D.FuturesPosition).filter(D.FuturesPosition.portfolio_id == self.pid).all()
            d.close()
            return [l for l in q if l.symbol == (kind or SYM)]

        def qty(self):
            return round(sum(l.amount for l in self.rows()), 6)

        def balance(self):
            d = D.SessionLocal()
            b = d.get(D.Portfolio, self.pid).balance_usd
            d.close()
            return b

        def state(self, key):
            d = D.SessionLocal()
            v = state.get(d, key, self.pid)
            d.close()
            return v

        def ok(self):
            """Book = exchange, and exactly one stop + one take-profit per lot, for the full size."""
            assert self.qty() == fx.short()
            assert sorted(round(a["qty"], 6) for a in fx.stops()) == sorted(round(l.amount, 6) for l in self.rows())
            assert len(fx.stops("TAKE_PROFIT_MARKET")) == len(self.rows())
            assert not self.state("intents")

    b = Bot()
    b.fx, b.V, b.bf = fx, V, bf
    yield b
    port = db.get(D.Portfolio, b.pid)
    port.is_deleted = 1
    db.commit()
    db.close()


def test_normal_limit_missed_then_market(bot):
    bot.tick(0, news=True)
    assert bot.fx.short() == 0 and bot.fx.limit()["status"] == "NEW"
    bot.tick(1)
    assert len(bot.rows()) == 1 and bot.fx.limit()["status"] == "CANCELED"
    bot.ok()
    bot.tick(2)
    assert len(bot.rows()) == 1
    bot.ok()


def test_limit_fill_is_protected_by_guard_before_next_tick(bot):
    bot.tick(0, news=True)
    bot.fx.fill(bot.fx.limit())
    bot.guard()
    assert len(bot.rows()) == 1
    bot.ok()
    assert bot.fx.stops()[0]["trigger"] == pytest.approx(10.5 * 1.3)
    bot.guard(); bot.tick(1)
    assert len(bot.rows()) == 1, "the same fill was booked twice"
    bot.ok()


def test_partial_limit_fills(bot):
    bot.tick(0, news=True)
    o = bot.fx.limit()
    bot.fx.fill(o, 3); bot.guard(); bot.ok()
    bot.fx.fill(o, 2); bot.guard(); bot.ok()
    assert bot.qty() == 5
    bot.tick(1)
    assert bot.qty() == pytest.approx(o["qty"]) and len(bot.rows()) == 1
    bot.ok()


def test_error_later_in_tick_never_repeats_the_entry(bot):
    bot.tick(0, news=True)
    real = bot.V.HEDGE_SYM

    def boom(*a, **k):
        raise RuntimeError("database or network down")
    orig, bot.V.Book.set_target = bot.V.Book.set_target, boom
    try:
        for i in (1, 2, 3):
            bot.tick(i)
    finally:
        bot.V.Book.set_target = orig
    assert any("ERROR" in str(x) for x in bot.logs) and real
    assert len(bot.rows()) == 1 and bot.fx.short() == pytest.approx(bot.fx.limit()["qty"], rel=.06)
    bot.ok()


@pytest.mark.parametrize("how", ["before", "after"])
def test_answer_of_limit_order_lost(bot, how):
    down = {"on": True}
    bot.fx.lose = lambda m, path, p: (how if m == "POST" else "before") if down["on"] and path.endswith("/order") else None
    bot.tick(0, news=True)
    assert len(bot.state("v15")["pending"]) == 1, "the limit order was forgotten"
    down["on"] = False
    if how == "after":
        bot.fx.fill(bot.fx.limit())
    bot.guard()
    bot.tick(1)
    assert len(bot.rows()) == 1 and not bot.state("v15")["pending"]
    bot.ok()


@pytest.mark.parametrize("how", ["before", "after"])
def test_answer_of_market_entry_lost(bot, how):
    bot.tick(0, news=True)
    down = {"on": True}

    def lose(m, path, p):
        if not down["on"] or not path.endswith("/order"):
            return None
        if m == "POST" and p["type"] == "MARKET" and p["symbol"] == SYM:
            down["hit"] = True
            return how
        return "before" if down.get("hit") else None
    bot.fx.lose = lose
    bot.tick(1)
    assert bot.rows() == []
    down["on"] = False
    bot.guard(); bot.guard()
    sent = [o for o in bot.fx.orders.values() if o["type"] == "MARKET" and o["symbol"] == SYM]
    assert len(sent) == (1 if how == "after" else 0), "the order was sent again"
    assert len(bot.rows()) == len(sent)
    bot.ok()


def test_answer_lost_but_lookup_works_books_at_once(bot):
    bot.tick(0, news=True)
    bot.fx.lose = lambda m, path, p: "after" if m == "POST" and path.endswith("/order") else None
    bot.tick(1)
    assert len(bot.rows()) == 1
    bot.ok()


def test_close_answer_lost_is_booked_once(bot):
    bot.tick(0, news=True); bot.tick(1)
    d = {"on": True}
    bot.fx.lose = lambda m, path, p: ("after" if m == "POST" else "before") if d["on"] and path.endswith("/order") and p.get("symbol") == SYM else None
    bot.V.SMALL_V10 = dict(bot.V.SMALL_V10, max_hold=1)
    try:
        bot.tick(2)
        assert bot.fx.short() == 0 and len(bot.rows()) == 1
        d["on"] = False
        bot.guard()
    finally:
        bot.V.SMALL_V10 = dict(bot.V.SMALL_V10, max_hold=168)
    assert bot.rows() == [] and bot.fx.short() == 0
    bot.guard()
    assert bot.fx.stops() == [] and bot.fx.stops("TAKE_PROFIT_MARKET") == [], "a stop order was left behind"


def test_stop_refused_closes_the_lot(bot):
    bot.tick(0, news=True)
    bot.fx.refuse = lambda m, path, p: -2021 if m == "POST" and path.endswith("/algoOrder") else None
    bot.tick(1)
    assert bot.rows() == [] and bot.fx.short() == 0


def test_stop_answer_lost_is_healed(bot):
    bot.tick(0, news=True)
    d = {"on": True}
    bot.fx.lose = lambda m, path, p: ("after" if m == "POST" else "before") if d["on"] and path.endswith("/algoOrder") else None
    bot.tick(1)
    assert len(bot.rows()) == 1
    d["on"] = False
    bot.guard(); bot.guard()
    bot.ok()


def test_trailing_stop_moves_and_old_one_goes(bot):
    bot.tick(0, news=True); bot.tick(1)
    bot.fx.px[SYM] = 8.0
    bot.tick(2)
    bot.ok()
    assert bot.fx.stops()[0]["trigger"] == pytest.approx(8 * 1.4)


def test_exchange_stop_is_booked_once(bot):
    bot.tick(0, news=True); bot.tick(1)
    a = bot.fx.stops()[0]
    r = bot.fx.handle("POST", "/fapi/v1/order", dict(newClientOrderId="x", symbol=SYM, side="BUY", positionSide="SHORT", type="MARKET", quantity=a["qty"]))
    a.update(status="FINISHED", actual=r["orderId"])
    bot.tick(2); bot.tick(3)
    assert bot.rows() == [] and bot.fx.stops("TAKE_PROFIT_MARKET") == []


def test_failed_cancel_is_finished_by_guard(bot):
    bot.tick(0, news=True)
    bot.fx.lose = lambda m, path, p: "before" if m == "DELETE" and path.endswith("/order") else None
    bot.tick(1)
    assert bot.rows() == [] and bot.fx.limit()["status"] == "NEW"
    bot.fx.lose = None
    bot.guard()
    assert bot.rows() == []
    bot.guard(minutes=10)
    assert len(bot.rows()) == 1 and bot.fx.limit()["status"] == "CANCELED"
    bot.ok()


def test_old_entry_is_cancelled_not_entered(bot):
    """Server was down for a day: the resting order goes, no market entry on a stale signal."""
    bot.tick(0, news=True)
    bot.guard(minutes=24 * 60)
    assert bot.rows() == [] and bot.fx.limit()["status"] == "CANCELED" and bot.fx.short() == 0
    assert not bot.state("v15")["pending"]


def test_pause_cancels_the_resting_entry(bot, backend_modules):
    bot.tick(0, news=True)
    bot.fx.fill(bot.fx.limit(), 3)
    D = backend_modules["database"]
    d = D.SessionLocal(); d.get(D.Portfolio, bot.pid).is_paused = 1; d.commit(); d.close()
    bot.guard()
    assert bot.fx.limit()["status"] == "CANCELED" and bot.qty() == 3
    bot.ok()


def test_manual_tick_inside_the_bar_changes_nothing(bot):
    bot.tick(0, news=True)
    n = len(bot.fx.orders)
    bot.tick(0, news=True)
    assert len(bot.fx.orders) == n and bot.fx.limit()["status"] == "NEW"


def test_funding_booked_once(bot):
    bot.tick(0, news=True); bot.tick(1)
    b0 = bot.balance()
    ms = int(pd.Timestamp.utcnow().timestamp() * 1000)
    bot.fx.income = [dict(symbol=SYM, income="-1.5", time=ms, tranId=1), dict(symbol="XRPUSDT", income="-9", time=ms, tranId=2)]
    bot.tick(2); bot.tick(3)
    assert bot.balance() == pytest.approx(b0 - 1.5, abs=0.02)


def test_position_closed_by_hand_and_unknown_position(bot):
    bot.tick(0, news=True); bot.tick(1)
    bot.fx.pos[(SYM, "SHORT")] = 0.0
    bot.fx.pos[("XRPUSDT", "LONG")] = 50.0
    n = len(bot.fx.orders)
    bot.tick(2)
    assert bot.rows() == [] and bot.fx.stops() == []
    assert bot.fx.pos[("XRPUSDT", "LONG")] == 50.0 and not [o for o in list(bot.fx.orders.values())[n:] if o["symbol"] == "XRPUSDT"], "touched a position that is not ours"
    assert any("[ALERT]" in str(x) and "XRPUSDT" in str(x) for x in bot.logs)


def test_error_text_never_contains_the_signed_url(backend_modules, monkeypatch):
    from trading import binance_futures as bf
    import requests
    monkeypatch.setenv("BINANCE_API_KEY", "k"); monkeypatch.setenv("BINANCE_API_SECRET", "s")

    def boom(method, url, **k):
        raise requests.ConnectionError(url)
    monkeypatch.setattr(bf.requests, "request", boom)
    with pytest.raises(bf.BinanceUnknown) as e:
        bf.account()
    assert "signature" not in str(e.value)


def test_paper_limit_missed_fills_at_the_close(bot, backend_modules):
    """Used to crash every tick: dict() got multiple values for keyword argument 'fresh'."""
    D = backend_modules["database"]
    d = D.SessionLocal()
    d.get(D.Portfolio, bot.pid).execution_type = "paper"
    d.commit(); d.close()
    bot.tick(0, news=True); bot.tick(1); bot.tick(2)
    assert len(bot.rows()) == 1 and not bot.state("v15")["pending"]
    assert not bot.fx.orders, "paper sent a real order"
