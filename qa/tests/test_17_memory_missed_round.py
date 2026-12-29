"""29 Dec 2026: the server ran out of memory in the 07:00 round and the round was lost. Same signals with less memory, and a cut-off round is run again."""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from test_09_binance_prices import db  # noqa: F401

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
ROUND = datetime(2026, 12, 29, 7, 0)                  # Thai time = 00:00 UTC


def _old_pump_scores(V, P, onb):
    c, h, l, q = P["close"], P["high"], P["low"], P["qvol"]
    lr = np.log(c).diff()
    age_days = V._age_from_onboard(c.index, c.columns, onb) / 6
    liq30 = np.log1p(q.rolling(180, min_periods=60).mean())
    F = dict(vol30=lr.rolling(180, min_periods=60).std(), age_days=age_days,
             range_squeeze=(h.rolling(42).max() / l.rolling(42).min()) / (h.rolling(360).max() / l.rolling(360).min()),
             from_high90=c / h.rolling(540, min_periods=120).max() - 1,
             avg_trade=np.log((q / P["trades"].replace(0, np.nan)).rolling(42).mean()))
    F = {k: v.astype("float32") for k, v in F.items()}
    ok = (q.rolling(42).mean() > 1e6 / 6) & (F["age_days"] >= 30) & liq30.notna()
    days = c.index[c.index.hour == 0]
    r = lambda f, sgn: sgn * F[f].loc[days].where(ok.loc[days]).rank(axis=1, pct=True)
    return r("vol30", 1) + r("age_days", -1) + r("range_squeeze", -1) + r("from_high90", -1) + r("avg_trade", -1)


def test_pump_scores_unchanged(backend_modules):
    from algorithms import v15_core as V
    g = np.random.default_rng(1)
    ix, cols = pd.date_range("2026-01-01", periods=900, freq="4h"), [f"C{i}USDT" for i in range(40)]
    c = pd.DataFrame(np.exp(np.cumsum(g.normal(0, .02, (900, 40)), axis=0)), ix, cols)
    P = dict(close=c, high=c * 1.01, low=c * .99, qvol=c * 0 + g.uniform(5e4, 2e6, (900, 40)), trades=c * 0 + g.integers(0, 900, (900, 40)))
    P = {k: v.mask(np.arange(900)[:, None] < np.arange(40) * 15).astype("float32") for k, v in P.items()}      # listed one after another
    onb = {s: ix[i * 15] for i, s in enumerate(cols)}
    new = V.pump_scores(P, onb)
    assert new.notna().any().sum() > 20
    pd.testing.assert_frame_equal(new, _old_pump_scores(V, P, onb), check_exact=True)


@pytest.fixture
def start(db, monkeypatch):
    """start(minutes after 07:00) = what a server that starts then does. Returns the portfolios it ran."""
    import main
    from trading import state
    D, ran = db.D, []
    others = [(o, o.is_paused) for o in db.query(D.Portfolio).filter(D.Portfolio.is_deleted == 0).all()]
    for o, _ in others:
        o.is_paused = 1
    state.put(db, "catch_up", {})
    monkeypatch.setattr(main.engine, "tick_engine", lambda portfolio_id: ran.append(portfolio_id))

    def go(minutes):
        ran.clear()
        monkeypatch.setattr(main.database, "get_bkk_time", lambda: ROUND + timedelta(minutes=minutes))
        main.run_missed_round()
        return list(ran)
    go.port = lambda **k: db.port("crypto", created_at=ROUND - timedelta(days=5), **k)
    go.main = main
    yield go
    for o, v in others:
        o.is_paused = v
    state.put(db, "catch_up", {})


def _log(db, p, minutes):
    db.add(db.D.EngineLog(portfolio_id=p.id, timestamp=ROUND + timedelta(minutes=minutes), logs_json="{}"))
    db.commit()


def test_only_unfinished_portfolios_run_again(db, start):
    a, b, paused = start.port(), start.port(), start.port()
    paused.is_paused = 1
    db.commit()
    db.port("crypto", created_at=ROUND + timedelta(minutes=5))      # made after the round began: it has missed nothing
    for p in (a, b):
        _log(db, p, -235)                                           # the 03:00 round
    assert start(8) == [a.id, b.id]
    _log(db, a, 9)
    assert start(12) == [b.id]
    _log(db, b, 13)
    assert start(15) == []


def test_not_when_late_and_not_for_ever(db, start):
    p = start.port()
    assert start(61) == [], "too late: wait for the next round"
    assert start(8) == [p.id] and start(20) == [p.id]
    assert start(30) == [], "two tries per round, a round that kills the server is not repeated without end"
    assert start(4 * 60 + 8) == [p.id], "the next round counts from zero"


def test_not_beside_a_running_round(db, start):
    start.port()
    with start.main._ROUND:
        assert start(8) == []
        start.main.run_crypto_ticks()
    assert not start.main._ROUND.locked()
