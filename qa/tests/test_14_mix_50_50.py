"""50 + 50 = SMALL V10 at half size + N2 at half size on one wallet, against the fake Binance. Real-money mode unless said otherwise."""
import json

import pandas as pd
import pytest
from test_08_real_order_safety import SYM, bot  # noqa: F401

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
COIN, LONG = "KUCUSDT", "OTHUSDT"
EV = dict(source="kucoin", base="KUC", sym=COIN, age=100)


@pytest.fixture
def b(bot, monkeypatch):
    from algorithms import n2_core
    from trading import n2_sources
    bot.fx.margin_balance = 300.0
    bot.fx.px.update({COIN: 2.0, LONG: 10.0, "BTCUSDT": 50000.0})
    monkeypatch.setattr(n2_core, "daily_volume", lambda s: 1e9)
    monkeypatch.setattr(n2_core.market, "last_price", lambda s: bot.fx.px[s])
    bot.same = {}
    monkeypatch.setattr(n2_sources, "same_coin", lambda src, base, sym, p: bot.same.get(sym, True))
    bot.core, bot.cfg = n2_core, bot.V.MIX_50_50
    return bot


def lots(b, kind):
    from database import FuturesPosition, SessionLocal
    d = SessionLocal()
    q = d.query(FuturesPosition).filter(FuturesPosition.portfolio_id == b.pid, FuturesPosition.lot_kind == kind).all()
    d.close()
    return q


def usd(b, kind):
    return round(sum(l.amount * b.fx.px[l.symbol] for l in lots(b, kind)), 1)


def exchange_ok(b):
    """Book = Binance for every coin, and one stop + one target per N2 short for its full size."""
    from database import FuturesPosition, SessionLocal
    d = SessionLocal()
    want = {}
    for l in d.query(FuturesPosition).filter(FuturesPosition.portfolio_id == b.pid).all():
        want[(l.symbol, l.direction)] = round(want.get((l.symbol, l.direction), 0) + l.amount, 6)
    d.close()
    assert want == {k: round(v, 6) for k, v in b.fx.pos.items() if abs(v) > 1e-9}
    for l in lots(b, "n2"):
        a = {x["type"]: x for x in b.fx.algos.values() if x["status"] == "NEW" and x["symbol"] == l.symbol}
        assert a["STOP_MARKET"]["trigger"] == pytest.approx(l.avg_entry_price * 1.3) and a["TAKE_PROFIT_MARKET"]["trigger"] == pytest.approx(l.avg_entry_price * 0.6)
        assert a["STOP_MARKET"]["qty"] == a["TAKE_PROFIT_MARKET"]["qty"] == l.amount


def test_v10_half_is_exactly_half(b):
    W = {LONG: 0.10}
    b.cfg = b.V.SMALL_V10
    b.tick(0, W=W, news=True)
    full = usd(b, "overlay"), b.state("v15")["pending"][0]["notional"]
    from database import FuturesPosition, Portfolio, SessionLocal
    d = SessionLocal()
    d.query(FuturesPosition).filter(FuturesPosition.portfolio_id == b.pid).delete()
    d.get(Portfolio, b.pid).balance_usd = 300.0
    from trading import state
    state.put(d, "v15", {}, b.pid)
    d.commit(); d.close()
    b.fx.pos.clear()
    b.cfg = b.V.MIX_50_50
    b.tick(6, W=W, news=True)
    assert (usd(b, "overlay"), b.state("v15")["pending"][0]["notional"]) == (pytest.approx(full[0] / 2, abs=0.1), pytest.approx(full[1] / 2, abs=0.1))
    assert b.state("v15")["cap"] == pytest.approx(300, abs=0.5), "the sizing capital stays the whole wallet"


def test_n2_short_with_stop_target_and_hedge(b):
    b.tick(0, n2=[EV])
    assert usd(b, "n2") == pytest.approx(75, abs=0.1), "0.5 x half of $300"
    assert usd(b, "n2hedge") == pytest.approx(100, abs=1), "BTC in real steps of 0.001"
    exchange_ok(b)
    n = len(b.fx.orders)
    b.tick(1, n2=[dict(EV, late=-1)]); b.tick(2, n2=[dict(EV, late=-2)])
    assert len(b.fx.orders) == n, "the same listing must not be traded again"
    b.guard()
    exchange_ok(b)


