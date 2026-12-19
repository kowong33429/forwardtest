"""
Post-deploy: the DEPLOYED backend can reach the real VPS MT5 bridge.

Read-only by default (health, balance, positions, symbol, candles).
test_live_open_close_order places a REAL 0.01 lot and closes it: it only runs with
`run_qa.py post --live-orders`, which asks a human to type the confirmation.
"""
import time

import pytest
import requests

LIVE_SYM = "XAUUSDc"


@pytest.fixture(scope="session")
def bridge(cfg):
    if not (cfg.mt5_bridge_url and cfg.mt5_api_secret):
        pytest.skip("QA_MT5_BRIDGE_URL / QA_MT5_API_SECRET not set: direct bridge checks skipped")
    h = {"Authorization": f"Bearer {cfg.mt5_api_secret}"}

    def get(path, **kw):
        return requests.get(cfg.mt5_bridge_url + path, headers=h, timeout=15, **kw)

    def post(path, **kw):
        return requests.post(cfg.mt5_bridge_url + path, headers=h, timeout=20, **kw)

    return types_ns(get=get, post=post)


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


@pytest.mark.mt5_live
def test_deployed_backend_mt5_health(api, auth):
    """Deployed backend -> VPS bridge -> MT5 terminal: connected, balance returned."""
    r = api.get("/api/mt5/health", headers=auth, timeout=30)
    assert r.status_code == 200, f"backend cannot reach MT5 bridge: {r.status_code} {r.text[:300]}"
    h = r.json()
    assert h["status"] == "connected"
    assert isinstance(h["balance"], (int, float)) and h["balance"] > 0, f"balance looks wrong: {h}"
    assert h["equity"] is not None and h["login"]


@pytest.mark.mt5_live
def test_bridge_terminal_connected(bridge):
    r = bridge.get("/")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "connected": True}, "MT5 terminal on the VPS is not connected to the broker"


@pytest.mark.mt5_live
def test_bridge_requires_token(cfg):
    if not cfg.mt5_bridge_url:
        pytest.skip("QA_MT5_BRIDGE_URL not set")
    r = requests.get(cfg.mt5_bridge_url + "/account", timeout=15)
    assert r.status_code == 401, "MT5 bridge answers WITHOUT a token: anyone can trade your account"


@pytest.mark.mt5_live
def test_bridge_account_balance(bridge):
    acc = bridge.get("/account").json()
    assert acc["balance"] > 0 and acc["trade_allowed"] is True, "trading not allowed on the MT5 account"


@pytest.mark.mt5_live
def test_bridge_open_orders_readable(bridge):
    r = bridge.get("/positions")
    assert r.status_code == 200 and isinstance(r.json(), list)
    for p in r.json():
        assert {"ticket", "symbol", "type", "volume", "price_open", "comment"} <= p.keys()


@pytest.mark.mt5_live
def test_bridge_symbol_and_history(bridge):
    s = bridge.get("/symbol", params={"symbol": LIVE_SYM})
    assert s.status_code == 200, f"{LIVE_SYM} missing from Market Watch"
    candles = bridge.get("/history", params={"symbol": LIVE_SYM, "timeframe": "1d", "limit": 150}).json()
    assert len(candles) >= 130, "V43 needs >= 130 daily candles"


@pytest.mark.mt5_live
def test_db_positions_match_mt5(api, bridge):
    """Every open real forex position in the DB should still exist on MT5 (else the DB is out of sync)."""
    mt5_tickets = {str(p["ticket"]) for p in bridge.get("/positions").json()}
    missing = []
    for port in api.get("/portfolios").json():
        if port["execution_type"] != "real" or port["algo_type"] != "forex":
            continue
        for fp in port["futures_positions"]:
            if fp.get("ticket_id") and fp["ticket_id"] not in mt5_tickets:
                missing.append((port["algorithm_name"], fp["symbol"], fp["ticket_id"]))
    assert not missing, f"DB positions not found on MT5 (closed by SL/TP or manually?): {missing}"


@pytest.mark.live_orders
def test_live_open_close_order(bridge):
    """REAL MONEY: open 0.01 lot BUY, see it in positions, close it, see it gone."""
    sym_info = bridge.get("/symbol", params={"symbol": LIVE_SYM}).json()
    vol = max(0.01, sym_info.get("volume_min", 0.01))
    r = bridge.post("/trade", json={"symbol": LIVE_SYM, "action": "buy", "volume": vol, "comment": "QA-LIVE-TEST"}).json()
    assert r.get("success"), f"open failed: {r}"
    ticket = r["order_ticket"]
    try:
        time.sleep(1)
        assert any(p["ticket"] == ticket for p in bridge.get("/positions").json()), "opened order not visible"
    finally:
        c = bridge.post("/trade", json={"symbol": LIVE_SYM, "action": "sell", "volume": vol, "comment": "QA-LIVE-CLOSE"}).json()
        assert c.get("success"), f"close deal failed: {c}"
    time.sleep(1)
    left = [p for p in bridge.get("/positions").json() if p["comment"].startswith("QA-LIVE")]
    assert not left, (f"QA positions still open after close (hedging account: the opposite deal opened a new "
                      f"position instead of closing) - CLOSE THEM MANUALLY IN MT5: {left}")
