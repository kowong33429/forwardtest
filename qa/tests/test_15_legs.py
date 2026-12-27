"""50 + 50 + legs: the two long / short legs beside V10 and N2 on one wallet, against the fake Binance. Real-money mode unless said otherwise."""
import numpy as np
import pandas as pd
import pytest
from test_08_real_order_safety import SYM, T0, bot  # noqa: F401
from test_14_mix_50_50 import COIN, EV, LONG, b, exchange_ok, lots, usd  # noqa: F401

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
UP, DN = "UPPUSDT", "DNNUSDT"


@pytest.fixture
def g(b, monkeypatch):
    from algorithms import legs_core
    from database import AlgoState, FuturesPosition, FuturesTrade, SessionLocal
    d = SessionLocal()                   # SQLite gives a new portfolio the id of a deleted one, and that one's saved state and positions are still there (Postgres never reuses ids)
    for t in (AlgoState, FuturesPosition, FuturesTrade):
        d.query(t).filter(t.portfolio_id == b.pid).delete()
    d.commit(); d.close()
    b.fx.px.update({UP: 5.0, DN: 1.0, "ETHUSDT": 2000.0})
    least = {"BTCUSDT": "50", "ETHUSDT": "20"}
    monkeypatch.setattr(legs_core.market, "exchange_info", lambda: {s: dict(filters={"MIN_NOTIONAL": {"notional": least.get(s, "5")}}) for s in b.fx.px})
    b.legs, b.cfg, snap = {}, b.V.MIX_LEGS, b.snap
    b.snap = lambda *a, **k: dict(snap(*a, **k), legs=b.legs)
    b.L = legs_core
    return b


def side(b, d):
    return round(sum(l.amount * b.fx.px[l.symbol] for l in lots(b, "legs") if l.direction == d), 1)


def test_targets_become_orders_and_v10_and_n2_do_not_change(g):
    W = {LONG: 0.10}
    g.legs = {UP: 0.10, DN: -0.05}
    g.tick(0, W=W, n2=[EV], news=True)
    assert (side(g, "LONG"), side(g, "SHORT")) == (30, 15), "share x the whole wallet"
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2) and usd(g, "n2") == pytest.approx(75, abs=0.1) and usd(g, "n2hedge") == pytest.approx(100, abs=1)
    assert g.state("v15")["pending"][0]["notional"] == pytest.approx(300 * .5 / 3 * .24 * 1.5 * 4), "V10's news short is sized as in 50 + 50"
    exchange_ok(g)


def test_small_moves_wait_and_out_means_out(g):
    g.legs = {UP: 0.10, DN: -0.05}
    g.tick(0); n = len(g.fx.orders)
    g.legs = {UP: 0.11, DN: -0.04}
    g.tick(1)
    assert len(g.fx.orders) == n, "$3 changes are below Binance's minimum"
    g.legs = {UP: 0.13}
    g.tick(2)
    assert (side(g, "LONG"), side(g, "SHORT"), len(lots(g, "legs"))) == (39, 0, 1)
    g.legs = {UP: -0.10}
    g.tick(3)
    assert (side(g, "LONG"), side(g, "SHORT")) == (0, 30), "turned round: closed first, then opened"
    g.legs = {UP: 0.01}
    g.tick(4)
    assert not lots(g, "legs"), "the other side is too small to open, but the old one is closed"
    g.legs = {}
    g.tick(5)
    exchange_ok(g)


def test_minimum_orders_of_binance(g):
    g.legs = {UP: 0.0165, DN: -0.03, "BTCUSDT": 0.10, "ETHUSDT": 0.05}
    g.tick(0)
    assert {l.symbol for l in lots(g, "legs")} == {DN} and any("too small for Binance: 3" in x for x in g.logs)
    assert len(g.fx.orders) == 1, "nothing is sent that Binance would refuse"
    exchange_ok(g)


def test_no_targets_leaves_positions_and_sets_off_the_alarm(g):
    g.legs = {UP: 0.10}
    g.tick(0); n = len(g.fx.orders)
    g.legs = None
    g.tick(1)
    assert len(g.fx.orders) == n and side(g, "LONG") == 30 and any("[LEGS] [ALERT]" in x for x in g.logs)


