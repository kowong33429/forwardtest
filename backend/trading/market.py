"""Public Binance USDT-M futures market data (no API key): perp list with listing dates, 24h volumes, 4h klines with
taker-buy volume (cached in memory and topped up incrementally), premium index, and the first Binance spot trade time.

Only CLOSED 4h bars are ever returned (a bar is closed once open_time + 4h <= now), so signals cannot see the future.
Set AS_OF (UTC Timestamp) to replay the past (used by the signal check): every fetch then ends at that time."""
import time
import threading
import logging
import requests
import numpy as np
import pandas as pd

logger = logging.getLogger("Market")

FAPI = "https://fapi.binance.com"
SPOT = "https://api.binance.com"
BAR = pd.Timedelta(hours=4)
BAR_MS = 4 * 3600 * 1000
AS_OF = None            # pd.Timestamp (UTC, naive) to replay history; None = live
_lock = threading.Lock()
_used_weight = [0]
_blocked_until = [0.0]  # Binance told this server to pause (429 / 418) until this time
MAX_WAIT = 900          # longest total pause of one request; beyond that it fails (and is logged) instead of hanging the 4h tick


class RateLimited(RuntimeError):
    pass


def _pause(seconds, waited, why, wait):
    if not wait or waited + seconds > MAX_WAIT:
        raise RateLimited(f"Binance rate limit ({why}): {seconds:.0f} s pause needed")
    logger.warning(f"Binance rate limit ({why}): waiting {seconds:.0f} s")
    time.sleep(seconds)
    return waited + seconds


def now():
    return AS_OF if AS_OF is not None else pd.Timestamp.utcnow().tz_localize(None)


def _get(path, params=None, base=FAPI, retries=4, wait=True):
    """GET with retries and a simple guard on Binance's 1-minute IP weight (limit 2400).
    wait=False (web requests): raise RateLimited instead of pausing."""
    waited = 0.0
    for k in range(retries):
        try:
            left = _blocked_until[0] - time.time()
            if left > 0:
                waited = _pause(left, waited, "paused by Binance", wait)
            if _used_weight[0] > 1800 and wait:
                waited = _pause(max(1.0, 61 - time.time() % 60), waited, f"used weight {_used_weight[0]}", wait)
                _used_weight[0] = 0
            r = requests.get(base + path, params=params or {}, timeout=20)
            w = r.headers.get("X-MBX-USED-WEIGHT-1M")
            if w is not None:
                _used_weight[0] = int(w)
            if r.status_code in (418, 429):
                pause = float(r.headers.get("Retry-After") or 10 * (k + 1))
                _blocked_until[0] = max(_blocked_until[0], time.time() + pause)
                logger.warning(f"GET {path}: HTTP {r.status_code}, Binance asks to pause {pause:.0f} s")
                if not wait:
                    raise RateLimited(f"HTTP {r.status_code}")
                continue
            if r.status_code >= 500:
                time.sleep(2 * (k + 1))
                continue
            r.raise_for_status()
            return r.json()
        except requests.HTTPError:
            raise                      # 4xx (bad symbol etc.): retrying will not help
        except requests.RequestException as e:
            if k == retries - 1:
                raise
            logger.warning(f"GET {path} failed ({e}); retrying")
            time.sleep(2 * (k + 1))
    raise RuntimeError(f"GET {path} failed after {retries} tries")


# ---------------- exchange info ----------------
_info = {"t": 0.0, "perps": None, "raw": None}


def exchange_info(force=False):
    """{symbol: dict(onboard=Timestamp, base=str, filters=dict)} for TRADING USDT perpetuals on crypto (underlyingType COIN;
    stock / pre-IPO 'TradFi' perps are never traded, research e121)."""
    with _lock:
        if force or _info["perps"] is None or time.time() - _info["t"] > 3600:
            raw = _get("/fapi/v1/exchangeInfo")
            perps = {}
            for s in raw["symbols"]:
                if s.get("contractType") != "PERPETUAL" or s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
                    continue
                if s.get("underlyingType", "COIN") != "COIN":
                    continue
                f = {x["filterType"]: x for x in s.get("filters", [])}
                perps[s["symbol"]] = dict(onboard=pd.to_datetime(int(s["onboardDate"]), unit="ms"), base=s["baseAsset"], filters=f,
                                          qty_prec=s.get("quantityPrecision"), price_prec=s.get("pricePrecision"))
            _info.update(t=time.time(), perps=perps, raw=raw)
        perps = _info["perps"]
    if AS_OF is not None:   # replay: only coins already listed at AS_OF
        perps = {k: v for k, v in perps.items() if v["onboard"] <= AS_OF}
    return perps


def tickers_24h():
    """{symbol: 24h quote volume in USDT} (live only; replay uses the klines themselves)."""
    return {t["symbol"]: float(t["quoteVolume"]) for t in _get("/fapi/v1/ticker/24hr")}


_marks = {"t": 0.0, "tried": 0.0, "px": {}, "error": None}
_marks_lock = threading.Lock()


def mark_prices(max_age=8):
    """({symbol: mark price}, age in seconds) of all USDT-M futures - the price Binance itself uses for unrealized PnL.
    Cached for every dashboard together; if Binance does not answer, the last known prices are returned with their real age."""
    with _marks_lock:
        if time.time() - _marks["tried"] > max_age:   # also spaces out the tries while Binance is down
            try:
                px = {d["symbol"]: float(d["markPrice"]) for d in _get("/fapi/v1/premiumIndex", retries=1, wait=False)}
                _marks.update(t=time.time(), px={s: p for s, p in px.items() if p > 0}, error=None)
            except Exception as e:
                _marks["error"] = f"{type(e).__name__}: {e}"[:300]
                logger.warning(f"mark prices not available ({type(e).__name__}: {e}); using the last known ones")
            _marks["tried"] = time.time()
        return _marks["px"], (time.time() - _marks["t"] if _marks["t"] else None)


