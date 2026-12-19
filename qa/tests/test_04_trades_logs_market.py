"""Order history (spot + futures), engine logs and market prices."""
import pytest


def _first_portfolio(api):
    ports = api.get("/portfolios").json()
    return ports[0] if ports else None


@pytest.mark.smoke
@pytest.mark.parametrize("endpoint", ["trades", "futures_trades"])
def test_trade_history_pagination(api, endpoint):
    port = _first_portfolio(api)
    if not port:
        pytest.skip("no portfolios to read history from")
    r = api.get(f"/{endpoint}/{port['id']}?page=1&limit=5")
    assert r.status_code == 200
    body = r.json()
    assert {"data", "total", "page", "limit", "total_pages"} <= body.keys()
    assert body["page"] == 1 and body["limit"] == 5
    assert len(body["data"]) <= 5
    assert body["total_pages"] == (body["total"] + 4) // 5
    for t in body["data"]:
        assert t["portfolio_id"] == port["id"]
        assert t["amount"] is not None and t["price"] is not None
    # timestamps newest first
    ts = [t["timestamp"] for t in body["data"] if t["timestamp"]]
    assert ts == sorted(ts, reverse=True)


@pytest.mark.smoke
def test_trade_search_filters_symbol(api):
    port = _first_portfolio(api)
    if not port:
        pytest.skip("no portfolios")
    r = api.get(f"/futures_trades/{port['id']}?search=ZZZNOTASYMBOL")
    assert r.status_code == 200 and r.json()["total"] == 0


@pytest.mark.smoke
def test_engine_logs(api):
    port = _first_portfolio(api)
    if not port:
        pytest.skip("no portfolios")
    r = api.get(f"/engine_logs/{port['id']}")
    assert r.status_code == 200
    logs = r.json()
    assert len(logs) <= 20
    for log in logs:
        assert log["portfolio_id"] == port["id"] and log["logs_json"]


@pytest.mark.smoke
def test_market_prices_shape(api):
    r = api.get("/market/prices", timeout=60)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "success"
    for p in body["data"]:
        assert {"symbol", "price", "change"} <= p.keys()
        assert p["price"] > 0


@pytest.mark.external
def test_market_prices_live_data(api):
    """Binance must be reachable from the backend, otherwise the dashboard ticker is empty."""
    data = api.get("/market/prices", timeout=60).json()["data"]
    assert len(data) >= 10, "backend returned no live prices (Binance unreachable / blocked region?)"
    assert any(p["symbol"] == "BTCUSDT" for p in data)
