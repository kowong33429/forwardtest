"""News status page: can THIS server read each listing-news source, and why did a listing lead to a trade or not?

Read-only next to the strategies: it never trades and never writes the table the bot trades from (news.KEY). It keeps its own row
"news_status" (last result and a short history per source). Reasons repeat the conditions of v15_core.snapshot; a test keeps them equal."""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

from trading import market, n2_sources, news, state, telegram_news as tg

logger = logging.getLogger("NewsStatus")
KEY = "news_status"
DAYS = 21                 # listings shown
KEEP = 48                 # checks remembered per source
MAX_AGE = 600             # seconds a result is reused: visitors cannot make this server hammer the exchanges
N2_MIN_AGE = 10
# longest normal silence in days. Longer = the page answers but not with everything: OKX shows this server a regional list (found 26 Dec 2026)
QUIET_DAYS = {"upbit": 60, "okx": 60, "kucoin": 30, "bybit": 60, "binance": 60}
_lock = threading.Lock()
_cache = {"t": 0.0, "data": None}


def _fetch(url):
    r = requests.get(url, headers=news.UA, timeout=10)
    r.raise_for_status()
    return r.json()


def _parsed(rows, what):
    if not rows:
        raise ValueError(f"page answered but no {what} was recognised (its format may have changed)")
    return rows


class Unreadable(Exception):
    """Its text is already a short reason."""


def _upbit():
    """The notice page the bot reads. If it is refused, also say whether Upbit's official market API answers this server (a possible replacement)."""
    try:
        if "data" not in _fetch(news.UPBIT.format(p=1)):
            raise ValueError("answer without data")
    except Exception as e:
        try:
            api = f"works ({len(_fetch('https://api.upbit.com/v1/market/all'))} markets)"
        except Exception as e2:
            api = _why(e2)
        raise Unreadable(f"{_why(e)}; official market API: {api}")
    return news.upbit_events(), None                # an empty first page is normal: it also holds other notices


def _okx():
    errors = []
    for host in news.OKX_HOSTS:
        try:
            if _fetch(f"{host}/api/v5/support/announcements?annType=announcements-new-listings&page=1").get("data"):
                return news.okx_events(), f"main address failed, spare address works ({errors[0]})" if errors else None
            errors.append("empty answer")
        except Exception as e:
            errors.append(_why(e))
    raise Unreadable(" / ".join(errors))


def _coinbase():
    n = sum(1 for p in _fetch(f"{news.CB}/products") if p.get("status") == "online")
    if n < 100:
        raise ValueError(f"only {n} products in the answer")
    return [], f"{n} markets online"


SOURCES = {   # id: (name, traded by the bot now?, reader -> (rows, note))
    "upbit": ("Upbit (KRW + BTC/USDT)", True, _upbit),
    "okx": ("OKX", True, _okx),
    "coinbase": ("Coinbase", True, _coinbase),
    "kucoin": ("KuCoin", False, lambda: (_parsed(n2_sources.kucoin(), "listing"), None)),
    "bybit": ("Bybit", False, lambda: (_parsed(n2_sources.bybit(), "listing"), None)),
    "binance": ("Binance spot", False, lambda: (_parsed(n2_sources.binance(), "listing"), None)),
    "bithumb": ("Bithumb", False, lambda: ([], f"{len(n2_sources.bithumb_markets())} KRW markets; listing times are not published")),
}


def _tg(channel):
    p = tg.posts(channel)
    return f"{len(p)} posts, newest {max(t for t, _ in p):%d %b %H:%M} UTC"


def _okx_notices(host, lang=None):
    """How much of the notice list this address shows this server (complete = about 56 pages in Dec 2026, newest a few days old)."""
    r = requests.get(f"{host}/api/v5/support/announcements?annType=announcements-new-listings&page=1", headers={**news.UA, **({"Accept-Language": lang} if lang else {})}, timeout=10)
    r.raise_for_status()
    d = r.json()["data"][0]
    return f"{d['totalPage']} pages, newest {max(pd.to_datetime(int(a['pTime']), unit='ms') for a in d['details']):%d %b %Y}"


