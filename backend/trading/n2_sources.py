"""Listing news for N2 (research lab/N2.md): four sources read here (KuCoin, Bybit, Binance spot, Bithumb) beside the table of Upbit, OKX and Coinbase
that V10 trades from (trading/news.py). Public pages, no key, times in UTC. Every coin counts once per source, at its earliest time.
The readers return [(base, time)] of the newest page and raise if it cannot be read."""
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

from trading import state

logger = logging.getLogger("N2")
KEY = "n2_first_events"
SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "n2_seed.json")      # coins these exchanges had listed by 24 Dec 2026: never news
UA = {"User-Agent": "Mozilla/5.0"}


def http(url):
    r = requests.get(url, headers=UA, timeout=10)
    r.raise_for_status()
    return r.json()


def ms(v):
    return pd.to_datetime(int(v), unit="ms")


def kucoin():
    d = http("https://api.kucoin.com/api/v3/announcements?annType=new-listings&pageSize=50&currentPage=1&lang=en_US")["data"]["items"]
    return [(b, ms(a["cTime"])) for a in d if re.search("list", a["annTitle"], re.I) for b in re.findall(r"\(([A-Z0-9]{2,15})\)", a["annTitle"])]


def bybit():
    out = []
    for a in http("https://api.bytick.com/v5/announcements/index?locale=en-US&type=new_crypto&limit=100&page=1")["result"]["list"]:
        s = a["title"]
        if "Spot Listings" not in "|".join(a.get("tags") or []) or re.search(r"Perpetual|Leveraged|3L|3S|Loan|Splash|Prize", s, re.I):
            continue
        bases = re.findall(r"([A-Z0-9]{2,15})/USDT", s) or (re.findall(r"\(([A-Z0-9]{2,15})\)", s) if "List" in s else [])      # two title formats
        out += [(b, ms(a.get("publishTime") or a["dateTimestamp"])) for b in bases]
    return out


def binance():
    c = http("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId=48&pageNo=1&pageSize=50")["data"]["catalogs"]
    ok = lambda s: re.search(r"Will List|HODLer Airdrops", s, re.I) and not re.search(r"Futures|Perpetual|Margin|Alpha|bStocks", s, re.I)
    return [(b, ms(a["releaseDate"])) for a in c[0]["articles"] if ok(a["title"]) for b in re.findall(r"\(([A-Z0-9]{2,12})\)", a["title"])]


def bithumb_markets():
    """Coins with a KRW market (Bithumb publishes no listing time)."""
    mk = [x["market"][4:] for x in http("https://api.bithumb.com/v1/market/all") if x["market"].startswith("KRW-")]
    if len(mk) < 200:
        raise RuntimeError(f"only {len(mk)} markets in the answer")
    return mk


def bithumb_new(known):
    """New KRW markets. Bithumb gives no hour: time = end of the coin's first Korean trading day, as in research."""
    out = []
    for b in [b for b in bithumb_markets() if b not in known][:40]:
        d = http(f"https://api.bithumb.com/v1/candles/days?market=KRW-{b}&count=10")
        if isinstance(d, list) and d:
            out.append((b, pd.Timestamp(min(x["candle_date_time_kst"] for x in d)[:10]) + pd.Timedelta(hours=15)))
    return out


def refresh(db, now, log=logger.info):
    """Read the four sources and return {source: {base: iso time | "old"}}, kept in the database and shared by all portfolios."""
    S = state.get(db, KEY, default={}) or {}
    with open(SEED, encoding="utf-8") as f:
        for src, bases in json.load(f).items():
            known = S.setdefault(src, {})
            for b in bases:
                known.setdefault(b, "old")

    def read(src):
        try:
            return (bithumb_new(S["bithumb"]) if src == "bithumb" else {"kucoin": kucoin, "bybit": bybit, "binance": binance}[src]()), None
        except Exception as e:
            return [], type(e).__name__
    names = ("kucoin", "bybit", "binance", "bithumb")
    with ThreadPoolExecutor(4) as ex:
        res = dict(zip(names, ex.map(read, names)))
    for src, (rows, err) in res.items():
        if err:
            log(f"[N2] {src} not readable this round ({err})")
        known = S[src]
        for b, t in rows:
            if t < now and (b not in known or (known[b] != "old" and pd.Timestamp(known[b]) > t)):
                known[b] = t.isoformat()
    state.put(db, KEY, S)
    return S


def recent(table, extra, t, bars):
    """[dict(source, base, t, bar)] of all sources whose first listing fell into the last `bars` 4h bars up to bar t, oldest first."""
    out = []
    for S, names in ((table, ("upbit", "okx", "coinbase")), (extra, ("kucoin", "bybit", "binance", "bithumb"))):
        for src in names:
            for base, x in (S.get(src) or {}).items():
                if x != "old":
                    x = pd.Timestamp(x)
                    bar = x.floor("4h")
                    if t - (bars - 1) * pd.Timedelta(hours=4) <= bar <= t:
                        out.append(dict(source=src, base=base, t=x, bar=bar))
    return sorted(out, key=lambda e: (e["t"], e["source"]))


OKX_HOSTS = ("https://www.okx.com", "https://www.okx.cab")


def _krw(host):
    def usd(base):
        q = lambda m: float(http(f"{host}/v1/ticker?markets={m}")[0]["trade_price"])
        return q(f"KRW-{base}") / q("KRW-USDT")
    return usd


def _okx(base):
    for host in OKX_HOSTS:                       # the second address answers where the first is blocked
        try:
            return float(http(f"{host}/api/v5/market/ticker?instId={base}-USDT")["data"][0]["last"])
        except Exception as e:
            err = e
    raise RuntimeError(f"OKX price of {base}: {type(err).__name__}")


PRICE = {"kucoin": lambda b: float(http(f"https://api.kucoin.com/api/v1/market/orderbook/level1?symbol={b}-USDT")["data"]["price"]),
         "bybit": lambda b: float(http(f"https://api.bytick.com/v5/market/tickers?category=spot&symbol={b}USDT")["result"]["list"][0]["lastPrice"]),
         "binance": lambda b: float(http(f"https://api.binance.com/api/v3/ticker/price?symbol={b}USDT")["price"]),
         "okx": lambda b: _okx(b),
         "coinbase": lambda b: float(http(f"https://api.exchange.coinbase.com/products/{b}-USD/ticker")["price"]),
         "upbit": _krw("https://api.upbit.com"), "bithumb": _krw("https://api.bithumb.com")}


def same_coin(source, base, perp, price):
    """True / False: is the listed coin the one behind the Binance perp (price within 25%)? None = it has no price there yet."""
    mult = next((k for k in (1000000, 1000) if perp.startswith(str(k)) and not base.startswith(str(k))), 1)
    try:
        p = PRICE[source](base) * mult
    except Exception:
        return None
    return abs(price / p - 1) <= 0.25 if p > 0 else None
