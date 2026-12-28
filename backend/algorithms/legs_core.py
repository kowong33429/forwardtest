"""Two legs beside V10 and N2 on the same wallet: the "50 + 50 + legs" strategy (research lab/MIXES.md, e538 version SV, fixed on 27 Dec 2026, no size steps since 28 Dec).
Not an algorithm file itself: v15_core calls it. The functions copy the research formulas (exp/e519_textbook.py, e538_safer_legs.py).

  every day after the 00:00 UTC close, from the 50 most traded coins (30-day volume, >= 60 days old, no stablecoins or metals):
    leg 1  taker buying, 7-day mean of (2 x bought by takers / volume - 1)       leg 2  close / highest close of 365 days
    each: long the top 20%, short the bottom 20%, equal sizes, mean of the last 7 daily portfolios; both together <= 1 x the wallet
  every 4h close: price moved 20% against a position within 24 h -> out of that coin for 7 days
  size x min(1, REF_VOL / volatility of the legs in the last 30 days): only ever smaller
  orders: only when a position is off by more than 1% of the wallet and by Binance's minimum order; no order rests on the exchange"""
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from trading import market
from trading.lots import meta, side_sign

KIND = "legs"
KINDS = (KIND,)
LEGS = dict(size=1.0, band=0.01)
TOP, SIDE, HOLD, STOP, STOP_BARS, OUT_BARS = 50, 0.2, 7, 0.20, 6, 42
REF_VOL = 0.01035        # median 30-day volatility (daily return) of the legs 2020 - Nov 2026; it moved < 6% a year since 2023
BARS = 420               # 4h bars recomputed every round: 30 days of volatility + 7-day bans + 7-day portfolios, so nothing has to be remembered
SKIP = {c + "USDT" for c in "USDC FDUSD TUSD BUSD USDP DAI USTC EUR BTCDOM DEFI XAU XAG PAXG XAUT".split()}
_DAY = {"day": None, "data": {}}


