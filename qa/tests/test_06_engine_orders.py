"""
End-to-end order flow through the trading engine against the fake MT5 bridge:
REAL forex portfolio -> engine tick -> order opened on bridge -> saved in DB with ticket
-> next tick closes it. Also: paper never touches the bridge, and orphan orders tagged
FT-P<id> are recovered (only this portfolio's orders).

The strategy is replaced by a stub so the signal is deterministic; everything else
(engine, mt5_service, data_fetcher, DB) is the real backend code.
"""
import types

import pytest

pytestmark = [pytest.mark.pre_only, pytest.mark.mt5_mock, pytest.mark.engine]
SYM = "XAUUSDc"
STUB_FILE = "qa_stub_strategy.py"


class Signal:
    weight = 0.0


def _stub_allocations(market_data, current_holdings=None, total_value=0, trade_history=None, live_execute=False):
    price = float(market_data[SYM]["close"].iloc[-1])
    reasons = {SYM: {"decision_logic": "QA stub", "price": price, "sl": price - 20, "tp": price + 40, "atr": 10.0,
                     "is_trending": True, "kalman_momentum": 1 if Signal.weight >= 0 else -1}}
    return ({SYM: Signal.weight} if Signal.weight else {}), reasons


@pytest.fixture
def eng(backend_modules, mock_bridge, monkeypatch):
    engine = backend_modules["engine"]
    svc = backend_modules["mt5_service"]
    stub = types.SimpleNamespace(get_target_allocations=_stub_allocations)
    real_import = engine.importlib.import_module

    def fake_import(name, *a, **kw):
        if name == f"algorithms.{STUB_FILE[:-3]}":
            return stub
        return real_import(name, *a, **kw)

    monkeypatch.setattr(engine.importlib, "import_module", fake_import)
    monkeypatch.setattr(svc, "is_forex_market_open", lambda symbol="XAUUSDc": (True, "QA: open"))
    mock_bridge.reset(margin_mode="hedging", market_open=True)
    Signal.weight = 0.0
    return engine


@pytest.fixture
def make_port(backend_modules):
    db_mod = backend_modules["database"]
    db = db_mod.SessionLocal()
    created = []

    def _make(execution_type="real"):
        # one REAL forex portfolio at a time so the MT5 balance-sync path is exercised
        for p in db.query(db_mod.Portfolio).filter(db_mod.Portfolio.algo_type == "forex").all():
            p.is_deleted = 1
        port = db_mod.Portfolio(algorithm_name=f"QA-AUTO-engine-{execution_type}", file_name=STUB_FILE,
                                algo_type="forex", trading_type="future", execution_type=execution_type,
                                balance_usd=10000, initial_balance=10000, high_water_mark=10000, is_paused=0)
        db.add(port)
        db.commit()
        db.refresh(port)
        created.append(port.id)
        return port.id

    yield _make
    for pid in created:
        p = db.get(db_mod.Portfolio, pid)
        p.is_deleted = 1
    db.commit()
    db.close()


def _db_state(backend_modules, pid):
    d = backend_modules["database"]
    db = d.SessionLocal()
    try:
        pos = db.query(d.FuturesPosition).filter(d.FuturesPosition.portfolio_id == pid).all()
        trades = db.query(d.FuturesTrade).filter(d.FuturesTrade.portfolio_id == pid).order_by(d.FuturesTrade.id).all()
        logs = db.query(d.EngineLog).filter(d.EngineLog.portfolio_id == pid).count()
        port = db.get(d.Portfolio, pid)
        return ([(p.symbol, p.direction, p.amount, p.ticket_id, p.sl, p.tp) for p in pos],
                [(t.action, t.direction, t.ticket_id) for t in trades], logs, port.balance_usd)
    finally:
        db.close()


def test_real_tick_opens_order_on_mt5_and_saves_ticket(eng, make_port, mock_bridge, backend_modules):
    pid = make_port("real")
    Signal.weight = 0.05
    eng.tick_engine(portfolio_id=pid)

    bridge = mock_bridge.state()
    trades = [d for d in bridge["deals"] if d["kind"] == "trade"]
    assert len(trades) == 1, f"expected exactly one order, bridge got {trades}"
    order = trades[0]
    assert order["symbol"] == SYM and order["action"] == "buy"
    assert order["comment"] == f"FT-P{pid}", "order must be tagged with its portfolio"
    assert order["volume"] == 0.25          # 10000 * 5% / (20 SL distance * 100 oz)
    assert order["sl"] > 0 and order["tp"] > order["sl"]

    positions, ftrades, logs, balance = _db_state(backend_modules, pid)
    assert len(positions) == 1
    ticket = str(bridge["positions"][0]["ticket"])
    assert positions[0][3] == ticket, "DB position must store the MT5 ticket"
    assert ftrades == [("OPEN", "LONG", ticket)]
    assert logs >= 1
    assert balance == 10000.0               # synced from MT5 account

    # A second tick with the same signal must not open a duplicate order
    eng.tick_engine(portfolio_id=pid)
    assert len([d for d in mock_bridge.state()["deals"] if d["kind"] == "trade"]) == 1