def marks_error():
    """Why the last try for mark prices failed (None = it worked)."""
    return _marks["error"]


def last_price(sym):
    if AS_OF is not None:
        k = _get("/fapi/v1/klines", dict(symbol=sym, interval="4h", startTime=int(AS_OF.value // 10**6), limit=1))
        return float(k[0][1]) if k else np.nan
    return float(_get("/fapi/v1/ticker/price", dict(symbol=sym))["price"])


# ---------------- 4h klines ----------------
COLS = ["open", "high", "low", "close", "qvol", "trades", "taker_buy_quote"]


def _parse(rows):
    if not rows:
        return pd.DataFrame(columns=COLS, dtype=float)
    a = np.array(rows, dtype=object)
    df = pd.DataFrame({"open": a[:, 1].astype(float), "high": a[:, 2].astype(float), "low": a[:, 3].astype(float),
                       "close": a[:, 4].astype(float), "qvol": a[:, 7].astype(float), "trades": a[:, 8].astype(float),
                       "taker_buy_quote": a[:, 10].astype(float)},
                      index=pd.to_datetime(a[:, 0].astype(np.int64), unit="ms"))
    return df


class KlineStore:
    """In-memory cache of closed 4h bars per symbol. ensure() tops up from the last cached bar."""

    def __init__(self):
        self.data = {}
        self.since = {}      # symbol -> start of the history already asked for (younger coins simply have less)
        self.lock = threading.Lock()

    def _fetch(self, sym, start_ms=None, limit=1500):
        p = dict(symbol=sym, interval="4h", limit=limit)
        if start_ms is not None:
            p["startTime"] = int(start_ms)
        if AS_OF is not None:
            p["endTime"] = int(AS_OF.value // 10**6) - 1
        return _parse(_get("/fapi/v1/klines", p))


    def ensure(self, sym, bars=1000, since=None, cut=None):
        """Make sure `sym` has its last `bars` closed bars (or everything since `since`), up to (excluding) the bar opened
        at `cut` - pass one cut for a whole snapshot so every coin ends on the same bar even if loading crosses a 4h close."""
        cut = cut if cut is not None else now().floor("4h")   # open time of the bar in progress -> excluded
        with self.lock:
            df = self.data.get(sym)
        need_start = since if since is not None else cut - bars * BAR
        known = self.since.get(sym)
        if df is None or df.empty or known is None or need_start + BAR < known:
            start = int(need_start.value // 10**6)
            parts = []
            while True:
                part = self._fetch(sym, start, 1500)
                if part.empty:
                    break
                parts.append(part)
                if len(part) < 1500 or part.index[-1] >= cut - BAR:
                    break
                start = int(part.index[-1].value // 10**6) + BAR_MS
            df = pd.concat(parts) if parts else pd.DataFrame(columns=COLS, dtype=float)
            self.since[sym] = need_start
        elif df.index[-1] < cut - BAR:
            # only the missing bars (+ the last known one and the one in progress): weight 1 per coin instead of 10
            missing = int((cut - df.index[-1]) / BAR)
            new = self._fetch(sym, int(df.index[-1].value // 10**6), min(missing + 1, 1500))
            df = pd.concat([df, new])
        df = df[~df.index.duplicated(keep="last")].sort_index()
        df = df[df.index < cut]
        with self.lock:
            self.data[sym] = df.iloc[-3000:]
        return self.data[sym]

    def panel(self, syms):
        """Wide frames {field: DataFrame(index=bar open time, columns=syms)} on a common 4h grid."""
        frames = {s: self.data[s] for s in syms if s in self.data and not self.data[s].empty}
        if not frames:
            return {c: pd.DataFrame() for c in COLS}
        idx = pd.DatetimeIndex(sorted(set().union(*[f.index for f in frames.values()])))
        idx = pd.date_range(idx[0], idx[-1], freq="4h")
        # float32 halves memory (Render has 512 MB); ~7 significant digits is plenty for signals
        return {c: pd.DataFrame({s: f[c] for s, f in frames.items()}).reindex(idx).astype("float32") for c in COLS}


STORE = KlineStore()


def premium_close(sym, bar_open):
    """Premium index ((perp - index) / index) at the close of the 4h bar opened at bar_open, or NaN."""
    try:
        k = _get("/fapi/v1/premiumIndexKlines", dict(symbol=sym, interval="4h", startTime=int(bar_open.value // 10**6), limit=1))
        return float(k[0][4]) if k and pd.to_datetime(int(k[0][0]), unit="ms") == bar_open else np.nan
    except Exception as e:
        logger.warning(f"premium {sym}: {e}")
        return np.nan


def spot_base(base):
    """Futures base asset -> spot base (1000PEPE -> PEPE)."""
    for p in ("1000000", "1000"):
        if base.startswith(p) and len(base) > len(p):
            return base[len(p):]
    return base


def spot_first_trade(base):
    """Time of the first Binance spot USDT trade (1h kline) for this coin, or None if it has no USDT spot market."""
    try:
        k = _get("/api/v3/klines", dict(symbol=f"{spot_base(base)}USDT", interval="1h", startTime=0, limit=1), base=SPOT)
        return pd.to_datetime(int(k[0][0]), unit="ms") if k else None
    except requests.HTTPError:
        return None
