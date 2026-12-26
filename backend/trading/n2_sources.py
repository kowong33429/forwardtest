"""Readers of four more listing-news sources (KuCoin, Bybit, Binance spot, Bithumb; research lab/N2.md). Public pages, no key, times in UTC.
NOT used for trading yet: only the news status page (trading/news_status.py) reads them, to see whether this server can reach them.
Each reader returns [(base, time)] of its newest page and raises if the page cannot be read."""
import re

import pandas as pd
import requests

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
