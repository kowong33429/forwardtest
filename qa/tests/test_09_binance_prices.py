"""Dashboard prices of Binance futures lots, Binance rate limits, 4h kline top-up and the missed-round check (no network)."""
from datetime import timedelta

import pandas as pd
import pytest
import requests

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
CUT = pd.Timestamp("2026-12-01 08:00")


class Resp:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def mk(backend_modules, monkeypatch):
    from trading import market
    clock = {"t": 1_000_000.0, "slept": []}

    def sleep(s):
        clock["slept"].append(s)
        clock["t"] += s
    monkeypatch.setattr(market.time, "time", lambda: clock["t"])
    monkeypatch.setattr(market.time, "sleep", sleep)
    monkeypatch.setattr(market, "_blocked_until", [0.0])
    monkeypatch.setattr(market, "_used_weight", [0])
    monkeypatch.setattr(market, "_marks", {"t": 0.0, "tried": 0.0, "px": {}, "error": None})
    market.clock = clock
    yield market
    del market.clock


@pytest.fixture
def db(backend_modules):
    D = backend_modules["database"]
    s = D.SessionLocal()
    made = []

    def port(algo_type, lots=(), **kw):
        p = D.Portfolio(algorithm_name=f"QA-AUTO-px-{len(made)}", file_name="small_v10.py", algo_type=algo_type, trading_type="future",
                        execution_type="paper", balance_usd=300.0, initial_balance=300.0, is_paused=0, **kw)
        s.add(p)
        s.commit()
        made.append(p)
        for sym in lots:
            s.add(D.FuturesPosition(portfolio_id=p.id, symbol=sym, direction="SHORT", amount=1, avg_entry_price=1))
        s.commit()
        return p
    s.port, s.D = port, D
    yield s
    for p in made:
        s.query(D.FuturesPosition).filter(D.FuturesPosition.portfolio_id == p.id).delete()
        s.query(D.EngineLog).filter(D.EngineLog.portfolio_id == p.id).delete()
        p.is_deleted = 1
    s.commit()
    s.close()


def test_crypto_lots_use_futures_price_and_never_mt5(db, mk, monkeypatch):
    import main
    from algorithms import data_fetcher as F
    db.port("crypto", ["ZZNEWUSDT", "ZZGONEUSDT"])
    db.port("forex", ["ZZXAU"])
    asked = []

    def get(url, params=None, **kw):
        asked.append((url, (params or {}).get("symbol")))
        if url.endswith("/fapi/v1/premiumIndex"):
            return Resp([{"symbol": "ZZNEWUSDT", "markPrice": "2.5"}, {"symbol": "OTHERUSDT", "markPrice": "9"}])
        assert url.endswith("/symbol"), url
        return Resp({"ask": 11.0, "bid": 9.0})
    monkeypatch.setattr(requests, "get", get)
    # a spot coin with the same name must not be used for the futures lot
    monkeypatch.setattr(F, "_get_usdt_ranking", lambda: (["BTCUSDT"], frozenset(["BTCUSDT", "ZZNEWUSDT"])))
    monkeypatch.setattr(F, "safe_binance_request", lambda e: [{"symbol": "BTCUSDT", "lastPrice": "5", "priceChangePercent": "1"}])
    r = main.get_prices(db)
    assert r["futures"]["ZZNEWUSDT"] == 2.5 and r["futures_age"] == 0
    assert "ZZGONEUSDT" not in r["futures"], "an unknown price must be missing, not guessed"
    mt5 = [s for u, s in asked if u.endswith("/symbol")]
    assert "ZZXAU" in mt5 and not [s for s in mt5 if s.endswith("USDT")]
    px = {p["symbol"]: p["price"] for p in r["data"]}
    assert px["ZZXAU"] == 10.0 and "ZZNEWUSDT" not in px


