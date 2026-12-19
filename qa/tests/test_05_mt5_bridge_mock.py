"""
MT5 (VPS bridge) connectivity: connect, get balance, open, get orders, modify, close.
Runs pre-deploy against the fake bridge (qa/mock_mt5_bridge.py), both through the
running backend's HTTP API and through backend/services/mt5_service.py directly.
"""
import pytest
import requests

pytestmark = [pytest.mark.pre_only, pytest.mark.mt5_mock]
SYM = "XAUUSDc"


@pytest.fixture(autouse=True)
def _clean_bridge(mock_bridge):
    mock_bridge.reset(margin_mode="hedging", market_open=True)
    yield


def test_backend_mt5_health_reports_balance(api, auth):
    """GET /api/mt5/health: backend reaches the bridge and returns account balance."""
    r = api.get("/api/mt5/health", headers=auth)
    assert r.status_code == 200, r.text
    h = r.json()
    assert h["status"] == "connected"
    assert h["balance"] == 10000.0 and h["equity"] == 10000.0
    assert h["login"] and h["server"] and h["currency"]


def test_bridge_rejects_bad_token(mock_bridge):
    r = requests.get(f"{mock_bridge.url}/account", headers={"Authorization": "Bearer wrong"}, timeout=5)
    assert r.status_code == 401


def test_service_check_health(backend_modules):
    h = backend_modules["mt5_service"].check_health()
    assert h["status"] == "connected" and h["balance"] == 10000.0


def test_service_health_error_with_wrong_token(backend_modules, monkeypatch):
    svc = backend_modules["mt5_service"]
    monkeypatch.setattr(svc, "HEADERS", {"Authorization": "Bearer wrong"})
    h = svc.check_health()
    assert h["status"] == "error" and "401" in h["message"]


def test_open_order_then_get_orders(backend_modules, mock_bridge):
    svc = backend_modules["mt5_service"]
    res = svc.execute_trade(SYM, "LONG", 0.01, sl=2600.123, tp=2700.456, comment="FT-P1")
    assert res["status"] == "success" and res["ticket"]
    positions = svc.get_open_positions()
    assert len(positions) == 1
    p = positions[0]
    assert p["ticket"] == res["ticket"] and p["symbol"] == SYM
    assert p["type"] == 0 and p["volume"] == 0.01          # BUY
    assert p["sl"] == 2600.123 and p["tp"] == 2700.456
    assert p["comment"] == "FT-P1"                         # portfolio tag is kept
    deal = mock_bridge.state()["deals"][-1]
    assert deal["action"] == "buy"


def test_short_order_maps_to_sell(backend_modules, mock_bridge):
    svc = backend_modules["mt5_service"]
    assert svc.execute_trade(SYM, "SHORT", 0.02, sl=None, tp=None)["status"] == "success"
    deal = mock_bridge.state()["deals"][-1]
    assert deal["action"] == "sell" and deal["sl"] == 0.0 and deal["tp"] == 0.0


def test_modify_sl_tp(backend_modules):
    svc = backend_modules["mt5_service"]
    t = svc.execute_trade(SYM, "LONG", 0.01, sl=2600, tp=2700)["ticket"]
    assert svc.modify_position(t, 2650, 2750)["status"] == "success"
    p = svc.get_open_positions()[0]
    assert (p["sl"], p["tp"]) == (2650, 2750)
    assert svc.modify_position(123, 1, 2)["status"] == "error"


@pytest.mark.parametrize("margin_mode", ["netting", "hedging"])
def test_close_order_by_ticket(backend_modules, mock_bridge, margin_mode):
    mock_bridge.reset(margin_mode=margin_mode)
    svc = backend_modules["mt5_service"]
    ticket = svc.execute_trade(SYM, "LONG", 0.01, sl=0, tp=0)["ticket"]
    assert len(svc.get_open_positions()) == 1
    assert svc.get_position_deals(ticket) is None
    res = svc.close_position(ticket)
    assert res["status"] == "success" and res["already_closed"] is False
    assert svc.get_open_positions() == []
    assert svc.get_position_deals(ticket)["price"] == res["price"]
    assert svc.close_position(ticket)["already_closed"] is True
    assert svc.close_position(123)["status"] == "not_found"


def test_market_closed_order_reports_error(backend_modules, mock_bridge):
    mock_bridge.reset(market_open=False)
    res = backend_modules["mt5_service"].execute_trade(SYM, "LONG", 0.01, 0, 0)
    assert res["status"] == "error" and "closed" in res["message"].lower()


def test_market_open_check_uses_bridge(backend_modules, mock_bridge, monkeypatch):
    svc = backend_modules["mt5_service"]
    from datetime import datetime as real_dt

    class Tuesday(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 15, 10, 0, tzinfo=tz)

    monkeypatch.setattr(svc, "datetime", Tuesday)
    assert svc.is_forex_market_open(SYM)[0] is True
    mock_bridge.reset(market_open=False)
    is_open, reason = svc.is_forex_market_open(SYM)
    assert is_open is False and "disabled" in reason

    class Saturday(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 19, 10, 0, tzinfo=tz)

    monkeypatch.setattr(svc, "datetime", Saturday)
    assert svc.is_forex_market_open(SYM) == (False, "MARKET CLOSED: Forex market is closed on Saturday.")


def test_history_candles(backend_modules):
    df = backend_modules["mt5_service"].fetch_historical_klines(SYM, timeframe="1d", limit=200)
    assert df is not None and len(df) == 200
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
