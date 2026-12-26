"""The bot sees Upbit / OKX listings although this server is refused: each listing once, in the right bar, and never an old coin as news."""
import json

import pandas as pd
import pytest
import requests

pytestmark = [pytest.mark.pre_only]
R0 = pd.Timestamp("2027-01-05 08:00:20")       # a normal round, 20 s after the close of the 04:00 bar
BAR = pd.Timestamp("2027-01-05 04:00")
H = pd.Timedelta(hours=1)
KRW = "[거래] 스타크넷({}) KRW 마켓 디지털 자산 추가\n🔗 공지사항 확인하기"


def ms(t):
    return str(int(pd.Timestamp(t).value // 10**6))


class Resp:
    def __init__(self, body=None, text="", code=200):
        self.body, self.text, self.status_code, self.headers = body, text, code, {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


class World:
    """What each address answers. down: names that fail."""
    def __init__(self):
        self.down = {"upbit_notices", "okx_own"}
        self.posts = {"upbit_news": [("2026-12-30 01:00", "hello")], "OKXAnnouncements": [("2026-12-30 01:00", "hello")], "OKXAnnouncements_CN": [("2026-12-30 01:00", "hello")]}
        self.markets = [f"BTC-C{i}" for i in range(600)] + ["BTC-STRK", "BTC-ZED"]
        self.notices = [("2026-12-23 08:00", "OKX completed PNUT crypto migration")]
        self.pages = {"hnd1": 56, "bom1": 56}
        self.pairs = {f"C{i}": "2024-01-01" for i in range(300)}

    def get(self, url, **kw):
        name = ("upbit_notices" if "api-manager" in url else "upbit_markets" if "api.upbit.com" in url else url.rsplit("/", 1)[1] if "vercel" in url or "t.me/" in url
                else "okx_pairs" if "instruments" in url else "okx_own" if "okx" in url else "coinbase")
        if name in self.down or ("tg" in self.down and "t.me/" in url):
            return Resp(code=403)
        if "t.me/" in url:
            return Resp(text="".join(f'<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text js">{x.replace(chr(10), "<br/>")}</div><time datetime="{pd.Timestamp(t).isoformat()}+00:00" class="time">' for t, x in self.posts[name]))
        if "vercel" in url:
            return Resp({"okx": dict(ok=True, pages=self.pages[name], notices=[dict(t=pd.Timestamp(t).isoformat() + "Z", title=x) for t, x in self.notices])})
        if name == "upbit_markets":
            return Resp([dict(market=m) for m in self.markets])
        if name == "okx_pairs":
            return Resp({"data": [dict(baseCcy=b, quoteCcy="USDT", listTime=ms(t)) for b, t in self.pairs.items()]})
        return Resp([] if name == "coinbase" else {})


@pytest.fixture
def b(backend_modules, monkeypatch):
    from database import AlgoState, SessionLocal
    from trading import news, state
    w = World()
    monkeypatch.setattr(requests, "get", w.get)
    monkeypatch.setattr(news.time, "sleep", lambda s: None)
    db = SessionLocal()
    old = {k: state.get(db, k) for k in (news.KEY, news.MEMORY)}
    db.query(AlgoState).filter(AlgoState.key.in_(old)).delete()
    db.commit()

    class B:
        pass
    x = B()
    x.w, x.news, x.db, x.state = w, news, db, state

    def tick(now=R0):
        S = news.refresh(db, now)
        json.dumps(S)
        return sorted((e["source"], e["base"]) for e in news.events_in_bar(S, now.floor("4h") - 4 * H))
    x.tick = tick
    yield x
    db.query(AlgoState).filter(AlgoState.key.in_(old)).delete()
    for k, v in old.items():
        if v is not None:
            state.put(db, k, v)
    db.commit()
    db.close()


def test_first_round_finds_no_news_in_old_coins(b):
    assert b.tick() == []
    S = b.state.get(b.db, b.news.KEY)
    assert len(S["upbit"]) >= 95 and len(S["okx"]) >= 133, "listings known to research are remembered as old"
    assert b.tick(R0 + 4 * H) == []


def test_upbit_from_telegram_once(b):
    b.tick(R0 - 4 * H)
    b.w.posts["upbit_news"].append((BAR + H, KRW.format("ZED")))
    b.w.markets.append("KRW-ZED")                                    # the market list sees it too: still one event
    assert b.tick() == [("upbit", "ZED")]
    assert b.tick(R0 + 4 * H) == [] and b.tick(R0 + 8 * H) == []


def test_upbit_market_list_when_telegram_is_down(b):
    b.w.down.add("tg")
    b.tick(R0 - 4 * H)
    b.w.markets += ["KRW-ZED", "KRW-BRANDNEW", "BTC-BRANDNEW"]        # a coin new to Upbit has another title, which the bot never traded
    assert b.tick() == [("upbit", "ZED")]
    assert b.tick(R0 + 4 * H) == []
    b.w.markets.remove("KRW-ZED")
    assert b.tick(R0 + 8 * H) == []
    b.w.markets.append("KRW-ZED")
    assert b.tick(R0 + 12 * H) == [], "a market that comes back is not news"


def test_titles_that_were_never_traded_stay_untraded(b):
    b.tick(R0 - 4 * H)
    b.w.posts["upbit_news"] += [(BAR + H, "[거래] 디아(DIAX) 신규 거래지원 안내"), (BAR + H, "[거래] 레이(REIX) 거래지원 종료 안내 (01/18 15:00)")]
    b.w.notices += [(BAR + H, "OKX to list perpetual futures for ABC"), (BAR + H, "OKX to list Unified Tokenized Stocks xTENCENT for spot trading")]
    assert b.tick() == []


def test_lists_older_than_12_hours_make_no_news(b):
    b.w.down.add("tg")
    b.tick(R0 - 16 * H)
    b.w.markets.append("KRW-ZED")
    b.w.pairs["NEWOKX"] = BAR - 6 * H
    assert b.tick() == []
    b.w.markets.append("KRW-STRK")
    assert b.tick(R0 + 4 * H) == [], "STRK is a listing of 7 Dec 2026 that research knows"


@pytest.mark.parametrize("down,pages", [((), {}), (("hnd1",), {}), ((), {"hnd1": 18})])
def test_okx_complete_list_through_vercel(b, down, pages):
    b.w.down |= set(down)
    b.w.pages.update(pages)
    b.tick(R0 - 4 * H)
    b.w.notices.append((BAR + H, "OKX to list ZED (Zed) for spot trading"))
    assert b.tick() == [("okx", "ZED")]
    b.w.pairs["ZED"] = BAR + 6 * H                                    # trading opens later: not a second event
    assert b.tick(R0 + 4 * H) == [] and b.tick(R0 + 8 * H) == []


def test_okx_without_vercel(b):
    b.w.pages.update(hnd1=18, bom1=18)
    b.tick(R0 - 4 * H)
    b.w.posts["OKXAnnouncements"] += [(BAR + H, "Spot Listing: $ZED (Zed)\n\nTimeline:"), (BAR + H, "Spot Listing: $C5 (old coin)"), (BAR + H, "⚡️ C7 Spot Trading Competition: Share 1M C7!")]
    b.w.posts["OKXAnnouncements_CN"].append((BAR + H, "欧易关于上线 YOD (Yod) 现货交易的公告"))
    assert b.tick() == [("okx", "YOD"), ("okx", "ZED")]
    b.w.down.add("tg")
    b.w.pairs["XAN"] = BAR + 5 * H
    assert b.tick(R0 + 4 * H) == [("okx", "XAN")], "the official pair list is the last resort"
    assert b.tick(R0 + 8 * H) == []


def test_pair_announced_ahead_is_seen_when_it_opens(b):
    b.w.down |= {"tg", "hnd1", "bom1"}
    b.w.pairs["ZED"] = BAR + 2 * H
    assert b.tick(R0 - 4 * H) == []
    assert b.tick() == [("okx", "ZED")]


def test_one_or_all_readers_down_never_stop_a_round(b, monkeypatch):
    b.tick(R0 - 4 * H)
    b.w.down |= {"tg", "hnd1", "bom1", "upbit_markets", "okx_pairs", "coinbase"}
    assert b.tick() == [] and "not read" in b.news.summary()
    b.w.down -= {"hnd1"}
    b.w.notices.append((BAR + 5 * H, "OKX to list ZED (Zed) for spot trading"))
    assert b.tick(R0 + 4 * H) == [("okx", "ZED")]
    monkeypatch.setattr(b.news.news_backup, "rows", lambda *a: 1 / 0)
    assert b.tick(R0 + 8 * H) == [] and "backup readers" in b.news.summary()


def test_live_table_is_kept(b):
    b.state.put(b.db, b.news.KEY, {"okx": {"SLX": "2026-07-10T02:00:16"}, "coinbase": {"AAA": "old"}})
    b.tick()
    S = b.state.get(b.db, b.news.KEY)
    assert S["okx"]["SLX"].startswith("2026-07-10") and S["coinbase"]["AAA"] == "old" and len(S["okx"]) >= 133