def _okx_pairs(host):
    d = [x for x in _fetch(f"{host}/api/v5/public/instruments?instType=SPOT")["data"] if x.get("listTime")]
    now = market.now()
    old = [t for t in (pd.to_datetime(int(x["listTime"]), unit="ms") for x in d) if t <= now]
    return f"{len({x['baseCcy'] for x in d})} coins, newest {max(old):%d %b %Y}, {len(d) - len(old)} announced ahead"


# possible replacements for a source this server cannot read fully; checked and shown, not traded from
BACKUPS = [("upbit", "Upbit Telegram", lambda: _tg(tg.UPBIT)), ("upbit", "Upbit market list", lambda: f"{len(_fetch('https://api.upbit.com/v1/market/all'))} markets"),
           ("okx", "OKX Telegram", lambda: _tg(tg.OKX_EN)), ("okx", "OKX Telegram (Chinese)", lambda: _tg(tg.OKX_CN)), ("okx", "New Listings Feed Telegram (not OKX's own)", lambda: _tg(tg.FEED)),
           ("okx", "OKX notices, main address", lambda: _okx_notices(news.OKX_HOSTS[0])), ("okx", "OKX notices, main address in Chinese", lambda: _okx_notices(news.OKX_HOSTS[0], "zh-CN")),
           ("okx", "OKX notices, API address", lambda: _okx_notices("https://openapi.okx.com")), ("okx", "OKX notices, spare address", lambda: _okx_notices(news.OKX_HOSTS[1])),
           ("okx", "OKX pair list", lambda: _okx_pairs(news.OKX_HOSTS[0])), ("okx", "OKX pair list, spare address", lambda: _okx_pairs(news.OKX_HOSTS[1]))]


def _backup(b):
    try:
        return dict(source=b[0], name=b[1], ok=True, detail=b[2]())
    except Exception as e:
        return dict(source=b[0], name=b[1], ok=False, detail=_why(e))


def _why(e):
    """Short reason without the full URL."""
    if isinstance(e, Unreadable):
        return str(e)
    r = getattr(e, "response", None)
    if r is not None:
        return f"HTTP {r.status_code}" + (" (this server is blocked)" if r.status_code in (403, 451) else "")
    if isinstance(e, requests.Timeout):
        return "no answer within 10 s"
    if isinstance(e, requests.ConnectionError):
        return "cannot connect"
    return f"{type(e).__name__}: {str(e)[:150]}"


def _read(src):
    t0 = time.time()
    try:
        rows, note = SOURCES[src][2]()
        return dict(ok=True, error=None, note=note, rows=rows, ms=round((time.time() - t0) * 1000))
    except Exception as e:
        return dict(ok=False, error=_why(e), note=None, rows=[], ms=round((time.time() - t0) * 1000))


def _iso(t):
    return pd.Timestamp(t).isoformat() + "Z"


def _trades(db, sym, t0, t1):
    """Names of the v15-family portfolios that opened a short on sym in [t0, t1] (UTC; the table keeps Bangkok time)."""
    from database import FuturesTrade, Portfolio
    h = pd.Timedelta(hours=7)
    q = db.query(Portfolio.algorithm_name).join(FuturesTrade, FuturesTrade.portfolio_id == Portfolio.id).filter(
        FuturesTrade.symbol == sym, FuturesTrade.direction == "SHORT", FuturesTrade.action == "OPEN",
        FuturesTrade.timestamp >= (t0 + h).to_pydatetime(), FuturesTrade.timestamp <= (t1 + h).to_pydatetime())
    return sorted({n for (n,) in q.distinct()})


