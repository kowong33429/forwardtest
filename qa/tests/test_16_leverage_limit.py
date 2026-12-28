"""Binance refuses an order with -2027 (position limit at the coin's leverage): lower the leverage step by step and send the same size until it is taken.
Real-money mode against the fake Binance."""
import pytest
from test_08_real_order_safety import SYM, bot  # noqa: F401
from test_14_mix_50_50 import LONG, b, exchange_ok, lots, usd  # noqa: F401
from test_15_legs import UP, g, side  # noqa: F401

pytestmark = [pytest.mark.pre_only, pytest.mark.engine]


@pytest.fixture
def cap(g):
    """caps[coin] = {leverage: most USDT allowed}; a leverage that is not in the dict is refused, like Binance does."""
    from database import AlgoState, SessionLocal
    from trading import state
    d = SessionLocal(); d.query(AlgoState).filter(AlgoState.key == "binance_symbol_setup").delete(); d.commit(); d.close()
    fx, g.caps, g.lev, g.sent, g.lev_calls = g.fx, {}, {}, [], []
    g.free, fx.margin_balance = 300, 300
    plain = fx.handle

    def handle(method, path, p):
        c = g.caps.get(p.get("symbol"))
        if path.endswith("/leverage"):
            g.lev_calls.append((p["symbol"], p["leverage"]))
            if c is not None and p["leverage"] not in c:
                raise g.bf.BinanceError(-4028, "Leverage is not valid")
            g.lev[p["symbol"]] = p["leverage"]
            return {"leverage": p["leverage"], "maxNotionalValue": str(c[p["leverage"]]) if c else "INF"}
        if path.endswith("/order") and method == "POST":
            g.sent.append((p["symbol"], p["newClientOrderId"], float(p["quantity"])))
            opening = (p["side"] == "BUY") == (p["positionSide"] == "LONG")
            if c and opening:
                px = float(p.get("price", 0)) or fx.px[p["symbol"]]
                held = sum(q for (s, _), q in fx.pos.items() if s == p["symbol"]) * fx.px[p["symbol"]]
                if held + float(p["quantity"]) * px > c.get(g.lev[p["symbol"]], 0):
                    raise g.bf.BinanceError(-2027, "Exceeded the maximum allowable position at current leverage.")
        r = plain(method, path, p)
        return dict(r, availableBalance=str(g.free)) if path.endswith("/account") else r
    fx.handle = handle

    def setup():
        d = SessionLocal(); v = state.get(d, "binance_symbol_setup", default={}); d.close()
        return v
    g.setup = setup
    g.orders_of = lambda s: [x for x in g.sent if x[0] == s]
    return g


def test_refused_leg_opens_at_lower_leverage_with_the_same_size(cap):
    g = cap
    g.caps[UP] = {10: 0, 5: 5000, 4: 9000}
    g.legs = {UP: 0.10}
    g.tick(0)
    one, two = g.orders_of(UP)
    assert one[2] == two[2] and one[1] != two[1], "same size, new order id"
    assert side(g, "LONG") == 30 and g.lev[UP] == 5 and g.setup()[UP] == 5, g.logs
    exchange_ok(g)
    n = len(g.lev_calls); g.tick(1)
    assert len(g.lev_calls) == n and len(g.orders_of(UP)) == 2, "nothing more to do in the next round"


def test_the_position_already_held_counts(cap):
    """BULLA on 28 Dec 2026: V10 long open since weeks, then the limit falls and the leg's short is refused."""
    g = cap
    g.tick(0, W={LONG: 0.10})
    assert usd(g, "overlay") == pytest.approx(30, abs=0.2)
    before = [(l.id, l.amount, l.avg_entry_price) for l in lots(g, "overlay")]
    g.caps[LONG] = {10: 0, 5: 40, 3: 5000}      # 5x is not enough for 30 + 24
    g.legs = {LONG: -0.08}
    g.tick(1, W={LONG: 0.10})
    assert side(g, "SHORT") == 24 and g.setup()[LONG] == 3, g.logs
    assert [(l.id, l.amount, l.avg_entry_price) for l in lots(g, "overlay")] == before, "the open trade is untouched"
    exchange_ok(g)


def test_no_leverage_helps_sends_no_second_order(cap):
    g = cap
    g.caps[UP] = {10: 0, 5: 1, 2: 2}
    g.legs = {UP: 0.10}
    g.tick(0)
    assert len(g.orders_of(UP)) == 1 and not lots(g, "legs") and not g.state("intents")
    assert any("no lower leverage helps" in x for x in g.logs)


def test_refused_at_every_leverage_stops_at_1x(cap):
    g = cap
    g.fx.refuse = lambda m, p, q: -2027 if m == "POST" and p.endswith("/order") and q["symbol"] == UP else None
    calls = []
    real = g.bf._request
    g.bf._request = lambda m, p, q=None, signed=True: (calls.append(q) if m == "POST" and p.endswith("/order") else None, real(m, p, q, signed))[1]
    try:
        g.legs = {UP: 0.10}
        g.tick(0)
        assert len(calls) == 10 and g.lev[UP] == 1 and not lots(g, "legs") and not g.state("intents"), g.logs
        assert len({c["newClientOrderId"] for c in calls}) == 10 and len({c["quantity"] for c in calls}) == 1
        g.tick(1)
        assert len(calls) == 11, "already at 1x: one try per round"
    finally:
        g.bf._request = real


@pytest.mark.parametrize("code", [-2019, -1111, -4164])
def test_other_refusals_change_nothing(cap, code):
    g = cap
    g.tick(0, W={LONG: 0.10}); n = len(g.lev_calls)
    g.fx.refuse = lambda m, p, q: code if m == "POST" and p.endswith("/order") else None
    g.legs = {LONG: 0.10}
    g.tick(1, W={LONG: 0.10})
    assert len(g.lev_calls) == n and not lots(g, "legs")


