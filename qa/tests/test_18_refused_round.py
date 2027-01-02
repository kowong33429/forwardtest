"""2 Jan 2027: Binance told the server to pause for 48 minutes, the 03:00 round failed for every portfolio and nobody ran it again. Now it is run once the pause is over."""
import json
import time
from datetime import timedelta

import pytest
from test_09_binance_prices import db  # noqa: F401
from test_17_memory_missed_round import ROUND, start  # noqa: F401

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
SAID = "ERROR: Binance rate limit (paused by Binance): 2854 s pause needed"


@pytest.fixture
def again(db, start, monkeypatch):
    main = start.main
    monkeypatch.setattr(main.market, "_blocked_until", [0.0])

    def log(p, minutes, text=SAID):
        db.add(db.D.EngineLog(portfolio_id=p.id, timestamp=ROUND + timedelta(minutes=minutes), logs_json=json.dumps({"SYSTEM": {"decision_logic": text, "status": "error"}})))
        db.commit()

    def go(minutes):
        ran = start(200)                              # empties the list of what ran; too late to run anything itself
        monkeypatch.setattr(main.database, "get_bkk_time", lambda: ROUND + timedelta(minutes=minutes))
        seen = []
        monkeypatch.setattr(main.engine, "tick_engine", lambda portfolio_id: seen.append(portfolio_id))
        main.run_refused_round()
        return ran + seen
    go.log, go.main, go.port = log, main, start.port
    return go


def test_the_message_is_the_one_the_engine_writes(backend_modules):
    import main
    from trading import market
    with pytest.raises(market.RateLimited) as e:
        market._pause(2854, 0, "paused by Binance", True)
    assert f"ERROR: {e.value}".startswith(main.REFUSED)


def test_runs_again_when_the_pause_is_over(again):
    a, b = again.port(), again.port()
    again.log(a, 1)
    again.log(b, 1, "[RISK] equity $1")
    again.main.market._blocked_until[0] = time.time() + 600
    assert again(30) == [], "Binance still says wait"
    again.main.market._blocked_until[0] = time.time() - 1
    assert again(50) == [a.id], "only the portfolio that was refused"
    again.log(a, 51, "[RISK] equity $1")
    assert again(55) == [], "done now"


def test_other_errors_and_missing_logs_are_left_alone(again):
    a, b = again.port(), again.port()
    again.log(a, 1, "ERROR: something else")
    assert again(10) == [], "b has no log yet: its normal round may be about to start"
    assert b.id


def test_twice_at_most_and_not_when_late(again):
    a = again.port()
    again.log(a, 1)
    assert again(61) == [], "prices have moved on: the next round does it"
    assert again(10) == [a.id]
    again.log(a, 11)
    assert again(20) == [a.id]
    again.log(a, 21)
    assert again(30) == []


def test_a_server_that_starts_after_a_refused_round_runs_it_too(again, start):
    a = again.port()
    again.log(a, 1)
    assert start(8) == [a.id]
