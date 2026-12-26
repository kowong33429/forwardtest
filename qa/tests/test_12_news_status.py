"""News status: tells 'cannot be read' from 'nothing qualified', never touches what the bot trades from, and shows it on the web page."""
import json
import re

import pandas as pd
import pytest
import requests

NOW = pd.Timestamp("2026-12-26 14:30")
H = pd.Timedelta(hours=1)
D = pd.Timedelta(days=1)


class Resp:
    def __init__(self, body, code=200):
        self.body, self.status_code, self.headers = body, code, {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def ms(t):
    return str(int(t.value // 10**6))


class Web:
    """Fake exchanges. fail[source] = exception or HTTP code."""
    def __init__(self):
        self.fail, self.calls, self.okx_age = {}, 0, 3 * D
        self.posts = True
        self.upbit = [("AAA", NOW - 9 * H), ("NOPERP", NOW - 2 * D), ("GONE", NOW - 5 * D)]

    def get(self, url, **kw):
        self.calls += 1
        src = next(s for k, s in (("t.me/", "telegram"), ("hnd1", "okx"), ("bom1", "okx2"), ("api.upbit.com", "upbit_api"), ("upbit", "upbit"), ("okx.com", "okx"), ("okx.cab", "okx2"), ("coinbase", "coinbase"), ("kucoin", "kucoin"),
                                  ("bytick", "bybit"), ("binance.com", "binance"), ("bithumb", "bithumb")) if k in url)
        f = self.fail.get(src)
        if isinstance(f, Exception):
            raise f
        if f:
            return Resp({}, f)
        t = NOW - 3 * D
        if "vercel" in url:
            return Resp({"okx": dict(ok=True, pages=56, notices=[dict(t=(NOW - self.okx_age).isoformat() + "Z", title="OKX to list YNG (Young) for spot trading")])})
        if "instruments" in url:
            return Resp({"data": [dict(baseCcy="AAA", quoteCcy="USDT", listTime=ms(t)), dict(baseCcy="NEW", quoteCcy="USDT", listTime=ms(NOW + 5 * H))] + [dict(baseCcy=f"P{i}", quoteCcy="USDT", listTime=ms(t)) for i in range(250)]})
        if src == "telegram" and "upbit_news" in url and self.posts:
            r = Resp(None)
            r.text = "".join(f'<div class="tgme_widget_message_wrap x"><div class="tgme_widget_message_text js">x({b}) KRW 마켓 디지털 자산 추가<br/>x</div><time datetime="{t_.isoformat()}+00:00" class="time">' for b, t_ in self.upbit)
            return r
        if src == "telegram":
            r = Resp(None)
            r.text = '<div class="tgme_widget_message_wrap x"><div class="tgme_widget_message_text js">[거래] 디아(DIA) KRW 마켓<br/>x</div><time datetime="2026-12-23T06:50:01+00:00" class="time">' if self.posts else "<html>"
            return r
        return Resp({
            "upbit": {"data": {"total_pages": 1, "notices": [dict(title=f"x({b}) 디지털 자산 추가", first_listed_at=t_.isoformat() + "+00:00") for b, t_ in self.upbit]}},
            "upbit_api": [dict(market=f"KRW-{i}") for i in range(600)],
            "okx": {"data": [{"totalPage": "1", "details": [dict(title="OKX to list YNG (Young) for spot trading", pTime=ms(NOW - self.okx_age))]}]},
            "coinbase": [dict(id=f"C{i}-USD", base_currency=f"C{i}", quote_currency="USD", status="online") for i in range(150)],
            "kucoin": {"data": {"items": [dict(annTitle="Old Coin (AAA) Gets Listed on KuCoin!", cTime=ms(t))]}},
            "bybit": {"result": {"list": [dict(title="New Listing: AAA/USDT", tags=["Spot Listings"], publishTime=ms(t))]}},
            "binance": {"data": {"catalogs": [{"articles": [dict(title="Binance Will List Old (AAA)", releaseDate=ms(t))]}]}},
            "bithumb": [dict(market=f"KRW-B{i}") for i in range(250)],
        }["okx" if src == "okx2" else src])


@pytest.fixture
def ns(backend_modules, monkeypatch):
    from database import AlgoState, FuturesTrade, Portfolio, SessionLocal
    from trading import market, news, news_status, state
    web = Web()
    monkeypatch.setattr(requests, "get", web.get)
    monkeypatch.setattr(news.time, "sleep", lambda s: None)
    monkeypatch.setattr(market, "now", lambda: NOW)
    monkeypatch.setattr(market, "exchange_info", lambda force=False: {"AAAUSDT": dict(onboard=NOW - 200 * D), "YNGUSDT": dict(onboard=NOW - 4 * D), "HOLDUSDT": dict(onboard=NOW - 200 * D)})
    db = SessionLocal()
    before = {r.id: r.value_json for r in db.query(AlgoState).all()}
    p = Portfolio(algorithm_name="QA-NEWS", file_name="small_v10.py", algo_type="crypto", trading_type="future", execution_type="paper", balance_usd=300, initial_balance=300,
                  created_at=(NOW - 60 * D).to_pydatetime(), is_deleted=0, is_paused=1)
    db.add(p)
    db.commit()
    table = {"upbit": {"AAA": (NOW - 9 * H).isoformat(), "NOPERP": (NOW - 2 * D).isoformat(), "GONE": "old"}, "okx": {"YNG": (NOW - 3 * D).isoformat()}, "coinbase": {f"C{i}": "old" for i in range(150)}}
    state.put(db, news.KEY, table)

    class K:
        pass
    k = K()
    k.db, k.web, k.p, k.table, k.state, k.mod = db, web, p, table, state, news_status

    def run():
        news_status._cache.update(t=0.0, data=None)
        d = news_status.get(db)
        json.dumps(d)
        return d, {s["id"]: s for s in d["sources"]}, {(x["source"], x["base"]): x for x in d["listings"]}
    k.run = run

    def trade(sym, t):
        db.add(FuturesTrade(portfolio_id=p.id, symbol=sym, direction="SHORT", action="OPEN", amount=1, price=1, timestamp=(t + 7 * H).to_pydatetime()))
        db.commit()
    k.trade = trade
    yield k
    news_status._cache.update(t=0.0, data=None)
    db.rollback()
    db.query(FuturesTrade).filter(FuturesTrade.portfolio_id == p.id).delete()
    db.delete(p)
    for r in db.query(AlgoState).filter(AlgoState.portfolio_id.is_(None)).all():
        if r.id in before:
            r.value_json = before[r.id]
        else:
            db.delete(r)
    db.commit()
    db.close()


pre = pytest.mark.pre_only


@pre
def test_all_readable_and_reasons(ns):
    d, s, x = ns.run()
    assert d["status"] == "ok" and all(v["ok"] for v in s.values()) and len(s) == 7, s
    assert x["upbit", "NOPERP"]["code"] == "no_perp"
    assert x["okx", "YNG"]["code"] == "too_young" and x["okx", "YNG"]["days_on_binance"] == 1
    assert x["upbit", "AAA"]["code"] == "no_trade"
    assert ("upbit", "GONE") not in x, "coins known as old are not news"
    assert x["kucoin", "AAA"]["code"] == x["bybit", "AAA"]["code"] == x["binance", "AAA"]["code"] == "n2_ok"


@pre
def test_traded_waiting_and_before_start(ns):
    ns.trade("AAAUSDT", NOW.floor("4h") - 4 * H + pd.Timedelta(minutes=5))       # news 05:30 -> bar 04:00 -> round 08:00
    assert ns.run()[2]["upbit", "AAA"]["code"] == "traded" and ns.run()[2]["upbit", "AAA"]["portfolios"] == ["QA-NEWS"]
    ns.table["upbit"]["HOLD"] = (NOW - H).isoformat()
    ns.state.put(ns.db, "news_first_events", ns.table)
    assert ns.run()[2]["upbit", "HOLD"]["code"] == "waiting"
    ns.p.created_at = (NOW + 7 * H).to_pydatetime()
    ns.db.query(type(ns.p)).filter(type(ns.p).id != ns.p.id, type(ns.p).file_name.in_(("v15.py", "small_v10.py"))).delete()
    ns.db.commit()
    ns.table["upbit"]["HOLD"] = (NOW - 2 * D).isoformat()
    ns.state.put(ns.db, "news_first_events", ns.table)
    assert ns.run()[2]["upbit", "HOLD"]["code"] == "before_start"


@pre
@pytest.mark.parametrize("fail,text", [(403, "blocked"), (requests.Timeout(), "10 s"), (requests.ConnectionError(), "cannot connect"), (500, "HTTP 500")])
def test_unreadable_source_is_a_problem(ns, fail, text):
    assert ns.run()[0]["status"] == "ok"
    ns.web.fail["coinbase"] = fail
    d, s, _ = ns.run()
    d, s, _ = ns.run()
    assert d["status"] == "problem" and not s["coinbase"]["ok"] and text in s["coinbase"]["error"] and s["coinbase"]["fails"] == 2 and s["coinbase"]["last_ok"]
    assert (s["coinbase"]["checks_ok"], s["coinbase"]["checks"]) == (1, 3) and sum(v["ok"] for v in s.values()) == 6
    ns.web.fail.clear()
    assert ns.run()[1]["coinbase"]["fails"] == 0


@pre
def test_upbit_and_okx_fall_back_before_they_are_a_problem(ns):
    ns.web.fail["upbit"] = 403                                               # the notice page, as on the live server
    d, s, _ = ns.run()
    assert d["status"] == "ok" and s["upbit"]["note"] == "read from Telegram" and "Vercel" in s["okx"]["note"]
    ns.web.fail["telegram"] = 403
    ns.web.fail["okx"] = 403
    d, s, _ = ns.run()
    assert d["status"] == "ok" and "market list (600" in s["upbit"]["note"] and "complete list" in s["okx"]["note"], "Mumbai stands in for Tokyo"
    ns.web.fail["okx2"] = ns.web.fail["upbit_api"] = 403
    d, s, _ = ns.run()
    assert d["status"] == "problem" and not s["upbit"]["ok"] and "market list" in s["upbit"]["error"]


@pre
def test_every_reader_of_the_bot_is_shown(ns):
    d = ns.run()[0]
    b = {x["name"]: x for x in d["backups"]}
    assert len(b) == 7 and all(x["ok"] for x in b.values()), b
    assert "complete list" in b["OKX: Vercel Tokyo (main)"]["detail"] and "OKX: Vercel Mumbai (if Tokyo fails)" in b
    assert b["Upbit: Telegram (main)"]["detail"] == "3 posts, newest 26 Dec 05:30 UTC"
    ns.web.fail["okx"] = 403                                                 # Tokyo down: shown, but Mumbai stands in
    d = ns.run()[0]
    assert d["status"] == "ok" and [x["ok"] for x in d["backups"] if "Vercel" in x["name"]] == [False, True]
    ns.web.fail.clear()
    ns.web.posts = False
    assert "no post was recognised" in ns.run()[0]["backups"][0]["detail"]


@pre
def test_answers_but_with_an_old_list_is_a_problem(ns):
    assert ns.run()[1]["okx"]["quiet_days"] is None
    ns.table["okx"] = {"YNG": (NOW - 169 * D).isoformat()}
    ns.state.put(ns.db, "news_first_events", ns.table)
    ns.web.okx_age = 169 * D
    d, s, _ = ns.run()
    assert s["okx"]["ok"] and s["okx"]["quiet_days"] == 169 and d["status"] == "problem"


@pre
def test_source_not_used_by_the_bot_is_no_problem(ns):
    ns.web.fail["bybit"] = 403
    d, s, _ = ns.run()
    assert d["status"] == "ok" and not s["bybit"]["ok"]


@pre
def test_with_50_50_all_seven_sources_are_traded(ns):
    from database import Portfolio
    from trading import n2_sources
    assert [v["used"] for v in ns.run()[1].values()].count(True) == 3
    m = Portfolio(algorithm_name="QA-MIX", file_name="mix_50_50.py", algo_type="crypto", trading_type="future", execution_type="paper", balance_usd=300, initial_balance=300,
                  created_at=(NOW - 60 * D).to_pydatetime(), is_deleted=0, is_paused=0)
    ns.db.add(m)
    ns.db.commit()
    try:
        ns.state.put(ns.db, n2_sources.KEY, {"kucoin": {"AAA": (NOW - 3 * D).isoformat()}, "bybit": {}, "binance": {"AAA": "old"}, "bithumb": {}})
        d, s, x = ns.run()
        assert all(v["used"] for v in s.values()) and x["kucoin", "AAA"]["code"] == "before_start", "news from before 50 + 50 started is not a missed trade"
        assert s["bybit"]["missed"] == ["AAA"] and d["status"] == "problem"
        ns.web.fail["bybit"] = 403
        assert ns.run()[0]["status"] == "problem", "a source that is traded must be readable"
    finally:
        ns.db.delete(m)
        ns.db.commit()


@pre
def test_news_the_bot_did_not_write_down(ns):
    ns.web.upbit.append(("HOLD", NOW - 30 * H))
    d, s, x = ns.run()
    assert d["status"] == "problem" and s["upbit"]["missed"] == ["HOLD"] and x["upbit", "HOLD"]["code"] == "missed"
    ns.web.upbit[-1] = ("HOLD", NOW - H)                                        # bar in progress: the bot has not had its round yet
    d, s, x = ns.run()
    assert d["status"] == "ok" and s["upbit"]["missed"] == [] and x["upbit", "HOLD"]["code"] == "waiting"


@pre
def test_never_changes_the_table_the_bot_trades_from_and_reuses_results(ns):
    ns.web.upbit.append(("HOLD", NOW - 30 * H))
    ns.run()
    assert ns.state.get(ns.db, "news_first_events") == ns.table
    n = ns.web.calls
    for _ in range(5):
        ns.mod.get(ns.db)
    assert ns.web.calls == n


@pre
def test_same_conditions_as_the_bot(ns):
    """explain() must agree with v15_core.snapshot for every source and age."""
    from algorithms import v15_core as v
    perps = ns.mod.market.exchange_info()
    for src in ("upbit", "okx", "coinbase"):
        for days in range(0, 6):
            t = NOW - 60 * H
            pp = {"ZUSDT": dict(onboard=t - days * D)}
            bot = v.match_perp("Z", pp) is not None and (t - pp["ZUSDT"]["onboard"]).days >= v.NEWS_MIN_AGE[src]
            page = ns.mod.explain(ns.db, src, "Z", t, NOW, pp, NOW - 60 * D)[0] == "no_trade"
            assert bot == page, (src, days)
    assert perps


@pytest.mark.smoke
def test_api(api):
    r = api.get("/api/news/status", timeout=90)
    assert r.status_code == 200
    d = r.json()
    assert {s["id"] for s in d["sources"]} == {"upbit", "okx", "coinbase", "kucoin", "bybit", "binance", "bithumb"} and isinstance(d["listings"], list)
    assert api.post("/api/news/check").status_code in (401, 403), "a forced check needs the admin"


@pytest.mark.ui
@pytest.mark.smoke
def test_icons_on_the_trade_page_and_todays_news(page, cfg):
    from playwright.sync_api import expect
    page.goto(cfg.web_url + "/")
    box = page.get_by_role("region", name="แหล่งข่าว")
    expect(box.locator("li[data-source]")).to_have_count(7, timeout=90000)
    expect(box.get_by_text("บอทเปิดไม้จากข่าวของเว็บเหล่านี้")).to_be_visible()
    expect(box.get_by_text(re.compile("^วันนี้(มี|ยัง|บอท)"))).to_be_visible()
    page.get_by_role("link", name=re.compile("ดูข่าววันนี้")).click()
    page.wait_for_url(re.compile(r"/news$"))
    expect(page.get_by_role("heading", name="ข่าว list เหรียญวันนี้")).to_be_visible(timeout=90000)
    expect(page.get_by_role("status")).to_contain_text("วันนี้")
    expect(page.locator("li[data-source]")).to_have_count(7)
    errors = [e for e in page.console_errors if "favicon" not in e]
    assert not errors, errors


@pytest.mark.ui
@pytest.mark.parametrize("region", ["hnd1", "bom1"])
def test_notice_reader_takes_no_input_and_answers_even_when_an_exchange_does_not(cfg, region):
    r = requests.get(f"{cfg.web_url}/api/notices/{region}?url=https://example.com", timeout=40)
    assert r.status_code == 200
    d = r.json()
    assert d["asked"] == region and "example" not in r.text
    for x in (d["okx"], d["upbit"]):
        assert x["ok"] == bool(x["notices"]) and (x["ok"] or x["error"])


def _status(listings, bad=(), quiet=()):
    now = pd.Timestamp.utcnow().tz_localize(None).isoformat() + "Z"
    src = [dict(id=i, name=i.upper(), used=i in ("upbit", "okx", "coinbase"), ok=i not in bad, error="HTTP 403" if i in bad else None, note=None, fails=0, last_ok=None, checks_ok=1, checks=1,
                latest=None, bot_coins=1, missed=[], quiet_days=169 if i in quiet else None) for i in ("upbit", "okx", "coinbase", "kucoin", "bybit", "binance", "bithumb")]
    return dict(status="ok", checked=now, days=21, sources=src, binance_error=None,
                listings=[dict(source=s, source_name=s.upper(), base=b, time=now, code=c, symbol=b + "USDT", days_on_binance=1, portfolios=["P"]) for s, b, c in listings])


@pytest.mark.ui
@pytest.mark.pre_only
@pytest.mark.parametrize("listings,bad,text", [
    ([], (), "วันนี้ยังไม่มีข่าวเข้าเงื่อนไข"), ([("okx", "AAA", "no_perp")], (), "แต่ไม่เข้าเงื่อนไข"), ([("upbit", "BBB", "waiting"), ("okx", "AAA", "too_young")], (), "วันนี้มี 1 ข่าวเข้าเงื่อนไข"),
    ([("upbit", "CCC", "missed")], (), "วันนี้บอทพลาดข่าว"), ([], ("upbit",), "วันนี้ยังบอกไม่ได้แน่ชัด"), ([("kucoin", "DDD", "n2_ok")], ("bybit",), "วันนี้ยังไม่มีข่าวเข้าเงื่อนไข")])
def test_headline_of_today(page, cfg, listings, bad, text):
    from playwright.sync_api import expect
    page.route("**/api/news/status", lambda r: r.fulfill(json=_status(listings, bad)))
    page.goto(cfg.web_url + "/news")
    expect(page.get_by_role("status")).to_contain_text(text)
    page.unroute("**/api/news/status")
    page.route("**/api/news/status", lambda r: r.fulfill(json=_status(listings, bad, ("okx",))))
    page.reload()
    expect(page.get_by_text("OKX: เชื่อมต่อได้ แต่ข่าวล่าสุดเก่า 169 วัน")).to_be_visible()
    for s in bad:
        assert page.locator(f"li[data-source={s}]").get_attribute("data-ok") == "false"