def test_same_coin_in_v10_and_legs_on_both_sides(g):
    g.legs = {LONG: -0.08}
    g.tick(0, W={LONG: 0.10})
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2) and side(g, "SHORT") == 24, g.logs
    exchange_ok(g)
    g.legs = {}
    g.tick(1, W={LONG: 0.10})
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2) and not lots(g, "legs"), "closing the leg leaves V10's position alone"
    exchange_ok(g)
    g.legs = {LONG: 0.08}
    g.tick(2, W={LONG: 0.10}); g.legs = {}; g.tick(3, W={LONG: 0.10})
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2) and not lots(g, "legs"), "same side: only the leg's part is sold"
    exchange_ok(g)


def test_lost_answer_and_refused_order(g):
    g.legs = {UP: 0.10, DN: -0.05}
    g.fx.lose = lambda m, p, q: "after" if m == "POST" and p.endswith("/order") and q.get("symbol") == UP else None
    g.fx.refuse = lambda m, p, q: -2019 if m == "POST" and p.endswith("/order") and q.get("symbol") == DN else None
    g.tick(0)
    assert not [l for l in lots(g, "legs") if l.symbol == DN], "margin is insufficient: nothing booked"
    g.fx.lose = g.fx.refuse = None
    g.guard(); g.tick(1); g.guard()
    assert (side(g, "LONG"), side(g, "SHORT")) == (30, 15) and sum(o["symbol"] == UP for o in g.fx.orders.values()) == 1
    exchange_ok(g)


def test_trouble_in_the_legs_never_stops_the_rest(g, monkeypatch):
    monkeypatch.setattr(g.L, "step", lambda *a, **k: 1 / 0)
    g.tick(0, W={LONG: 0.10}, n2=[EV])
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2) and usd(g, "n2") == pytest.approx(75, abs=0.1) and any("[LEGS] [ALERT]" in x for x in g.logs), g.logs
    assert not any("ERROR" in x for x in g.logs)
    exchange_ok(g)


def test_same_bar_twice_and_paused_guard_do_nothing(g):
    g.legs = {UP: 0.10}
    g.tick(0); n = len(g.fx.orders)
    g.legs = {UP: 0.20}
    g.tick(0); g.guard(); g.guard(30)
    assert len(g.fx.orders) == n


def test_switch_from_50_50_leaves_open_trades_alone(g):
    g.cfg = g.V.MIX_50_50
    g.tick(0, W={LONG: 0.10}, n2=[EV])
    before = {l.id: (l.symbol, l.amount, l.sl, l.tp) for k in ("overlay", "n2", "n2hedge") for l in lots(g, k)}
    g.cfg, g.legs = g.V.MIX_LEGS, {UP: 0.10}
    g.tick(1, W={LONG: 0.10}, n2=[dict(EV, late=-1)])
    assert before == {l.id: (l.symbol, l.amount, l.sl, l.tp) for k in ("overlay", "n2", "n2hedge") for l in lots(g, k)}
    assert side(g, "LONG") == 30
    exchange_ok(g)


@pytest.mark.parametrize("money", [300, 25000, 150000])
def test_size_does_not_step_down_when_the_account_grows(g, money):
    g.fx.margin_balance = float(money)
    from database import Portfolio, SessionLocal
    d = SessionLocal(); d.get(Portfolio, g.pid).balance_usd = float(money); d.commit(); d.close()
    g.legs = {UP: 0.10}
    g.tick(0, W={LONG: 0.10})
    assert any("size multiplier 1.00" in x for x in g.logs), [x for x in g.logs if "[RISK]" in x]
    assert usd(g, "overlay") == pytest.approx(money * .10, rel=0.02) and side(g, "LONG") == pytest.approx(money * .10, rel=0.02)
    assert g.V.SMALL_V10["wealth"] and g.V.MIX_50_50["wealth"] and not g.V.MIX_LEGS["wealth"], "only the strategy with legs loses the steps"


def test_paper_uses_the_same_minimums(g):
    from database import Portfolio, SessionLocal
    d = SessionLocal(); d.get(Portfolio, g.pid).execution_type = "paper"; d.commit(); d.close()
    g.legs = {UP: 0.10, DN: -0.01, "BTCUSDT": 0.10}
    g.tick(0)
    assert [l.symbol for l in lots(g, "legs")] == [UP] and not g.fx.orders


def test_leg_coins_never_enter_v10s_lists(g):
    from database import SessionLocal
    g.legs = {UP: 0.10, DN: -0.05}
    g.tick(0, W={LONG: 0.10})
    d = SessionLocal()
    try:
        assert not {UP, DN} & g.V._held_symbols(d) and {UP, DN} <= g.V._n2_symbols(d)
    finally:
        d.close()