def _daily(sym, day):
    """Closed UTC days of one coin, indexed by the moment they closed."""
    d = market._get("/fapi/v1/klines", dict(symbol=sym, interval="1d", limit=499, endTime=int(day.value // 10**6) - 1))
    a = np.array(d, dtype=object).reshape(-1, 12)
    x = pd.DataFrame({"close": a[:, 4].astype(float), "qvol": a[:, 7].astype(float), "tb": a[:, 10].astype(float)}, index=pd.to_datetime(a[:, 0].astype(np.int64), unit="ms") + pd.Timedelta(days=1))
    return x[x.index <= day]


def daily_panel(syms, day):
    if _DAY["day"] != day:
        _DAY.update(day=day, data={})
    with ThreadPoolExecutor(8) as ex:                       # ~550 coins once a day; one by one this would hold up V10's orders for minutes
        todo = [s for s in syms if s not in _DAY["data"]]
        _DAY["data"].update(zip(todo, ex.map(lambda s: _daily(s, day), todo)))
    x = {s: _DAY["data"][s] for s in syms if len(_DAY["data"][s])}
    ix = pd.date_range(min(v.index[0] for v in x.values()), day, freq="D")
    return {f: pd.DataFrame({s: v[f] for s, v in x.items()}).reindex(ix) for f in ("close", "qvol", "tb")}


def _long_short(S, rk):
    x = S.where(rk <= TOP)
    r, enough = x.rank(axis=1, pct=True), x.notna().sum(axis=1) >= 10
    a, b = (r > 1 - SIDE).astype(float), (r <= SIDE).astype(float)
    w = (a.div(a.sum(axis=1), axis=0) - b.div(b.sum(axis=1), axis=0)).where(enough, 0)
    return w.div(w.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0)


def daily_weights(D):
    """Weights decided at each daily close, before stop and size rule."""
    C, Q, B = D["close"], D["qvol"], D["tb"]
    ok = (C.notna().cumsum() >= 60) & C.notna() & (Q > 0)
    rk = Q.rolling(30, min_periods=20).mean().where(ok).rank(axis=1, ascending=False)
    bought = (2 * B / Q.replace(0, np.nan) - 1).rolling(7).mean()
    high = C / C.rolling(365, min_periods=60).max()
    return sum(_long_short(s, rk).rolling(HOLD, min_periods=1).mean() for s in (bought, high)) / 2, int((rk.iloc[-1] <= TOP).sum())


def weights_4h(W, o4, c4):
    """Daily weights on 4h bars with the coin stop and the size rule. W index = moment decided; bars are named by their open time."""
    c = c4.ffill(limit=6)
    W = W.copy()
    W.index = W.index - market.BAR
    w = W.reindex(index=c.index, columns=c.columns).ffill(limit=6).fillna(0).to_numpy(float).copy()
    mv, ban = (c / c.shift(STOP_BARS) - 1).to_numpy(float), np.zeros(w.shape[1], int)
    for t in range(len(w)):
        hit = (w[t] != 0) & (mv[t] * np.sign(w[t]) <= -STOP) & (ban <= 0)
        ban = np.where(hit, OUT_BARS, ban - 1)
        w[t][ban > 0] = 0
    h = np.vstack([np.zeros((1, w.shape[1])), w[:-1]])                       # held during a bar = decided at the close before
    for t in range(1, len(h)):
        k = (np.abs(h[t] - h[t - 1]) < .1 * np.abs(h[t - 1])) & (h[t] != 0)
        h[t][k] = h[t - 1][k]
    r = np.nansum(h * (c4 / o4 - 1).to_numpy(float), axis=1) - 0.0008 * np.abs(np.diff(h, axis=0, prepend=h[:1])).sum(1)
    r = pd.Series(r, c.index).rolling(6).sum()
    v = r[r.index.hour == 0].rolling(30, min_periods=15).std()
    scale = (REF_VOL / v).clip(upper=1).reindex(c.index, method="ffill").fillna(1)
    return pd.DataFrame(w, c.index, c.columns).mul(scale, axis=0), {c.columns[j]: int(ban[j]) for j in np.where(ban > 0)[0]}, float(scale.iloc[-1])


def targets(t, log):
    """{coin: signed share of the wallet} after the 4h bar t. Raises when the data is not complete: the round then leaves the legs as they are."""
    day = (t + market.BAR).normalize()
    perps = market.exchange_info()
    syms = sorted(s for s in perps if s not in SKIP)       # all of them: a coin that is quiet today may still be in the top 50 of the month
    W, ranked = daily_weights(daily_panel(syms, day))
    if W.index[-1] != day or ranked < TOP:
        raise RuntimeError(f"daily bars not complete ({ranked} of {TOP} coins ranked, last day {W.index[-1]:%d %b})")
    used = [s for s in W if (W[s].iloc[-75:] != 0).any()]
    for s in used:
        market.STORE.ensure(s, bars=BARS, cut=t + market.BAR)
    ix = pd.date_range(end=t, periods=BARS, freq="4h")
    o4, c4 = (pd.DataFrame({s: market.STORE.data[s][f] for s in used}).reindex(ix).astype(float) for f in ("open", "close"))
    late = [s for s in used if W[s].iloc[-1] != 0 and not np.isfinite(c4[s].iloc[-1])]
    if len(late) > 3:
        raise RuntimeError(f"last 4h bar missing for {late}")
    X, out, scale = weights_4h(W[used], o4, c4)
    x = X.iloc[-1]
    log(f"[LEGS] bar {t} | {int((x > 0).sum())} long {x[x > 0].sum():.2f}x, {int((x < 0).sum())} short {-x[x < 0].sum():.2f}x | size x{scale:.2f} | stopped coins {sorted(out)}")
    return {s: float(v) for s, v in x.items() if abs(v) > 1e-9 and np.isfinite(c4[s].iloc[-1])}


def min_order(sym):
    f = (market.exchange_info().get(sym) or {}).get("filters") or {}
    return float((f.get("MIN_NOTIONAL") or {}).get("notional", 5) or 5)


def step(book, W, total, cfg, px, log):
    """Bring every leg position to its target. total = sizing capital of the whole wallet (set every Monday)."""
    cur = {l.symbol: l for l in book.lots(KIND)}
    if W is None:
        log(f"[LEGS] [ALERT] no targets this round -> {len(cur)} positions stay as they are")
        return
    small = []
    for s in sorted(set(W) | set(cur), key=lambda s: (abs(W.get(s, 0.0)) > 0, s)):      # closing first: frees margin
        p, lot, w = px.get(s), cur.get(s), W.get(s, 0.0)
        if not p:
            log(f"[LEGS] {s}: no price this round, left as it is")
            continue
        held = side_sign(lot.direction) * lot.amount if lot else 0.0
        dep = float(meta(lot).get("dep", 1.0)) if lot and held * w > 0 else 1.0             # opened before a deposit: old size until closed
        usd, least = w * cfg["size"] * total * dep, min_order(s) * 1.05                    # 5% spare: quantities are rounded down
        if held * w <= 0 and abs(usd) < least:                                             # a new position (or a turn) too small for Binance
            if w:
                small.append(f"{s} ${abs(usd):.2f} (needs ${least:.2f})")
            if held:
                book.set_target(s, KIND, 0.0, p, 0.0, "legs: out")
            continue
        book.set_target(s, KIND, usd / p, p, max(cfg["band"] * total, least), "legs: " + ("rebalance" if held else "new"))
    lots = book.lots(KIND)
    usd = lambda d: sum(l.amount * px.get(l.symbol, l.avg_entry_price) for l in lots if l.direction == d)
    log(f"[LEGS] {len(lots)} positions, long ${usd('LONG'):,.0f} short ${usd('SHORT'):,.0f} of ${total:,.0f}" + (f" | too small for Binance: {len(small)}" if small else ""))
    if small:
        log(f"[LEGS] NOT OPENED, below Binance's minimum order: {', '.join(small)}")