@pytest.mark.parametrize("how", ["before", "after"])
def test_lost_answer_of_the_second_order_is_never_sent_again(cap, how):
    g = cap
    g.caps[UP] = {10: 0, 5: 5000}
    g.legs = {UP: 0.10}
    g.fx.lose = lambda m, p, q: how if m == "POST" and p.endswith("/order") and q["symbol"] == UP and g.lev.get(UP) == 5 else None
    g.tick(0)
    g.fx.lose = None
    g.guard(); g.tick(1); g.guard()
    assert side(g, "LONG") == 30 and not g.state("intents"), g.logs
    assert sum(o["symbol"] == UP for o in g.fx.orders.values()) == 1
    exchange_ok(g)


def test_lost_answer_of_the_leverage_change(cap):
    g = cap
    g.caps[UP] = {10: 0, 5: 5000}
    g.legs = {UP: 0.10}
    g.fx.lose = lambda m, p, q: "before" if p.endswith("/leverage") and q["leverage"] < 10 else None
    g.tick(0)
    assert len(g.orders_of(UP)) == 1 and not lots(g, "legs")
    g.fx.lose = None
    g.tick(1)
    assert side(g, "LONG") == 30, "the next round tries again"
    exchange_ok(g)


def test_limit_entry_of_a_news_short(cap):
    g = cap
    g.caps[SYM] = {10: 0, 5: 50000}
    g.tick(0, news=True)
    p = g.state("v15")["pending"]
    a, c = g.orders_of(SYM)
    assert a[2] == c[2] and len(p) == 1 and p[0]["cid"] == c[1] and p[0].get("order_id"), g.logs
    g.fx.fill(g.fx.limit()); g.guard()
    assert len(g.rows()) == 1 and g.setup()[SYM] == 5
    g.ok()


def test_limit_entry_that_never_fits_is_dropped(cap):
    g = cap
    g.caps[SYM] = {10: 0}
    g.tick(0, news=True)
    assert not g.state("v15")["pending"] and len(g.orders_of(SYM)) == 1


@pytest.mark.parametrize("works", [7, 1])
def test_keeps_going_down_when_binance_still_refuses(cap, works):
    """The limit Binance reports can look large enough while the order is still refused."""
    g = cap
    g.fx.refuse = lambda m, p, q: -2027 if m == "POST" and p.endswith("/order") and g.lev.get(q["symbol"]) != works else None
    g.legs = {UP: 0.10}
    g.tick(0, news=True)
    assert side(g, "LONG") == 30 and g.lev[UP] == works and g.setup()[SYM] == works, g.logs
    assert len(g.state("v15")["pending"]) == 1 and sum(o["type"] == "LIMIT" for o in g.fx.orders.values()) == 1
    assert sum(o["symbol"] == UP for o in g.fx.orders.values()) == 1
    exchange_ok(g)


def test_legs_keep_margin_free_for_news_shorts(cap):
    """Free 190, kept 150: a $30 leg may lock at most 40 -> any leverage. Free 160: at most 10 -> not under 3x. Free 150: none."""
    g = cap
    g.caps[UP] = {10: 0, 2: 5000, 1: 9000}
    g.legs, g.free = {UP: 0.10}, 160
    g.tick(0)
    assert not lots(g, "legs") and len(g.orders_of(UP)) == 1 and any("kept for news shorts" in x for x in g.logs), g.logs
    assert not [x for x in g.lev_calls if x[0] == UP and x[1] < 3]
    g.free = 150; n = len(g.lev_calls); g.tick(1)
    assert not lots(g, "legs") and len(g.lev_calls) == n and any("NOT OPENED legs LONG" in x and "position limit" in x for x in g.logs)
    g.free = 190; g.tick(2)
    assert side(g, "LONG") == 30 and g.setup()[UP] == 2, g.logs
    exchange_ok(g)


def test_overlay_waits_but_a_news_short_uses_the_kept_margin(cap):
    g = cap
    g.free = 120
    g.caps[LONG], g.caps[SYM] = {10: 0, 1: 5000}, {10: 0, 1: 50000}
    g.tick(0, W={LONG: 0.10}, news=True)
    assert not lots(g, "overlay") and len(g.state("v15")["pending"]) == 1 and g.setup()[SYM] == 1, g.logs


def test_free_margin_unknown_leaves_leverage_alone(cap):
    g = cap
    g.caps[UP] = {10: 0, 5: 5000}
    g.legs = {UP: 0.10}
    g.fx.lose = lambda m, p, q: "before" if p.endswith("/account") else None
    g.tick(0)
    assert not lots(g, "legs") and [x for x in g.lev_calls if x[0] == UP] == [(UP, 10)]


def test_every_order_not_opened_says_why(cap):
    g = cap
    g.legs = {UP: 0.10, "ETHUSDT": 0.05}
    g.fx.refuse = lambda m, p, q: -2019 if m == "POST" and p.endswith("/order") else None
    g.tick(0, news=True)
    t = chr(10).join(g.logs)
    assert f"NOT OPENED legs LONG {UP} $30.00: not enough free margin" in t and f"SHORT {SYM}" in t, t
    assert "below Binance's minimum order: ETHUSDT $15.00 (needs $21.00)" in t, t


def test_closing_never_touches_leverage(cap):
    g = cap
    g.legs = {UP: 0.10}
    g.tick(0); n = len(g.lev_calls)
    g.caps[UP] = {5: 1}
    g.legs = {}
    g.tick(1)
    assert not lots(g, "legs") and len(g.lev_calls) == n
    exchange_ok(g)