def test_n2_limits(b):
    from algorithms import n2_core
    ev = []
    for i in range(6):
        b.fx.px[f"K{i}USDT"] = 1.0
        ev.append(dict(source="bybit", base=f"K{i}", sym=f"K{i}USDT", age=100))
    b.tick(0, n2=ev + [dict(EV, age=9)])
    assert usd(b, "n2") == pytest.approx(300, abs=0.5) and len(lots(b, "n2")) == 4, "N2 shorts stop at 2 x half the wallet"
    assert not [l for l in lots(b, "n2") if l.symbol == COIN], "a perp younger than 10 days is not traded"
    assert any("no room" in x for x in b.logs) and any("9 days old" in x for x in b.logs)
    assert n2_core.N2["cap"] == 2.0
    exchange_ok(b)


def test_wrong_coin_is_not_traded_or_closed_as_soon_as_it_is_seen(b):
    b.same[COIN] = False
    b.tick(0, n2=[EV])
    assert not lots(b, "n2")
    b.same[SYM] = None                       # no price on the other exchange yet
    b.tick(1, n2=[dict(source="bybit", base="NEW", sym=SYM, age=100)])
    assert len(lots(b, "n2")) == 1
    b.same[SYM] = False
    b.tick(2)
    assert not lots(b, "n2") and not lots(b, "n2hedge")
    exchange_ok(b)


def test_n2_exits(b):
    b.tick(0, n2=[EV])
    l = lots(b, "n2")[0]
    b.fx.px[COIN] = 1.3
    b.tick(1)
    assert lots(b, "n2")[0].sl == l.sl, "N2 has no trailing stop"
    a = next(x for x in b.fx.algos.values() if x["type"] == "STOP_MARKET" and x["symbol"] == COIN)
    b.fx.px[COIN] = 2.6                      # Binance executes the stop
    from test_08_real_order_safety import FakeBinance  # noqa: F401
    o = dict(id="900", cid="x", symbol=COIN, side="BUY", positionSide="SHORT", type="MARKET", qty=a["qty"], price=0.0, status="NEW", executedQty=0.0, avgPrice=0)
    b.fx.orders["900"] = o; b.fx.fill(o); a["status"], a["actual"] = "FINISHED", "900"
    b.tick(2)
    assert not lots(b, "n2") and not lots(b, "n2hedge")
    exchange_ok(b)


def test_n2_time_exit_after_28_days(b, monkeypatch):
    b.fx.px[SYM] = 2.0
    b.tick(0, n2=[dict(EV, sym=SYM, base="NEW")])
    from database import FuturesPosition, SessionLocal
    from trading.lots import meta, set_meta
    d = SessionLocal()
    l = d.get(FuturesPosition, lots(b, "n2")[0].id)
    m = meta(l); m["held"] = 166; set_meta(l, m); d.commit(); d.close()
    b.tick(1)
    assert len(lots(b, "n2")) == 1
    b.tick(2)
    assert not lots(b, "n2") and any("N2 TIME EXIT" in x for x in b.logs) and not lots(b, "n2hedge")
    exchange_ok(b)


def test_both_may_short_the_same_coin(b):
    b.tick(0, news=True, n2=[dict(EV, source="upbit", base="NEW", sym=SYM)])
    b.fx.fill(b.fx.limit())
    b.guard()
    assert len(lots(b, "news")) == 1 and len(lots(b, "n2")) == 1
    exchange_ok_same = round(sum(l.amount for l in b.rows()), 6)
    assert exchange_ok_same == b.fx.short()


def test_switching_the_real_portfolio_leaves_open_trades_alone(b):
    W = {LONG: 0.10}
    b.cfg = b.V.SMALL_V10
    b.tick(0, W=W, news=True)
    b.fx.fill(b.fx.limit()); b.guard()
    b.tick(1, W=W)
    before = {(l.symbol, l.lot_kind): (l.amount, l.sl, l.tp) for k in ("overlay", "news", "hedge") for l in lots(b, k)}
    n = len(b.fx.orders)
    assert len(before) == 3
    b.cfg = b.V.MIX_50_50
    for i in (2, 3, 36, 78):                 # also over two Mondays
        b.tick(i, W=W)
    after = {(l.symbol, l.lot_kind): (l.amount, l.sl, l.tp) for k in ("overlay", "news", "hedge") for l in lots(b, k)}
    assert after == before and len(b.fx.orders) == n, "an open trade was touched"
    b.fx.px["ZZZUSDT"] = 10.0
    b.tick(79, W={**W, "ZZZUSDT": 0.10})
    new = [l for l in lots(b, "overlay") if l.symbol == "ZZZUSDT"][0]
    assert new.amount == pytest.approx(before[(LONG, "overlay")][0] / 2, rel=0.03), "new trades use half"
    b.tick(80, W={"ZZZUSDT": 0.10})
    assert not [l for l in lots(b, "overlay") if l.symbol == LONG], "an old trade still ends on its signal"
    b.tick(81, W=W)
    assert [l for l in lots(b, "overlay") if l.symbol == LONG][0].amount == pytest.approx(new.amount, rel=0.05), "and comes back at half size"


