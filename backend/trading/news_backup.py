"""More ways to read the same Upbit and OKX listings (27 Dec 2026): this server is refused by Upbit's notices and sees only part of OKX's (research e515-e517).
What counts as a listing does NOT change: the same titles as before. Only where they are read from.

  Upbit  Telegram channel upbit_news (the same titles, within a minute) | official market list: a new market for a coin Upbit already had
  OKX    complete notice list through the web app's server (Vercel, Tokyo, then Mumbai) | Telegram, English and Chinese | official pair list
All are read every round; news.refresh keeps the EARLIEST time per coin and source, so one listing is one event. A reader that fails is skipped and named in the log."""
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

from trading import telegram_news as tg

logger = logging.getLogger("News")
READERS = ("https://forwardtest.vercel.app/api/notices/hnd1", "https://forwardtest.vercel.app/api/notices/bom1")
UPBIT_MARKETS = "https://api.upbit.com/v1/market/all"
OKX_PAIRS = ("https://www.okx.com/api/v5/public/instruments?instType=SPOT", "https://www.okx.cab/api/v5/public/instruments?instType=SPOT")
STALE = pd.Timedelta(hours=12)      # a remembered list older than this says nothing about WHEN a coin was added
OKX_POSTS = {tg.OKX_EN: (r"Spot Listing:?\s*\$([A-Z0-9]{2,15})\b", r"OKX (?:to list|will list)\s+([A-Z0-9]{2,15})\s*\([^)]*\)\s*for spot", r"\$([A-Z0-9]{2,15})/USD[TC] Spot trading will begin"),
             tg.OKX_CN: (r"上线\s*([A-Z][A-Z0-9]{1,14})\s*[\(（][^)）]*[\)）]\s*现货",)}


def _get(url):
    r = requests.get(url, headers=tg.UA, timeout=12)
    r.raise_for_status()
    return r.json()


def _first(urls, read):
    """read(url) of the first address that works."""
    err = None
    for u in urls:
        try:
            return read(u)
        except Exception as e:
            err = e
    raise err


def _reader(url):
    d = _get(url)["okx"]
    if not d["ok"] or (d["pages"] or 0) < 40:       # 56 pages in Dec 2026; a region that sees less is no help
        raise ValueError(f"incomplete list ({d['pages']} pages)")
    return [(pd.Timestamp(n["t"]).tz_convert(None), n["title"]) for n in d["notices"]]


def _markets():
    m = sorted(x["market"] for x in _get(UPBIT_MARKETS))
    if len(m) < 500:
        raise ValueError(f"only {len(m)} markets")
    return m


def _pairs(url):
    out = {}
    for x in _get(url)["data"]:
        if x.get("quoteCcy") in ("USDT", "USDC", "USD") and x.get("listTime"):
            t = pd.to_datetime(int(x["listTime"]), unit="ms")
            out[x["baseCcy"]] = min(out.get(x["baseCcy"], t), t)
    if len(out) < 200:
        raise ValueError(f"only {len(out)} coins")
    return out


JOBS = {"Upbit Telegram": lambda: tg.posts(tg.UPBIT), "Upbit market list": _markets, "OKX notices (Vercel)": lambda: _first(READERS, _reader),
        "OKX Telegram": lambda: tg.posts(tg.OKX_EN), "OKX Telegram (Chinese)": lambda: tg.posts(tg.OKX_CN), "OKX pair list": lambda: _first(OKX_PAIRS, _pairs)}


def _try(job):
    try:
        return JOBS[job](), None
    except Exception as e:
        r = getattr(e, "response", None)
        return None, f"HTTP {r.status_code}" if r is not None else f"{type(e).__name__}"


def seen_at(now):
    """Time given to a coin that is new in a list without times: inside the bar that has just closed (a normal round), else now (a round in mid-bar)."""
    cut = now.floor("4h")
    return cut - pd.Timedelta(minutes=1) if now - cut <= pd.Timedelta(minutes=30) else now


def rows(memory, now, upbit_bases, okx_bases):
    """({"upbit": [(base, t)], "okx": [(base, t)]}, {reader: "ok" or the reason it failed}).
    memory (kept by the caller): the market lists of the last round. upbit_bases / okx_bases: title -> coins, the bot's own rules."""
    with ThreadPoolExecutor(6) as ex:
        res = dict(zip(JOBS, ex.map(_try, JOBS)))
    status = {k: e or "ok" for k, (_, e) in res.items()}
    val = {k: v for k, (v, _) in res.items()}
    out = {"upbit": [], "okx": []}
    fresh = memory.get("at") is not None and now - pd.Timestamp(memory["at"]) <= STALE

    for t, text in val["Upbit Telegram"] or []:
        out["upbit"] += [(b, t) for b in upbit_bases(text.split("\n")[0])]
    if val["Upbit market list"]:
        before = set(memory.get("upbit", []))
        if before and fresh:
            coins = {m.split("-", 1)[1] for m in before}
            added = {m.split("-", 1)[1] for m in set(val["Upbit market list"]) - before}
            out["upbit"] += [(b, seen_at(now)) for b in sorted(added & coins)]      # coins new to Upbit have another title, which is not traded
        memory["upbit"] = sorted(before | set(val["Upbit market list"]))            # a market that drops out and comes back is not news

    for t, title in val["OKX notices (Vercel)"] or []:
        out["okx"] += [(b, t) for b in okx_bases(title)]
    pairs = val["OKX pair list"]
    if pairs:
        for ch, name in ((tg.OKX_EN, "OKX Telegram"), (tg.OKX_CN, "OKX Telegram (Chinese)")):
            for t, text in val[name] or []:
                for b in {b for r in OKX_POSTS[ch] for b in re.findall(r, text)}:
                    if b not in pairs or pairs[b] > t - pd.Timedelta(days=1):       # already trading there = a campaign, not a listing
                        out["okx"].append((b, t))
        before = set(memory.get("okx", []))
        if before and fresh:
            out["okx"] += [(b, t) for b, t in pairs.items() if b not in before and now - pd.Timedelta(days=2) <= t <= now]
        # a coin whose trading has not opened yet stays unknown, so that its opening is still seen
        memory["okx"] = sorted(before | {b for b, t in pairs.items() if t <= now})
    if val["Upbit market list"] or pairs:
        memory["at"] = now.isoformat()
    return out, status
