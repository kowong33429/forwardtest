"""Listing news used by v15 (research e164 Upbit, e218 OKX, e230 Coinbase). Each source keeps the FIRST event per coin
(base asset) in algo_state, so a coin is only ever shorted once per source. The first run downloads the whole history
once (a few minutes for Upbit) so old listings are never mistaken for new ones.

events_in_bar(db, bar_open) -> list of dict(source, base, t) whose first event falls inside that 4h bar."""
import re
import time
import logging
import requests
import pandas as pd
from trading import state

logger = logging.getLogger("News")
UA = {"User-Agent": "Mozilla/5.0"}
KEY = "news_first_events"


def _json(url, retries=4):
    for k in range(retries):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            if r.status_code == 429:
                time.sleep(5 * (k + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if k == retries - 1:
                logger.warning(f"news fetch failed {url}: {e}")
                return None
            time.sleep(2 * (k + 1))
    return None


# ---------------- Upbit: '디지털 자산 추가' (digital asset added) notices ----------------
UPBIT = "https://api-manager.upbit.com/api/v1/announcements?os=web&page={p}&per_page=20&category=trade"


def upbit_events(all_pages=False):
    rows, p = [], 1
    while True:
        d = _json(UPBIT.format(p=p))
        if not d or "data" not in d:
            break
        d = d["data"]
        for n in d.get("notices", []):
            if "디지털 자산 추가" not in n.get("title", ""):
                continue
            t = pd.to_datetime(n["first_listed_at"], utc=True).tz_convert(None)
            for base in re.findall(r"\(([A-Z0-9]+)\)", n["title"]):
                rows.append((base, t))
        if not all_pages or p >= d.get("total_pages", p):
            break
        p += 1
        time.sleep(1.5)
    return rows


# ---------------- OKX: spot listing announcements ----------------
OKX_HOSTS = ("https://www.okx.com", "https://www.okx.cab")
_okx_title_ok = re.compile(r"spot trading|OKX Launches", re.I)
_okx_title_bad = re.compile(r"perp|margin|equity|tokenized|x-perp", re.I)
_okx_base = re.compile(r"(?:launch|list|Launches)\s+([A-Z0-9]{2,15})(?:/|\s|\(|$)")


def okx_events(all_pages=False):
    rows = []
    for host in OKX_HOSTS:
        p, ok = 1, False
        while True:
            x = _json(f"{host}/api/v5/support/announcements?annType=announcements-new-listings&page={p}", retries=2)
            if not x or not x.get("data"):
                break
            ok = True
            d = x["data"][0]
            for a in d.get("details", []):
                title = a.get("title", "")
                if not _okx_title_ok.search(title) or _okx_title_bad.search(title):
                    continue
                t = pd.to_datetime(int(a["pTime"]), unit="ms")
                for base in _okx_base.findall(title):
                    rows.append((base, t))
            if not all_pages or p >= int(d.get("totalPage", p)):
                break
            p += 1
            time.sleep(0.4)
        if ok:
            return rows
    return rows


# ---------------- Coinbase: first traded hour of a new product ----------------
CB = "https://api.exchange.coinbase.com"
_CB_RANK = {"USD": 0, "USDT": 1, "USDC": 2}


def coinbase_products():
    """{base: product dict} one product per base (USD first, then USDT, USDC)."""
    prods = _json(f"{CB}/products") or []
    out = {}
    for p in sorted([p for p in prods if p.get("quote_currency") in _CB_RANK], key=lambda p: (p["base_currency"], _CB_RANK[p["quote_currency"]])):
        out.setdefault(p["base_currency"], p)
    return out


def _cb_tradable(p):
    return p.get("status") == "online" and not any(p.get(k) for k in ("trading_disabled", "auction_mode", "post_only", "cancel_only", "limit_only"))


def coinbase_first_trade(pid, now):
    """First 1h candle in the last 5 days (Coinbase has no listing-date field), or None if none yet."""
    c = _json(f"{CB}/products/{pid}/candles?granularity=3600&start={(now - pd.Timedelta(days=5)):%Y-%m-%dT%H:%M:%SZ}&end={now:%Y-%m-%dT%H:%M:%SZ}")
    if not isinstance(c, list) or not c:
        return None
    return pd.to_datetime(min(x[0] for x in c), unit="s")


# ---------------- shared ----------------
def refresh(db, now):
    """Update the first-event table for all three sources and return it: {source: {base: iso time | 'old'}}."""
    S = state.get(db, KEY, default={}) or {}
    for src, fn in (("upbit", upbit_events), ("okx", okx_events)):
        known = S.get(src)
        seed = known is None
        known = known or {}
        rows = fn(all_pages=seed)
        if seed and not rows:
            logger.warning(f"{src}: could not download history; will retry next tick")
            continue
        for base, t in sorted(rows, key=lambda r: r[1]):
            if base not in known or (known[base] != "old" and pd.Timestamp(known[base]) > t):
                known[base] = t.isoformat()
        S[src] = known
    prods = coinbase_products()
    if prods:
        known = S.get("coinbase")
        if known is None:   # first run: everything already trading is old; products not trading yet stay unknown
            known = {b: "old" for b, p in prods.items() if _cb_tradable(p)}
        for b, p in prods.items():
            if b in known or not _cb_tradable(p):
                continue
            t = coinbase_first_trade(p["id"], now)
            if t is not None:
                known[b] = t.isoformat()
            time.sleep(0.15)
        S["coinbase"] = known
    state.put(db, KEY, S)
    return S


def events_in_bar(S, bar_open):
    """First events whose time falls inside the 4h bar that opened at bar_open."""
    out = []
    for src in ("upbit", "okx", "coinbase"):
        for base, t in (S.get(src) or {}).items():
            if t == "old":
                continue
            t = pd.Timestamp(t)
            if t.floor("4h") == bar_open:
                out.append(dict(source=src, base=base, t=t))
    return out