def test_n2_trouble_never_stops_v10(b, monkeypatch):
    monkeypatch.setattr(b.core, "step", lambda *a, **k: 1 / 0)
    b.tick(0, W={LONG: 0.10}, n2=[EV])
    assert usd(b, "overlay") == pytest.approx(30, abs=0.2) and any("[N2] [ALERT]" in x for x in b.logs) and not any("ERROR" in x for x in b.logs)
    exchange_ok(b)


def test_lost_answer_is_not_sent_twice(b):
    b.fx.lose = lambda m, p, q: "after" if m == "POST" and p.endswith("/order") and q.get("symbol") == COIN else None
    b.tick(0, n2=[EV])
    b.fx.lose = None
    b.guard(); b.tick(1, n2=[dict(EV, late=-1)]); b.guard()
    assert usd(b, "n2") == pytest.approx(75, abs=0.1) and sum(o["symbol"] == COIN for o in b.fx.orders.values()) == 1
    exchange_ok(b)


def test_news_before_the_switch_is_ignored_and_a_missed_round_is_caught_up(b):
    b.tick(5, n2=[dict(EV, late=-2)])
    assert not lots(b, "n2"), "listings from before the switch are not ours"
    b.tick(9, n2=[dict(source="bybit", base="NEW", sym=SYM, age=50, late=-2)])      # rounds 6-8 did not run
    assert len(lots(b, "n2")) == 1


def test_sources_refresh_and_recent(backend_modules, monkeypatch):
    from database import AlgoState, SessionLocal
    from trading import n2_sources as n
    T = pd.Timestamp("2027-01-05 04:00")
    with open(n.SEED, encoding="utf-8") as f:
        old = json.load(f)["kucoin"][0]
    monkeypatch.setattr(n, "kucoin", lambda: [(old, T), ("ZZ1", T + pd.Timedelta(hours=1)), ("ZZ1", T + pd.Timedelta(hours=3))])
    monkeypatch.setattr(n, "bybit", lambda: 1 / 0)
    monkeypatch.setattr(n, "binance", lambda: [("ZZ2", T - pd.Timedelta(days=3))])
    monkeypatch.setattr(n, "bithumb_new", lambda known: [("ZZ3", T + pd.Timedelta(hours=11))])      # its first day is not over
    db = SessionLocal()
    db.query(AlgoState).filter(AlgoState.key == n.KEY).delete()
    logs = []
    S = n.refresh(db, T + pd.Timedelta(hours=4, seconds=20), logs.append)
    ev = n.recent({"upbit": {"UPB": (T + pd.Timedelta(hours=2)).isoformat(), "OLD": "old"}}, S, T, 4)
    assert [(e["source"], e["base"]) for e in ev] == [("kucoin", "ZZ1"), ("upbit", "UPB")] and "bybit" in logs[0]
    assert S["kucoin"][old] == "old", "a coin the exchange had before is never news"
    db.query(AlgoState).filter(AlgoState.key == n.KEY).delete(); db.commit(); db.close()


def test_portfolio_setup_runs_once(backend_modules):
    from database import Portfolio, SessionLocal
    main = backend_modules["main"]
    db = SessionLocal()
    main.setup_50_50(db)
    assert not db.query(Portfolio).filter(Portfolio.algorithm_name.like("50 + 50%")).count(), "nothing to do without the real portfolio"
    p = Portfolio(algorithm_name="SMALL V10 - REAL $300", file_name="small_v10.py", algo_type="crypto", trading_type="future", execution_type="real", balance_usd=304.15, initial_balance=299.19, is_paused=1, is_deleted=0)
    db.add(p); db.commit()
    for _ in range(3):
        main.setup_50_50(db)
    q = {x.execution_type: x for x in db.query(Portfolio).filter(Portfolio.algorithm_name.like("50 + 50%")).all()}
    try:
        assert set(q) == {"real", "paper"} and q["real"].id == p.id and q["real"].file_name == q["paper"].file_name == "mix_50_50.py"
        assert (q["real"].balance_usd, q["real"].initial_balance, q["real"].is_paused) == (304.15, 299.19, 1), "money and pause state stay"
        assert (q["paper"].balance_usd, q["paper"].is_paused) == (300.0, 0)
    finally:
        for x in q.values():
            db.delete(x)
        db.commit(); db.close()