def explain(db, src, base, t, now, perps, started):
    """(code, coin, days on Binance, portfolios that traded it) for one listing. Codes: no_perp, too_young, waiting, before_start, traded, no_trade, n2_ok."""
    from algorithms.v15_core import NEWS_MIN_AGE, match_perp
    sym = match_perp(base, perps)
    if sym is None:
        return "no_perp", None, None, []
    age = (t - perps[sym]["onboard"]).days
    if age < NEWS_MIN_AGE.get(src, N2_MIN_AGE):
        return "too_young", sym, age, []
    if src not in NEWS_MIN_AGE:
        return "n2_ok", sym, age, []
    round_at = t.floor("4h") + market.BAR           # the bot acts right after the bar that holds the news has closed
    names = _trades(db, sym, round_at, round_at + 2 * market.BAR)      # book-1 entries may fill one bar later
    if names:
        return "traded", sym, age, names
    if now < round_at + pd.Timedelta(minutes=15):
        return "waiting", sym, age, []
    if started is None or round_at < started:
        return "before_start", sym, age, []
    return "no_trade", sym, age, []


def _build(db):
    from algorithms.v15_core import ORDER_FILES
    from database import Portfolio
    now = market.now()
    with ThreadPoolExecutor(4) as ex:
        res = dict(zip(SOURCES, ex.map(_read, SOURCES)))
        backups = list(ex.map(_backup, BACKUPS))
    table = state.get(db, news.KEY, default={}) or {}
    hist = state.get(db, KEY, default={}) or {}
    try:
        perps, perps_error = market.exchange_info(), None
    except Exception as e:
        perps, perps_error = None, _why(e)
    born = [p.created_at for p in db.query(Portfolio).filter(Portfolio.file_name.in_(ORDER_FILES), Portfolio.is_deleted == 0).all() if p.created_at]
    started = pd.Timestamp(min(born)).tz_localize(None) - pd.Timedelta(hours=7) if born else None
    sources, listings = [], []
    for src, (name, used, _) in SOURCES.items():
        r, h = res[src], hist.setdefault(src, {})
        h["fails"] = 0 if r["ok"] else int(h.get("fails", 0)) + 1
        if r["ok"]:
            h["last_ok"] = _iso(now)
        h["checks"] = (h.get("checks") or [])[-(KEEP - 1):] + [1 if r["ok"] else 0]
        stored = table.get(src)
        first = {}
        for b, t in r["rows"]:
            first[b] = min(first.get(b, t), t)
        # the bot should have written down everything the page shows, apart from the bar in progress
        missed = sorted(b for b, t in first.items() if used and stored is not None and b not in stored and now > t.floor("4h") + market.BAR + pd.Timedelta(minutes=15))
        if used:
            events = {b: pd.Timestamp(t) for b, t in (stored or {}).items() if t != "old"}
            events.update({b: t for b, t in first.items() if b not in (stored or {})})
        else:
            events = first
        for b, t in events.items():
            if now - pd.Timedelta(days=DAYS) <= t <= now and perps is not None:
                code, sym, age, names = explain(db, src, b, t, now, perps, started)
                listings.append(dict(source=src, source_name=name, base=b, time=_iso(t), code="missed" if b in missed else code, symbol=sym, days_on_binance=age, portfolios=names))
        last = max(events.values(), default=None)
        quiet = (now - last).days if r["ok"] and last is not None and src in QUIET_DAYS and (now - last).days > QUIET_DAYS[src] else None
        sources.append(dict(id=src, name=name, used=used, ok=r["ok"], error=r["error"], note=r["note"], ms=r["ms"], fails=h["fails"], last_ok=h.get("last_ok"),
                            checks_ok=sum(h["checks"]), checks=len(h["checks"]), latest=_iso(last) if last is not None else None,
                            bot_coins=len(stored) if used and stored is not None else None, missed=missed, quiet_days=quiet))
    state.put(db, KEY, hist)
    listings.sort(key=lambda x: x["time"], reverse=True)
    bad = [s["name"] for s in sources if s["used"] and (not s["ok"] or s["missed"] or s["quiet_days"])]
    if bad:
        logger.warning(f"news sources of the bot with a problem: {', '.join(bad)}")
    return dict(status="problem" if bad else "ok", checked=_iso(now), days=DAYS, sources=sources, backups=backups, listings=listings, binance_error=perps_error)


def get(db, max_age=MAX_AGE):
    with _lock:                                     # one check at a time; the others get its result
        if _cache["data"] is None or time.time() - _cache["t"] > max_age:
            _cache.update(data=_build(db), t=time.time())
        return _cache["data"]