@pytest.mark.parametrize("margin_mode", ["netting", "hedging"])
def test_real_tick_closes_order_on_mt5(eng, make_port, mock_bridge, backend_modules, margin_mode):
    mock_bridge.reset(margin_mode=margin_mode)
    pid = make_port("real")
    Signal.weight = 0.05
    eng.tick_engine(portfolio_id=pid)
    assert len(mock_bridge.state()["positions"]) == 1

    Signal.weight = 0.0                    # strategy now wants flat
    eng.tick_engine(portfolio_id=pid)

    positions, ftrades, _, _ = _db_state(backend_modules, pid)
    assert positions == [], "DB position should be closed"
    assert [t[0] for t in ftrades] == ["OPEN", "CLOSE"]
    deals = mock_bridge.state()["deals"]
    assert [d["kind"] for d in deals] == ["trade", "close"], "must close by ticket, never with an opposite order"
    assert str(deals[1]["ticket"]) == ftrades[0][2] == ftrades[1][2]
    assert mock_bridge.state()["positions"] == [], "position is still open on MT5 after the engine closed it"


def test_paper_tick_never_sends_orders(eng, make_port, mock_bridge, backend_modules):
    pid = make_port("paper")
    Signal.weight = 0.05
    eng.tick_engine(portfolio_id=pid)
    Signal.weight = 0.0
    eng.tick_engine(portfolio_id=pid)
    assert [d for d in mock_bridge.state()["deals"] if d["kind"] == "trade"] == [], "paper portfolio sent a real order!"
    _, ftrades, _, _ = _db_state(backend_modules, pid)
    assert [t[0] for t in ftrades] == ["OPEN", "CLOSE"]


def test_recovers_own_orphan_order_but_not_other_portfolios(eng, make_port, mock_bridge, backend_modules):
    pid = make_port("real")
    svc = backend_modules["mt5_service"]
    # another portfolio's order on the same shared account must be ignored
    svc.execute_trade(SYM, "LONG", 0.5, 0, 0, comment=f"FT-P{pid + 1000}")
    # this portfolio's order that was opened but never saved to DB (e.g. crash after send)
    orphan = svc.execute_trade(SYM, "LONG", 0.25, 0, 0, comment=f"FT-P{pid}")["ticket"]
    deals_before = len(mock_bridge.state()["deals"])

    Signal.weight = 0.05
    eng.tick_engine(portfolio_id=pid)

    assert len(mock_bridge.state()["deals"]) == deals_before, "engine re-sent an order that was already open"
    positions, ftrades, _, _ = _db_state(backend_modules, pid)
    assert positions and positions[0][3] == str(orphan), "orphan order was not recovered into the DB"


def test_untagged_order_adopted_only_by_the_sole_real_forex_portfolio(eng, make_port, mock_bridge, backend_modules):
    d, svc = backend_modules["database"], backend_modules["mt5_service"]
    first = make_port("real")
    second = make_port("real")             # make_port soft-deletes the other forex portfolios
    db = d.SessionLocal()
    try:
        db.get(d.Portfolio, first).is_deleted = 0
        db.commit()
        ticket = str(svc.execute_trade(SYM, "LONG", 0.25, 0, 0, comment="Open position")["ticket"])
        assert eng.reconcile_mt5_positions(db, db.get(d.Portfolio, second), {SYM})
        assert _db_state(backend_modules, second)[0] == [], "owner is unknown with two real portfolios"
        db.get(d.Portfolio, first).is_deleted = 1
        db.commit()
        assert eng.reconcile_mt5_positions(db, db.get(d.Portfolio, second), {SYM})
        assert [p[3] for p in _db_state(backend_modules, second)[0]] == [ticket]
    finally:
        db.close()


def test_paused_portfolio_is_skipped(eng, make_port, mock_bridge, backend_modules):
    pid = make_port("real")
    d = backend_modules["database"]
    db = d.SessionLocal()
    db.get(d.Portfolio, pid).is_paused = 1
    db.commit()
    db.close()
    Signal.weight = 0.05
    eng.tick_engine(portfolio_id=pid)
    assert mock_bridge.state()["deals"] == []