@pytest.mark.parametrize("bad", [Resp({"code": -1003, "msg": "Too many requests"}), Resp({}, 429, {"Retry-After": "600"}), None])
def test_mark_prices_keep_last_known_with_age(mk, monkeypatch, bad):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp([{"symbol": "AUSDT", "markPrice": "3"}]))
    assert mk.mark_prices() == ({"AUSDT": 3.0}, 0.0)
    calls = []

    def broken(*a, **k):
        calls.append(1)
        if bad is None:
            raise requests.ConnectionError("down")
        return bad
    monkeypatch.setattr(requests, "get", broken)
    mk.clock["t"] += 100
    for _ in range(5):
        assert mk.mark_prices() == ({"AUSDT": 3.0}, 100.0)
    assert mk.marks_error()
    assert len(calls) == 1 and sum(mk.clock["slept"]) == 0, "a web request must not hammer Binance or sleep"


def test_rate_limit_wait_is_kept_and_capped(mk, monkeypatch):
    replies = [Resp({}, 429, {"Retry-After": "30"}), Resp({"ok": 1})]
    monkeypatch.setattr(requests, "get", lambda *a, **k: replies.pop(0))
    assert mk._get("/x") == {"ok": 1}
    assert 29 <= sum(mk.clock["slept"]) <= 31
    mk.clock["slept"].clear()
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({}, 418, {"Retry-After": "86400"}))
    with pytest.raises(mk.RateLimited):
        mk._get("/x")
    assert sum(mk.clock["slept"]) <= mk.MAX_WAIT


def _bars(start, end):
    idx = pd.date_range(start, end, freq="4h")
    return pd.DataFrame({c: 1.0 for c in ["open", "high", "low", "close", "qvol", "trades", "taker_buy_quote"]}, index=idx)


@pytest.mark.parametrize("listed", ["2026-01-01", "2026-11-25"])
def test_klines_top_up_only_missing_bars(mk, monkeypatch, listed):
    """Same bars as a full reload, but small requests; a young coin must not be reloaded in full every round."""
    asked = []
    clock = {"now": CUT}
    monkeypatch.setattr(mk, "now", lambda: clock["now"])

    def fetch(self, sym, start_ms=None, limit=1500):
        asked.append(limit)
        b = _bars(listed, clock["now"].floor("4h"))   # the last one is still in progress
        b["close"] = range(len(b))
        return b[b.index >= pd.to_datetime(start_ms, unit="ms")].iloc[:limit]
    monkeypatch.setattr(mk.KlineStore, "_fetch", fetch)
    st = mk.KlineStore()
    st.ensure("AUSDT", bars=1000)
    assert asked == [1500]
    for hours in (4, 4, 16):
        clock["now"] += pd.Timedelta(hours=hours)
        got = st.ensure("AUSDT", bars=1000)
        assert asked[-1] == hours // 4 + 2
        full = mk.KlineStore().ensure("AUSDT", bars=1000)
        assert got.index[-1] == clock["now"] - mk.BAR
        pd.testing.assert_frame_equal(got.loc[full.index[0]:], full, check_freq=False)
        asked.append(None)
    n = len(asked)
    st.ensure("AUSDT", bars=1000)
    assert len(asked) == n, "nothing new to load"
    st.ensure("AUSDT", bars=1400)
    assert asked[-1] == 1500, "a longer history must be loaded in full"


@pytest.mark.parametrize("hours,status,code", [(1, "ok", 200), (5, "ok", 503), (1, "error", 503)])
def test_engine_health_reports_missed_rounds(db, hours, status, code):
    import main
    D = db.D
    others = db.query(D.Portfolio).filter(D.Portfolio.is_deleted == 0).all()
    p = db.port("crypto")
    db.add(D.EngineLog(portfolio_id=p.id, timestamp=D.get_bkk_time() - timedelta(hours=hours),
                       logs_json='{"SYSTEM": {"decision_logic": "x", "status": "%s"}}' % status))
    db.commit()
    was = [(o, o.is_paused) for o in others]
    try:
        for o in others:
            o.is_paused = 1
        db.commit()
        assert main.engine_health(db).status_code == code
        p.is_paused = 1
        db.commit()
        assert main.engine_health(db).status_code == 200
    finally:
        for o, v in was:
            o.is_paused = v
        db.commit()
