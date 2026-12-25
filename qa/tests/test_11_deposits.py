"""Deposits / withdrawals size NEW trades at once, leave open trades alone, and are counted exactly once (fake Binance)."""
import pandas as pd
import pytest
from test_08_real_order_safety import SYM, bot  # noqa: F401  (same fake exchange and bot)

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]
NEW = "OTHUSDT"
W = {SYM: 0.10}          # SMALL v10 doubles it: target = 20% of sizing capital, coin price $10
W2 = {SYM: 0.10, NEW: 0.10}      # a signal on a second coin


def move(bot, usd, i, asset="USDT", wallet=None):
    bot.fx.income.append(dict(symbol="", asset=asset, income=str(usd), tranId=i, time=int(pd.Timestamp.utcnow().timestamp() * 1000) + 1000))
    bot.fx.margin_balance += usd if wallet is None else wallet


@pytest.fixture
def b(bot):
    bot.fx.margin_balance = 300.0
    bot.fx.px[NEW] = 10.0
    bot.tick(0, W=W)
    assert bot.qty() == pytest.approx(6.0, abs=0.01)
    return bot


def cap(bot):
    return bot.state("v15")["cap"], bot.state("v15")["mcap"]


def new(bot):
    return round(sum(l.amount for l in bot.rows(NEW)), 6)


def initial(bot):
    from database import Portfolio, SessionLocal
    d = SessionLocal()
    v = d.get(Portfolio, bot.pid).initial_balance
    d.close()
    return v


def test_deposit_sizes_new_trades_only_and_is_counted_once(b):
    move(b, 600, 1)
    b.tick(1, W=W)
    assert b.qty() == pytest.approx(6.0, abs=0.01) and initial(b) == 900 and len(b.fx.orders) == 1, "an open trade was touched"
    b.tick(2, W=W2)
    assert b.qty() == pytest.approx(6.0, abs=0.01) and new(b) == pytest.approx(18.0, abs=0.05)
    bal, c, n = b.balance(), cap(b), len(b.fx.orders)
    for i in (3, 4, 5):
        b.tick(i, W=W2)
    assert b.balance() == bal and cap(b) == c and len(b.fx.orders) == n
    move(b, 100, 2)
    b.tick(6, W=W2)
    assert b.balance() == pytest.approx(bal + 100, abs=0.2) and initial(b) == 1000 and len(b.fx.orders) == n


def test_open_trade_stays_the_same_over_the_monday_reset(b):
    move(b, 600, 1)
    b.tick(1, W=W); b.tick(36, W=W); b.tick(78, W=W)      # bar 36 and 78 = the next two Mondays
    assert b.qty() == pytest.approx(6.0, abs=0.01) and len(b.fx.orders) == 1


def test_open_trade_still_follows_its_own_signal(b):
    move(b, 600, 1)
    b.tick(1, W=W)
    b.tick(2, W={SYM: 0.05})
    assert b.qty() == pytest.approx(3.0, abs=0.02), "signal halved: the old trade must halve"
    b.tick(3, W={})
    assert b.qty() == 0
    b.tick(4, W=W)
    assert b.qty() == pytest.approx(18.0, abs=0.1), "a fresh trade in the same coin uses the new money"


def test_open_trade_is_still_trimmed_after_a_jump(b):
    move(b, 600, 1)
    b.tick(1, W=W)
    b.fx.px[SYM] = 20.0
    b.tick(2, W=W)
    assert b.qty() == pytest.approx(3.0, abs=0.05), "same trim at the same price as without the deposit"


def test_transfers_before_the_feature_started_are_ignored(bot):
    ms = int(pd.Timestamp.utcnow().timestamp() * 1000)
    bot.fx.income = [dict(symbol="", asset="USDT", income="300", tranId=9, time=ms - 86400_000)]
    bot.fx.margin_balance = 300.0
    for i in (0, 1, 2):
        bot.tick(i, W=W)
    assert bot.balance() == pytest.approx(300, abs=0.1) and initial(bot) == 300