# ---------------------------------------------------------------- formulas
def market_days(n=120, coins=60):
    ix = pd.date_range("2026-01-01", periods=n, freq="D")
    cols = [f"C{i:02d}USDT" for i in range(coins)]
    q = pd.DataFrame([[1e8 - i * 1e6 for i in range(coins)]] * n, ix, cols)
    return dict(close=pd.DataFrame([[100.0 + (t if i % 2 else -t / 2) for i in range(coins)] for t in range(n)], ix, cols), qvol=q, tb=q * pd.Series(np.linspace(.4, .6, coins), cols))


def test_daily_choice_of_coins(backend_modules):
    from algorithms import legs_core as L
    D = market_days()
    W, ranked = L.daily_weights(D)
    w = W.iloc[-1]
    assert ranked == 50 and not w.iloc[50:].any(), "only the 50 most traded"
    assert abs(w.abs().sum()) <= 1 + 1e-9 and w.sum() == pytest.approx(0, abs=1e-9)
    x, _ = L._long_short(D["tb"] / D["qvol"], D["qvol"].rank(axis=1, ascending=False)), 0
    assert np.allclose(x.iloc[-1], [-0.05] * 10 + [0] * 30 + [0.05] * 10 + [0] * 10), "10 coins a side, 5% each"
    cut = {k: v.iloc[:100] for k, v in D.items()}
    assert L.daily_weights(cut)[0].iloc[-1].equals(W.iloc[99]), "later days change nothing"


def test_coin_stop_and_size_rule(backend_modules):
    from algorithms import legs_core as L
    ix = pd.date_range("2026-01-01", periods=400, freq="4h")
    c = pd.DataFrame(100.0, ix, ["A", "B"])
    c.loc[ix[300]:, "A"] = 75.0                                    # long A falls 25% in one bar
    W = pd.DataFrame({"A": .5, "B": -.5}, pd.date_range("2026-01-01 04:00", periods=80, freq="D").normalize())
    X, out, scale = L.weights_4h(W, c.shift(1).fillna(100.0), c)
    assert X["A"].iloc[299] == pytest.approx(.5) and (X["A"].iloc[300:342] == 0).all() and X["A"].iloc[343] > 0, "out for 42 bars, then back"
    assert (X["B"].iloc[300:342] < 0).all() and not out
    assert X.abs().sum(axis=1).max() <= 1 + 1e-9 and 0 < scale < 1, "a wild month makes the legs smaller, never bigger"


def test_incomplete_data_gives_no_targets(backend_modules, monkeypatch):
    from algorithms import legs_core as L
    t = pd.Timestamp("2026-04-30 20:00")
    D = market_days()
    monkeypatch.setattr(L.market, "exchange_info", lambda: {s: {} for s in D["close"]})
    monkeypatch.setattr(L, "daily_panel", lambda syms, day: {k: v.iloc[:-3] for k, v in D.items()})
    with pytest.raises(RuntimeError, match="not complete"):
        L.targets(t, lambda m: None)


def test_portfolio_switch_runs_once(backend_modules):
    from database import Portfolio, SessionLocal
    main, db = backend_modules["main"], SessionLocal()
    kw = dict(file_name="mix_50_50.py", algo_type="crypto", trading_type="future", is_deleted=0)
    p = Portfolio(algorithm_name="50 + 50 - REAL $300", execution_type="real", balance_usd=304.15, initial_balance=299.19, is_paused=1, **kw)
    q = Portfolio(algorithm_name="50 + 50 - PAPER $300", execution_type="paper", balance_usd=300, initial_balance=300, is_paused=1, **kw)
    db.add_all([p, q]); db.commit()
    for _ in range(3):
        main.setup_legs(db)
    rows = db.query(Portfolio).filter(Portfolio.algorithm_name.like("50 + 50%"), Portfolio.is_deleted == 0).all()
    try:
        new = {x.execution_type: x for x in rows if x.file_name == "mix_50_50_legs.py"}
        assert len(rows) == 3 and new["real"].id == p.id and (p.balance_usd, p.initial_balance, p.is_paused) == (304.15, 299.19, 1)
        assert q.file_name == "mix_50_50.py" and new["paper"].balance_usd == 300
    finally:
        for x in rows:
            db.delete(x)
        db.commit(); db.close()