def test_brake_does_not_see_a_deposit_as_profit(b):
    from algorithms import v15_core as V
    from database import Portfolio, SessionLocal
    d = SessionLocal(); d.get(Portfolio, b.pid).balance_usd -= 120; d.commit(); d.close()      # -40% this month: brake is on (half size)
    b.fx.margin_balance = 180.0
    b.tick(1, W=W)
    assert "multiplier 0.50" in " ".join(map(str, b.logs))
    n = len(b.logs)
    move(b, 820, 1)
    b.tick(2, W=W)
    line = [x for x in map(str, b.logs[n:]) if "[RISK]" in x][0]
    assert "multiplier 0.50" in line and "-40." in line, line


def test_withdrawal_keeps_open_trades_and_shrinks_new_ones(b):
    move(b, -150, 1)
    b.tick(1, W=W2)
    assert b.qty() == pytest.approx(6.0, abs=0.01) and new(b) == pytest.approx(3.0, abs=0.05) and b.balance() == pytest.approx(150, abs=0.2)
    assert not any("liquidation risk" in str(x) for x in b.logs[-20:])
    move(b, -130, 2)
    b.tick(2, W=W2)
    assert b.qty() == pytest.approx(6.0, abs=0.01) and any("liquidation risk" in str(x) for x in b.logs)


def test_money_not_on_binance_is_held_back_then_counted(b):
    move(b, 600, 1, wallet=0)
    b.tick(1, W=W)
    assert b.balance() == pytest.approx(300, abs=0.1) and any("NOT counted" in str(x) for x in b.logs)
    b.fx.margin_balance = 900.0
    b.tick(2, W=W)
    assert b.balance() == pytest.approx(900, abs=0.2)


def test_withdrawing_more_than_the_bot_has_is_not_booked(b):
    b.fx.margin_balance = 5000.0
    move(b, -1000, 1)
    b.tick(1, W=W)
    assert b.balance() == pytest.approx(300, abs=0.1) and b.qty() == pytest.approx(6.0, abs=0.01)


def test_lost_connection_then_counted_once(b):
    move(b, 600, 1)
    b.fx.lose = lambda m, path, p: "before" if p.get("incomeType") == "TRANSFER" else None
    b.tick(1, W=W)
    assert b.balance() == pytest.approx(300, abs=0.1) and b.qty() == pytest.approx(6.0, abs=0.01)      # trading goes on as before
    b.fx.lose = None
    b.tick(2, W=W); b.tick(3, W=W)
    assert b.balance() == pytest.approx(900, abs=0.2)


def test_crash_after_booking_never_counts_twice(b):
    move(b, 600, 1)
    orig = b.V.Book.set_target

    def boom(*a, **k):
        raise RuntimeError("server down")
    b.V.Book.set_target = boom
    try:
        b.tick(1, W=W); b.tick(1, W=W)
    finally:
        b.V.Book.set_target = orig
    assert b.balance() == pytest.approx(900, abs=0.2) and cap(b)[0] == pytest.approx(900, abs=0.5)
    b.tick(2, W=W2)
    assert b.qty() == pytest.approx(6.0, abs=0.01) and new(b) == pytest.approx(18.0, abs=0.05) and b.balance() == pytest.approx(900, abs=0.3)


def test_other_assets_are_ignored(b):
    move(b, 1, 1, asset="BNB")
    b.tick(1, W=W)
    assert b.balance() == pytest.approx(300, abs=0.1)


def test_pyramid_into_an_old_short_uses_the_old_size(bot, monkeypatch):
    bot.fx.margin_balance = 300.0
    bot.tick(0, news=True); bot.tick(1)
    q = bot.qty()
    move(bot, 700, 1)
    real = type(bot).snap
    monkeypatch.setattr(type(bot), "snap", lambda self, bar, **k: (lambda s: (s["sig"]["pyramid"].append(SYM), s)[1])(real(self, bar, **k)))
    bot.tick(2)
    assert 0 < bot.qty() - q <= 0.24 * 0.5 * 100 / 10 * 1.05
    bot.ok()


def test_open_short_and_its_stop_are_left_alone(bot):
    bot.fx.margin_balance = 300.0
    bot.tick(0, news=True); bot.tick(1)
    q, s = bot.qty(), [(a["qty"], a["trigger"]) for a in bot.fx.stops()]
    move(bot, 700, 1)
    bot.tick(2)
    assert bot.qty() == q and [(a["qty"], a["trigger"]) for a in bot.fx.stops()] == s
    bot.ok()
