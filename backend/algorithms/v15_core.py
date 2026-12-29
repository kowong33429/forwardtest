"""v15 strategy family (research repo C:/Project/research, lab/STRATEGY.md + lab/SMALL.md), ported to run on live Binance data.

Not an algorithm file itself (no get_target_allocations): algorithms/v15.py and algorithms/small_v10.py call run_portfolio()
with their own config. Formulas are copied from the research code (tools/strats.py, sleeves.py, flow.py, pump.py, ta.py,
system.py, events.py, tbt.py); comments name the research function each piece mirrors.

What it does every 4h bar (decided at the close of bar t, traded at the open of bar t+1, i.e. right now):
  Shorts on new Binance listings in 3 books (1/3 of capital each):
    book 1: bar-3 entry (limit +5%, else market at the next close) + re-short after -50%/+50% + news shorts
            (Upbit x1.5, OKX x1, Coinbase x0.5) + pyramid +0.5 after a 20% fall
    book 2: bar-6 entry          book 3: first bar 7..36 with 24h taker selling < -5%
    skip if the coin rose > 10% since its first open; x1.3 for genuinely new tokens (spot and futures launched together)
    exits: stop +30%, take profit -40%, trailing +40% from the lowest close, time 21 days (SMALL v10: 28 days)
  BNB long hedge = 75% of open listing-short notional.
  Long-side overlay: trend basket x0.75 (EMA BTC/ETH, Ichimoku + Turtle top-10, 30d momentum BTC/ETH), cross-coin
  momentum x0.25, hot-listing insurance, pump catcher x1.5, money flow x0.25.
  Risk: size from period-start equity (month; SMALL: week), monthly brake, v15 kill at -30% in a month.

NOT ported (needs the research training set): the ML filter on books 2-3 (STRATEGY.md "ตัวกรองที่ 2"). Research ran without
it until Jul 2021; expect slightly more losing book 2-3 trades than the backtest."""
import logging
import threading
import time
import numpy as np
import pandas as pd

from algorithms import legs_core, n2_core
from trading import market, memory, n2_sources, news, state
from trading import binance_futures as bf
from trading.lots import Book, meta, set_meta, side_sign

logger = logging.getLogger("V15")

# ---------------- constants (research values) ----------------
SL, TP, TRAIL = 0.30, 0.40, 0.40
LIMIT = 0.05
D1_MAX = 0.10
HEDGE_SYM, HEDGE_RATIO, HEDGE_BAND = "BNBUSDT", 0.75, 0.02
OV_BAND = 0.05
SAME_MULT = 1.3
NEWS_MULT = {"upbit": 1.5, "okx": 1.0, "coinbase": 0.5}
NEWS_MIN_AGE = {"upbit": 0, "okx": 3, "coinbase": 3}
PYR_ADD = 0.5
TRADE_KINDS = ("listing", "reshort", "news")
NEW_WINDOW_DAYS = 70          # coins listed this recently get their full history (re-short window is 42 days)
TOP_N, PUMP_MIN_QV = 150, 300_000

V15 = dict(name="V15", size=0.12, k=1.0, flow_w=0.25, max_hold=126, brake=[(0.10, 0.5), (0.15, 0.0)], kill=0.30,
           rebase="M", confident=None, max_gross=None, max_part=None, wealth=None, min_order=0.0)
# SMALL v10 = run_system(P, 'v15', k=2, brake 35/50, max_gross 3, confident_mult(news 4, listing 2, reshort 2), weekly sizing,
# liquidity cap 2%/3 of daily volume per book, wealth steps $20k x0.75 / $100k x0.5, hold 28 days) - research exp/e302.
SMALL_V10 = dict(name="SMALL V10", size=0.24, k=2.0, flow_w=0.5, max_hold=168, brake=[(0.35, 0.5), (0.50, 0.0)], kill=None,
                 rebase="W", confident=dict(news=4.0, listing=2.0, reshort=2.0, lvol=20.09050843586876, prem=-0.00111325),
                 max_gross=3.0, max_part=0.02 / 3, wealth=[(20000.0, 0.75), (100000.0, 0.5)], min_order=5.0)
# 50 + 50 (research e508-e511): SMALL v10 sized from half of the wallet, N2 from the other half; every V10 rule is the same
MIX_50_50 = dict(SMALL_V10, name="50 + 50", alloc=0.5, n2=n2_core.N2)
# 50 + 50 + legs (research e538 SV, e574): the same, plus two long / short legs of up to 1 x the wallet, and no smaller size above $20k / $100k (user, 28 Dec 2026)
MIX_LEGS = dict(MIX_50_50, name="50 + 50 + legs", legs=legs_core.LEGS, wealth=None)
SIDE_KINDS = n2_core.KINDS + legs_core.KINDS        # their coins must not change V10's lists


# =====================================================================================================================
# Research formulas (vectorised on a panel P = {field: DataFrame(index=4h bar open time, columns=symbols)})
# =====================================================================================================================
def _age_from_onboard(idx, cols, onb):
    """Bars since listing (1 = listing bar), from the listing date (research: notna().cumsum() over full history)."""
    o = np.array([onb.get(c, pd.NaT) for c in cols], dtype="datetime64[ns]")
    a = (idx.values[:, None] - o[None, :]) / np.timedelta64(4, "h")
    return pd.DataFrame(np.floor(a) + 1, index=idx, columns=cols)


def universe(P, onb, top=30, lookback_days=30, min_age_days=60):            # tools/feat.universe
    qv = P["qvol"].rolling(lookback_days * 6, min_periods=lookback_days * 3).mean()
    age = _age_from_onboard(qv.index, qv.columns, onb)
    qv = qv.where(age >= min_age_days * 6)
    return qv.rank(axis=1, ascending=False) <= top


def _hold(entry_long, exit_long, entry_short=None, exit_short=None):          # tools/ta._hold
    st = pd.DataFrame(np.nan, index=entry_long.index, columns=entry_long.columns)
    st[exit_long.fillna(False)] = 0.0
    if exit_short is not None:
        st[exit_short.fillna(False)] = 0.0
    st[entry_long.fillna(False)] = 1.0
    if entry_short is not None:
        st[entry_short.fillna(False)] = -1.0
    return st.ffill().fillna(0.0)


def ichimoku(P, t=9, k=26, sb=52):                                           # tools/ta.ichimoku
    h, l, c = P["high"], P["low"], P["close"]
    ten = (h.rolling(t).max() + l.rolling(t).min()) / 2
    kij = (h.rolling(k).max() + l.rolling(k).min()) / 2
    sa = ((ten + kij) / 2).shift(k)
    sbb = ((h.rolling(sb).max() + l.rolling(sb).min()) / 2).shift(k)
    top = np.maximum(sa, sbb); bot = np.minimum(sa, sbb)
    return _hold((c > top) & (ten > kij), c < bot, (c < bot) & (ten < kij), c > top)


def turtle(P, ne=20 * 6, nx=10 * 6):                                         # tools/ta.turtle
    c, h, l = P["close"], P["high"], P["low"]
    return _hold(c > h.rolling(ne).max().shift(1), c < l.rolling(nx).min().shift(1),
                 c < l.rolling(ne).min().shift(1), c > h.rolling(nx).max().shift(1))


def tsmom(P, lb=30 * 6):                                                     # tools/ta.tsmom
    c = P["close"]
    return np.sign(c / c.shift(lb) - 1)


def xs_mom_weekly(P, mask, lb=7 * 6, n=3, skip=0):                           # tools/ta.xs_mom_weekly
    c = P["close"]
    r = (c.shift(skip) / c.shift(lb) - 1).where(mask)
    hi = r.rank(axis=1, ascending=False) <= n
    lo = r.rank(axis=1) <= n
    s = hi.astype(float) - lo.astype(float)
    keep = pd.Series((c.index.dayofweek == 0) & (c.index.hour == 0), index=c.index)
    return s.where(keep, np.nan).ffill().fillna(0)


def ens_trend(P, syms=("BTCUSDT", "ETHUSDT"), ann_vol=0.3, spans=(12, 24, 48, 96, 192, 384), long_only=True, cap=2.0):  # tools/strats
    c = P["close"][list(syms)]
    v = np.log(c).diff().rolling(180, min_periods=90).std()
    s = sum(np.sign(c - c.ewm(span=sp).mean()) for sp in spans) / len(spans)
    if long_only:
        s = s.clip(lower=0)
    return (s * ann_vol / np.sqrt(2190) / v / np.sqrt(len(syms))).clip(-cap, cap).fillna(0)


def add(*ws):                                                                # tools/sleeves.add
    cols = sorted(set().union(*[w.columns for w in ws]))
    return sum(w.reindex(columns=cols, fill_value=0).fillna(0) for w in ws)


def build(P, onb):                                                           # tools/sleeves.build(kalman=False)
    U10 = universe(P, onb, top=10, min_age_days=180)
    syms = U10.columns[U10.any()].tolist()
    Ps = {k: v[syms] for k, v in P.items()}
    U10 = U10[syms]
    vol = np.log(Ps["close"]).diff().rolling(180, min_periods=90).std()

    def vt(s, cols=None):
        if cols:
            s = s[cols]; v = vol[cols]; n = len(cols)
        else:
            s = s.where(U10, 0); v = vol; n = U10.sum(1).clip(lower=1).to_numpy()[:, None]
        return (s * 0.2 / np.sqrt(2190) / v / np.sqrt(n)).clip(-2, 2).fillna(0)
    T = {"ens": ens_trend(P, ann_vol=0.2),
         "ichi": vt(ichimoku(Ps).clip(lower=0)),
         "turtle": vt(turtle(Ps).clip(lower=0)),
         "tsmom": vt(tsmom(Ps).clip(lower=0), ["BTCUSDT", "ETHUSDT"])}
    Tmix = add(*[w / len(T) for w in T.values()]) * 1.6
    U20 = universe(P, onb, top=20, min_age_days=90)
    X = xs_mom_weekly(P, U20, 14 * 6, 5) / 10
    xr = (X.shift(1) * P["close"].pct_change(fill_method=None)).sum(1)
    xv = xr.rolling(1080, min_periods=360).std() * np.sqrt(2190)
    X = X.mul((0.2 / xv).clip(upper=1.5).fillna(0.5), axis=0)
    return Tmix, X


def trail_state(entry, close, trail=0.2, max_bars=None):                     # tools/hedgecheck.trail_state
    E = entry.fillna(False).to_numpy(dtype=bool); C = close.to_numpy()
    T, N = E.shape
    out = np.zeros((T, N)); peak = np.full(N, np.nan); held = np.zeros(N, int); on = np.zeros(N, bool)
    for t in range(T):
        c = C[t]
        new = E[t] & ~on & ~np.isnan(c)
        on |= new; peak = np.where(new, c, peak); held = np.where(new, 0, held)
        peak = np.where(on, np.fmax(peak, c), peak)
        stop = on & ((c < peak * (1 - trail)) | np.isnan(c))
        if max_bars is not None:
            stop |= on & (held >= max_bars)
        on &= ~stop
        out[t] = on; held = held + on
    return pd.DataFrame(out, index=close.index, columns=close.columns)


def hot_listings(P, new, trail=0.2, size=0.05):                              # tools/sleeves.hot_listings
    c, o = P["close"], P["open"]
    new = [s for s in new if s in c.columns]
    cn = c[new]; age = cn.notna().cumsum().where(cn.notna())
    d1 = cn / o[new].where(age == 1).ffill() - 1
    return (trail_state((age == 6) & (d1 > 0.10), cn, trail, 126) * size).reindex(columns=c.columns, fill_value=0)


def pump_scores(P, onb):                                                     # tools/pump.features + rule_scores
    c, h, l, q = P["close"], P["high"], P["low"], P["qvol"]
    days = c.index[c.index.hour == 0]
    day = lambda x: x.loc[days]                                              # only these rows are ranked: every full-size table is dropped at once (512 MB server)
    age_days = day(_age_from_onboard(c.index, c.columns, onb) / 6).astype("float32")
    ok = day(q.rolling(42).mean() > 1e6 / 6) & (age_days >= 30) & day(np.log1p(q.rolling(180, min_periods=60).mean()).notna())
    r = lambda f, sgn: sgn * f.astype("float32").where(ok).rank(axis=1, pct=True)
    s = r(day(np.log(c).diff().rolling(180, min_periods=60).std()), 1)       # vol30
    s = s + r(age_days, -1)
    s = s + r((day(h.rolling(42).max()) / day(l.rolling(42).min())) / (day(h.rolling(360).max()) / day(l.rolling(360).min())), -1)      # range_squeeze
    s = s + r(day(c) / day(h.rolling(540, min_periods=120).max()) - 1, -1)   # from_high90
    return s + r(np.log(day((q / P["trades"].replace(0, np.nan)).rolling(42).mean())), -1)                                              # avg_trade


def pump_sleeve(P, onb, k=5, trail=0.35, max_bars=360, size=0.03):           # tools/sleeves.pump_sleeve
    c = P["close"]
    mondays = pd.Series((c.index.dayofweek == 0) & (c.index.hour == 0), index=c.index)
    S = pump_scores(P, onb)
    pk = S.reindex(index=c.index, columns=c.columns).where(mondays).rank(axis=1, ascending=False) <= k
    return trail_state(pk.fillna(False), c, trail, max_bars) * size


def ls_weights(score, mask, n_long, n_short, vol_=None, gross=1.0):          # tools/xs.ls_weights
    s = score.where(mask)
    L = (s.rank(axis=1, ascending=False) <= n_long).astype(float)
    S = (s.rank(axis=1, ascending=True) <= n_short).astype(float)
    if vol_ is not None:
        iv = 1 / vol_.where(mask)
        L = L * iv; S = S * iv
    L = L.div(L.sum(1).replace(0, np.nan), axis=0).fillna(0)
    S = S.div(S.sum(1).replace(0, np.nan), axis=0).fillna(0)
    return L * gross / 2 - S * gross / 2


def flow_sleeve(P, onb, top=100, n=10, look=7):                              # tools/flow.flow_sleeve('netflow7')
    c, q = P["close"], P["qvol"]
    U = universe(P, onb, top=top, min_age_days=60)
    vs = lambda x, d: x.rolling(d * 6, min_periods=d * 3).sum()
    s = vs(2 * P["taker_buy_quote"].reindex_like(q) - q, look) / vs(q, 30)
    vol = np.log(c).diff().rolling(180, min_periods=60).std()
    W = ls_weights(s, U, n, n, vol_=vol, gross=1.0)
    keep = pd.Series((c.index.dayofweek == 6) & (c.index.hour == 20), index=c.index)
    return W.where(keep).ffill().fillna(0)


def overlay_core(P, onb, new):
    """v6 overlay = trend basket x0.75 + XS momentum x0.25 + hot-listing insurance + pump catcher x1.5 (system.v6_overlay)."""
    Tmix, X = build(P, onb)
    return add(Tmix * 0.75, X * 0.25, hot_listings(P, new), pump_sleeve(P, onb) * 1.5)


def listing_signals(P, new, t):
    """Listing-short / re-short / pyramid signals for the bar t (all new coins). Mirrors strats.listing_short (bars 3, 6),
    system.flow_entries, system.reshort_entries, system.pyramid_signal."""
    c, o, q, tb = P["close"], P["open"], P["qvol"], P["taker_buy_quote"]
    new = [s for s in new if s in c.columns]
    out = dict(e3=[], e6=[], flow=[], reshort=[], pyramid=[])
    if not new:
        return out
    cn, on = c[new], o[new]
    age = cn.notna().cumsum().where(cn.notna())
    first_open = on.where(age == 1).ffill()
    d1 = cn / first_open - 1
    at = lambda df: df.loc[t]
    for d, key in ((3, "e3"), (6, "e6")):
        hit = (at(age) == d) & (at(d1) <= D1_MAX)
        out[key] = hit[hit].index.tolist()
    # flow tranche: first bar 7..36 where 24h taker imbalance < -5%, day-1 return (close of bar 6) <= 10%
    d16 = (cn.where(age == 6) / first_open.where(age == 6) - 1).ffill()
    imb6 = (2 * tb[new] - q[new]).rolling(6).sum() / q[new].rolling(6).sum()
    cond = (age >= 7) & (age <= 36) & (imb6 < -0.05) & (d16 <= 0.10)
    f = cond & (cond.cumsum() == 1)
    out["flow"] = f.loc[t][f.loc[t]].index.tolist()
    ref = on.where(age == 4).ffill()
    low = cn.where(age >= 4).cummin()
    s = (low <= ref * 0.5) & (cn >= low * 1.5)
    rs = s & ~s.shift(1, fill_value=False) & (age <= 252)
    out["reshort"] = rs.loc[t][rs.loc[t]].index.tolist()
    s2 = (cn <= ref * 0.8) & (age > 4) & (age <= 126)
    py = s2 & ~s2.shift(1, fill_value=False)
    out["pyramid"] = py.loc[t][py.loc[t]].index.tolist()
    return out


# =====================================================================================================================
# Live signal snapshot for the last closed bar (shared by every portfolio; computed once per bar)
# =====================================================================================================================
_SIG = {"bar": None, "data": None}
_SIG_LOCK = threading.Lock()


def _held_symbols(db):
    from database import FuturesPosition
    return {r.symbol for r in db.query(FuturesPosition.symbol).filter(FuturesPosition.lot_kind.isnot(None),
                                                                     FuturesPosition.lot_kind.notin_(SIDE_KINDS)).all()}      # N2's coins must not change V10's lists


def _n2_symbols(db):
    from database import FuturesPosition
    return {r.symbol for r in db.query(FuturesPosition.symbol).filter(FuturesPosition.lot_kind.in_(SIDE_KINDS)).all()}


def n2_events(db, S, perps, t, log):
    """Listings of all 7 exchanges in the last bars, for N2. A problem here never stops V10."""
    out = []
    try:
        for e in n2_sources.recent(S, n2_sources.refresh(db, market.now(), log), t, n2_core.CATCH_UP):
            sym = match_perp(e["base"], perps)
            if sym and sym != n2_core.BTC:
                out.append(dict(e, sym=sym, age=(e["t"] - perps[sym]["onboard"]).days))
    except Exception as e:
        db.rollback()
        log(f"[N2] [ALERT] listing news not read: {type(e).__name__}: {e}")
    return out


def legs_targets(db, t, log):
    """Targets of the two legs, or None. Only worked out while a portfolio uses them; a problem here never stops V10 or N2."""
    from database import Portfolio
    try:
        if not db.query(Portfolio).filter(Portfolio.file_name == "mix_50_50_legs.py", Portfolio.is_deleted == 0).count():
            return None
        return legs_core.targets(t, log)
    except Exception as e:
        db.rollback()
        log(f"[LEGS] [ALERT] targets not worked out: {type(e).__name__}: {e}")
        return None


def match_perp(base, perps):                                                 # tools/events.match_perp
    return next((x for x in (f"{base}USDT", f"1000{base}USDT", f"1000000{base}USDT") if x in perps), None)


def snapshot(db, symbols=None, log=print):
    """Everything the strategy needs for the last closed bar t. `symbols` forces the coin set (signal check / replay)."""
    cut = market.now().floor("4h")          # bar in progress (excluded); fixed for the whole snapshot
    expect = cut - market.BAR
    with _SIG_LOCK:
        if _SIG["bar"] == expect and _SIG["data"] is not None and symbols is None:
            return _SIG["data"]
        if symbols is None:
            _SIG.update(bar=None, data=None)        # last round's bars go before the new ones are loaded, not after
            memory.trim()
        perps = market.exchange_info()
        onb = {s: i["onboard"] for s, i in perps.items()}
        new = [s for s, i in perps.items() if i["onboard"] >= market.now() - pd.Timedelta(days=NEW_WINDOW_DAYS)]
        if symbols is None:
            qv = market.tickers_24h()
            ranked = sorted([s for s in perps if s in qv], key=lambda s: -qv[s])
            core = set(ranked[:TOP_N]) | {"BTCUSDT", "ETHUSDT", HEDGE_SYM}
            pump = {s for s in perps if qv.get(s, 0) >= PUMP_MIN_QV} - core
            held = _held_symbols(db) & set(perps)
        else:
            core, pump, held = set(symbols) | {"BTCUSDT", "ETHUSDT", HEDGE_SYM}, set(), set()
        log(f"[DATA] loading 4h bars: {len(core)} core, {len(pump)} pump candidates, {len(new)} new listings, {len(held)} held")
        for s in new:
            market.STORE.ensure(s, since=onb[s].floor("4h"), cut=cut)
        for s in core:
            market.STORE.ensure(s, bars=1500, cut=cut)
        for s in (pump | held) - core - set(new):
            market.STORE.ensure(s, bars=1000, cut=cut)
        syms = sorted(core | pump | held | set(new))
        P = market.STORE.panel(syms)
        P = {k: v.loc[v.index < cut] for k, v in P.items()}
        P = {k: v.loc[v.index >= v.index[-1] - 1500 * market.BAR] for k, v in P.items()}
        t = P["close"].index[-1]
        ok = t == expect and np.isfinite(P["close"].at[t, "BTCUSDT"]) and np.isfinite(P["close"].at[t, HEDGE_SYM])
        W = overlay_core(P, onb, new).loc[t]
        F = flow_sleeve(P, onb).loc[t]
        sig = listing_signals(P, new, t)
        S = news.refresh(db, market.now()) if symbols is None else (state.get(db, news.KEY, default={}) or {})
        if symbols is None:
            log(f"[NEWS] {news.summary()}")
        ev = []
        for e in news.events_in_bar(S, t):
            sym = match_perp(e["base"], perps)
            if sym is None or sym not in P["close"].columns or not np.isfinite(P["close"].at[t, sym]):
                continue
            if (e["t"] - onb[sym]).days < NEWS_MIN_AGE[e["source"]]:
                continue
            ev.append(dict(e, sym=sym))
        adv = (P["qvol"].rolling(18, min_periods=1).mean() * 6).loc[t]
        lvol = np.log(P["qvol"].iloc[-6:].sum(min_count=1) + 1)
        n2ev = n2_events(db, S, perps, t, log) if symbols is None else []
        close_t = {sym: float(df["close"].iloc[-1]) for sym, df in market.STORE.data.items() if sym in P["close"].columns and len(df) and df.index[-1] == t}
        data = dict(bar=t, ok=bool(ok), close=close_t, W={k: float(v) for k, v in W[W.abs() > 1e-9].items()},
                    F={k: float(v) for k, v in F[F.abs() > 1e-9].items()}, sig=sig, news=ev, adv={k: float(v) for k, v in adv.items()}, lvol={k: float(v) for k, v in lvol.items()}, onb=onb,
                    bars={s: market.STORE.data[s] for s in syms if s in market.STORE.data}, base={s: perps[s]["base"] for s in perps})
        if symbols is None:                         # bars and prices of N2's coins, beside (not in) the panel V10 ranks on
            data["legs"] = legs_targets(db, t, log) if ok else None
            for s in (_n2_symbols(db) | {e["sym"] for e in n2ev} | set(data["legs"] or {})) - set(syms):
                if s in perps:
                    market.STORE.ensure(s, bars=200, cut=cut)
                    df = market.STORE.data.get(s)
                    if df is not None and len(df):
                        data["bars"][s] = df
                        if df.index[-1] == t:
                            data["close"][s] = float(df["close"].iloc[-1])
        data["n2"] = n2ev
        del P
        memory.trim()
        if symbols is None and memory.report():
            log(f"[MEMORY] {memory.report()} (server limit 512 MB)")
        if symbols is None:
            _SIG.update(bar=expect, data=data)
        log(f"[SIGNALS] bar {t} ok={ok} | listing e3 {sig['e3']} e6 {sig['e6']} flow {sig['flow']} re-short {sig['reshort']} "
            f"pyramid {sig['pyramid']} | news {[(e['source'], e['sym']) for e in ev]} | overlay {len(data['W'])} coins, flow {len(data['F'])}")
        return data


def spot_group_same(db, sym, base, onboard):
    """system.spot_group == 'same': Binance spot opened <= 3 days before the futures listing and not > 12h after it."""
    cache = state.get(db, "spot_first", default={}) or {}
    if sym not in cache:
        t = market.spot_first_trade(base)
        cache[sym] = t.isoformat() if t is not None else None
        state.put(db, "spot_first", cache)
    if cache[sym] is None:
        return False
    lag = (onboard - pd.Timestamp(cache[sym])).total_seconds() / 86400
    return -0.5 <= lag <= 3


# =====================================================================================================================
# Per-portfolio execution (mirrors tools/tbt.run + multibook, at portfolio level)
# =====================================================================================================================
def _period_keys(t):
    iso = t.isocalendar()
    return f"{t.year}-{t.month:02d}", f"{iso[0]}-W{iso[1]:02d}"


def _process_bars(book, lot, bars, last_bar, upto, real, log, trail=True):
    """Paper: intrabar stop / take-profit per bar, then trailing + bars-held at the close (tbt.run order).
    Real: the exchange handles SL/TP; we only update bars held and the trailing stop (moving the exchange order)."""
    m = meta(lot)
    if bars is None or bars.empty:
        return True
    rows = bars[(bars.index > pd.Timestamp(last_bar)) & (bars.index <= upto)] if last_bar else bars[bars.index == upto]
    s = side_sign(lot.direction)
    for ts, b in rows.iterrows():
        if not real:
            fresh = m.get("fresh") and pd.Timestamp(m.get("fresh_bar")) == ts
            lo, hi = (b.close, b.close) if fresh else (b.low, b.high)
            if s < 0:
                if lot.sl and hi >= lot.sl:
                    set_meta(lot, m); book.close(lot, lot.sl * (1 + 0.002), f"STOP LOSS (+{SL:.0%} / trailing)"); return False
                if lot.tp and lo <= lot.tp:
                    set_meta(lot, m); book.close(lot, lot.tp, f"TAKE PROFIT (-{TP:.0%})"); return False
            else:
                if lot.sl and lo <= lot.sl:
                    set_meta(lot, m); book.close(lot, lot.sl * (1 - 0.002), "STOP LOSS"); return False
                if lot.tp and hi >= lot.tp:
                    set_meta(lot, m); book.close(lot, lot.tp, "TAKE PROFIT"); return False
        m["held"] = int(m.get("held", 0)) + 1
        if s < 0:
            m["best"] = min(float(m.get("best", b.close)), b.close)
            ns = m["best"] * (1 + TRAIL)
        else:
            m["best"] = max(float(m.get("best", b.close)), b.close)
            ns = m["best"] * (1 - TRAIL)
        new_sl = ns if lot.sl is None else (min(lot.sl, ns) if s < 0 else max(lot.sl, ns))
        if trail and (lot.sl is None or abs(new_sl - lot.sl) > 1e-12):
            if real and lot.sl is not None and abs(new_sl / lot.sl - 1) < 0.001:
                pass                      # avoid churning the exchange order for < 0.1% moves
            else:
                set_meta(lot, m)
                book.move_stop(lot, new_sl)
                m = meta(lot)
                if lot not in book.db:   # closed because the stop could not be restored
                    return False
    set_meta(lot, m)
    return True


_PLOCKS, _PLOCKS_GUARD = {}, threading.Lock()
ORDER_FILES = ("v15.py", "small_v10.py", "mix_50_50.py", "mix_50_50_legs.py")


def _plock(pid):
    """One lock per portfolio: the 4h tick and the 20 s guard must never touch the same orders at the same time."""
    with _PLOCKS_GUARD:
        return _PLOCKS.setdefault(pid, threading.RLock())


def _real_portfolios(db):
    from database import Portfolio
    return db.query(Portfolio).filter(Portfolio.execution_type == "real", Portfolio.is_deleted == 0, Portfolio.file_name.in_(ORDER_FILES)).all()


def _save(db, portfolio, st, commit=True):
    state.put(db, "v15", st, portfolio.id, commit=commit)


def sync_pending(book, st, pnd, final, price=None, enter=True):
    """Real mode: bring one resting book-1 limit entry up to date. Every filled piece becomes a protected lot at once.
    final=True (its bar is over): cancel what is left and sell the rest at market. `pnd` leaves st["pending"] only in the same
    commit that books its last step, so no restart or lost connection can repeat or forget it.
    enter=False: only cancel, do not sell the rest at market."""
    db, sym, cid = book.db, pnd["sym"], pnd.get("cid")
    from database import FuturesPosition
    oid = pnd.get("order_id")
    q = lambda: bf.query_order(sym, oid, cid)

    def forget():
        st["pending"] = [x for x in st.get("pending", []) if x is not pnd]

    try:
        try:
            o = q()
        except bf.BinanceError as e:
            if e.code not in bf.NOT_FOUND or time.time() - float(pnd.get("t") or 0) < 15:
                raise
            o = {"status": "REJECTED", "executedQty": 0}          # the limit order never reached Binance
        if final and o.get("status") not in bf.FINAL:
            bf.cancel_order(sym, oid, cid)
            o = q()
            if o.get("status") not in bf.FINAL:
                book.log(f"[REAL] limit order of {sym} is not cancelled yet ({o.get('status')}) -> next try in seconds")
                return
    except bf.BinanceError as e:
        book.log(f"[REAL] limit order check {sym} failed: {e} -> next try in seconds")
        return
    filled, booked = float(o.get("executedQty", 0) or 0), float(pnd.get("booked") or 0)
    done = o.get("status") == "FILLED"
    lot = db.get(FuturesPosition, pnd["lot_id"]) if pnd.get("lot_id") else None
    if filled > booked * (1 + 1e-9) + 1e-12:
        avg = float(o.get("avgPrice") or 0) or pnd["limit"]
        qty = filled - booked
        px_ = (avg * filled - float(pnd.get("avg") or 0) * booked) / qty

        def booked_now(l):
            pnd.update(booked=filled, avg=avg, lot_id=l.id)
            if done:
                forget()
            _save(db, book.p, st, commit=False)
        why = pnd["reason"] + " (limit +5%)"
        if lot is None:
            extra = dict(pnd["extra"], last_bar=pnd["bar"])
            lot = book._new_lot(sym, "SHORT", qty, px_, pnd["kind"], 1, SL, TP, extra, why, str(o.get("orderId") or oid), with_state=booked_now)
        elif not book._apply_add(lot, qty, px_, why, str(o.get("orderId") or oid), None, [SL, TP], booked_now):
            lot = None
    elif done:
        forget()
        _save(db, book.p, st)
    if done or not final:
        return
    rest, price = pnd["qty"] - filled, price or pnd["limit"]

    def drop():
        forget()
        _save(db, book.p, st, commit=False)
    if not enter or (pnd.get("lot_id") and lot is None):      # or the filled part is already closed again (stop): do not re-enter
        drop(); db.commit()
        return
    try:
        rq = bf.round_qty(sym, rest, price)
    except (bf.TooSmall, bf.BinanceError) as e:
        book.log(f"[REAL] rest of limit entry {sym} not filled: {e}")
        drop(); db.commit()
        return
    if lot is not None:
        book.add_qty(lot, rq, price, pnd["reason"] + " (rest of limit -> market)", [SL, TP], with_state=drop)
    else:
        book.open_qty(sym, "SHORT", rq, price, pnd["kind"], 1, SL, TP, dict(pnd["extra"], last_bar=pnd["bar"]),
                      pnd["reason"] + " (limit missed -> market)", with_state=drop)


def sync_funding(book, st):
    """Real mode: add the funding Binance really paid / charged to the bot's balance (shorts on new coins can pay a lot).
    Funding is per account, so this is only done while one real portfolio uses it. The first run goes back to the portfolio's start."""
    from database import FuturesTrade
    db, p = book.db, book.p
    if len(_real_portfolios(db)) != 1:
        book.log("[FUNDING] several real portfolios share the Binance account -> funding is not booked")
        return
    f = state.get(db, "funding", p.id, default=None)
    if f is None:
        born = pd.Timestamp(p.created_at) - pd.Timedelta(hours=7) if p.created_at else pd.Timestamp.utcnow().tz_localize(None)
        f = dict(since=int(max(born, pd.Timestamp.utcnow().tz_localize(None) - pd.Timedelta(days=85)).timestamp() * 1000), seen=[], total=0.0)
    try:
        rows = bf.funding_income(f["since"])
    except bf.BinanceError as e:
        book.log(f"[FUNDING] not available now: {e}")
        return
    ours = {s for (s,) in db.query(FuturesTrade.symbol).filter(FuturesTrade.portfolio_id == p.id).distinct()}
    seen = set(f["seen"])
    new = [x for x in rows if str(x["tranId"]) not in seen and x["symbol"] in ours]
    amt = sum(float(x["income"]) for x in new)
    if rows:                                        # keep a 2-day overlap: late records are still found, tranId avoids doubles
        f["since"] = max(f["since"], max(int(x["time"]) for x in rows) - 2 * 86400 * 1000)
    f["seen"] = [str(x["tranId"]) for x in rows if int(x["time"]) >= f["since"]]
    f["total"] = float(f["total"]) + amt
    p.balance_usd += amt
    state.put(db, "funding", f, p.id, commit=False)
    db.commit()
    if new:
        book.log(f"[FUNDING] {len(new)} payments, ${amt:+,.2f} (total ${f['total']:+,.2f})")


def sync_deposits(book, st, px):
    """Real mode: money the user moved into / out of the Binance futures wallet (USDT) becomes part of the bot's balance, and NEW
    trades are sized from it at once instead of next Monday. Trades already open are left alone: each keeps a factor ("dep" in its meta)
    that cancels the transfer until it is closed, so they follow the same rules at their old size. No signal, entry or exit rule changes.
    Sizing capital and month start move by the same factor as the equity, so the brake still sees only trading results (e485).
    The first run only starts watching: transfers made before it are never counted."""
    db, p = book.db, book.p
    if len(_real_portfolios(db)) != 1:
        return                                      # one Binance account, several portfolios: whose money is it?
    f = state.get(db, "deposits", p.id, default=None)
    if f is None:
        state.put(db, "deposits", dict(since=int(pd.Timestamp.utcnow().timestamp() * 1000), seen=[], total=0.0), p.id)
        book.log("[DEPOSIT] now watching transfers; money moved from now on is counted")
        return
    try:
        rows = bf.funding_income(f["since"], kind="TRANSFER")
        new = [x for x in rows if str(x["tranId"]) not in set(f["seen"]) and x.get("asset") == "USDT"]
        if not new:
            return
        amt = sum(float(x["income"]) for x in new)
        wallet = float(bf.account().get("totalMarginBalance") or 0)
    except bf.BinanceError as e:
        book.log(f"[DEPOSIT] not available now: {e}")
        return
    eq = book.equity(px)
    if eq <= 0 or eq + amt <= 0 or eq + amt > wallet * 1.05:      # never size from money that is not on Binance; tried again next round
        book.log(f"[ALERT] transfer ${amt:+,.2f} NOT counted: bot ${eq:,.2f}, Binance ${wallet:,.2f} -> please check by hand")
        return
    k = (eq + amt) / eq
    p.balance_usd += amt
    p.initial_balance = float(p.initial_balance or 0) + amt       # money put in: only used to show profit on the web page
    for key in ("cap", "mcap"):
        if st.get(key):
            st[key] = float(st[key]) * k
    lots = book.lots()
    for l in lots:                                  # open trades keep their old size: capital x k, their own factor / k
        m = meta(l)
        m["dep"] = float(m.get("dep", 1.0)) / k
        set_meta(l, m)
    lev = sum(l.amount * px.get(l.symbol, l.avg_entry_price) for l in lots) / (eq + amt)
    f["since"] = max(f["since"], max(int(x["time"]) for x in rows) - 2 * 86400 * 1000)
    f["seen"] = [str(x["tranId"]) for x in rows if int(x["time"]) >= f["since"]]
    f["total"] = float(f["total"]) + amt
    state.put(db, "deposits", f, p.id, commit=False)
    _save(db, p, st, commit=False)
    db.commit()                                     # balance, sizing capital and "already counted" change together or not at all
    book.log(f"[DEPOSIT] {len(new)} transfer(s) ${amt:+,.2f} counted (total ${f['total']:+,.2f}) | equity ${eq:,.2f} -> ${eq + amt:,.2f} | capital for new trades ${float(st.get('cap') or 0):,.2f} | open trades unchanged = {lev:.1f}x the money")
    if amt < 0 and lev > 2:
        book.log(f"[ALERT] after this withdrawal the open trades are {lev:.1f}x the money left -> liquidation risk, consider closing some")


def guard(db, log=logger.info):
    """Runs every 20 s. Real portfolios only (paused ones too: their positions still need stops): finds fills of resting
    limit entries and protects them, finishes orders whose answer was lost, puts back missing stops, cancels resting entries of a
    paused portfolio. Opens no new signals."""
    if not bf.configured():
        return
    for p in _real_portfolios(db):
        lock = _plock(p.id)
        if not lock.acquire(blocking=False):
            continue                                # the 4h tick is working on it
        try:
            db.expire_all()
            book = Book(db, p, True, lambda m, n=p.algorithm_name: log(f"  [{n}] {m}"))
            st = state.get(db, "v15", p.id, default={}) or {}
            book.resolve_intents()
            for pnd in list(st.get("pending", [])):
                # normally the 4h tick ends an entry; here only if that failed (10 min late), or if the user paused the portfolio.
                # More than one bar late: the signal is old, so cancel without entering.
                late = market.now() - (pd.Timestamp(pnd["bar"]) + market.BAR)
                sync_pending(book, st, pnd, final=bool(p.is_paused) or late > pd.Timedelta(minutes=10),
                             enter=not p.is_paused and late < market.BAR)
            book.heal_protection()
            book.cancel_stale()
        except Exception as e:
            db.rollback()
            log(f"  [GUARD] portfolio {p.id}: {type(e).__name__}: {e}")
        finally:
            lock.release()


def run_portfolio(db, portfolio, cfg, log=print):
    real = getattr(portfolio, "execution_type", "paper") == "real"
    if real:
        if not bf.configured():
            log("[REAL] BINANCE_API_KEY / BINANCE_API_SECRET missing -> no trading this tick")
            return {"status": "skipped", "reason": "no Binance keys"}
        try:
            bf.ensure_setup()
        except bf.BinanceError as e:
            log(f"[REAL] account setup failed (Hedge Mode is required): {e} -> no trading this tick")
            return {"status": "skipped", "reason": str(e)}

    snap = snapshot(db, log=log)                    # slow (market data): not under the lock, so the guard keeps working
    with _plock(portfolio.id):
        db.expire_all()                             # the guard may have booked something in the meantime
        return _run_locked(db, portfolio, cfg, log, real, snap)


def _run_locked(db, portfolio, cfg, log, real, snap):
    t = snap["bar"]
    px = snap["close"]
    book = Book(db, portfolio, real, log)
    st = state.get(db, "v15", portfolio.id, default={}) or {}
    summary = {"bar": str(t), "opened": [], "closed": [], "signals": snap["sig"], "news": snap["news"]}

    # 1) pending book-1 limit entries from the previous bar (tbt entry_limit: hit -> limit price, else market at the close)
    if real:
        book.resolve_intents()
    waiting = []                                    # limit orders of the bar in progress (a manual tick inside the bar): leave them
    for pnd in list(st.get("pending", [])):
        sym = pnd["sym"]
        if real:
            known = {l.id for l in book.lots(TRADE_KINDS)}
            sync_pending(book, st, pnd, final=pd.Timestamp(pnd["bar"]) <= t, price=px.get(sym))
            if any(l.id not in known for l in book.lots(TRADE_KINDS)):
                summary["opened"].append(sym)
            continue
        if pd.Timestamp(pnd["bar"]) > t:
            waiting.append(pnd)
            continue
        bars = snap["bars"].get(sym)
        bar = bars.loc[pd.Timestamp(pnd["bar"])] if bars is not None and pd.Timestamp(pnd["bar"]) in bars.index else None
        lot = None
        if bar is not None:
            lim = pnd["limit"]
            if bar.high >= lim:
                lot = book._new_lot(sym, "SHORT", pnd["notional"] / lim, lim, pnd["kind"], 1, SL, TP, pnd["extra"], pnd["reason"] + " (limit +5% filled)", None)
                if lot is not None:
                    m = meta(lot); m["last_bar"] = str(pd.Timestamp(pnd["bar"]) - market.BAR); set_meta(lot, m)
            else:
                c = bar.close
                lot = book._new_lot(sym, "SHORT", pnd["notional"] / c, c, pnd["kind"], 1, SL, TP,
                                    dict(pnd["extra"], fresh=True, fresh_bar=pnd["bar"]), pnd["reason"] + " (limit missed -> close)", None)
                if lot is not None:
                    m = meta(lot); m["last_bar"] = str(pd.Timestamp(pnd["bar"]) - market.BAR); set_meta(lot, m)
        if lot is not None:
            summary["opened"].append(sym)
        db.commit()
    if not real:
        st["pending"] = waiting
    _save(db, portfolio, st)

    # 2) exchange-side exits (real), then bar-by-bar exits / trailing for trade lots
    book.reconcile_real(px)
    if real:
        sync_funding(book, st)
        sync_deposits(book, st, px)
        others = [l for p in _real_portfolios(db) if p.id != portfolio.id for l in Book(db, p, True, log).lots()]
        book.check_positions(px, others)
    for lot in book.lots(TRADE_KINDS):
        m = meta(lot)
        last = m.get("last_bar") or st.get("last_bar")
        if _process_bars(book, lot, snap["bars"].get(lot.symbol), last, t, real, log):
            m = meta(lot); m["last_bar"] = str(t); set_meta(lot, m)
    for lot in book.lots(n2_core.KIND):             # N2: fixed stop and target, no trailing
        if _process_bars(book, lot, snap["bars"].get(lot.symbol), meta(lot).get("last_bar"), t, real, log, trail=False):
            m = meta(lot); m["last_bar"] = str(t); set_meta(lot, m)
    db.commit()

    if st.get("last_bar") == str(t):                # this bar was traded already (manual tick): never enter the same signals twice
        log("[TICK] this bar is already done -> only checked orders and stops")
        _save(db, portfolio, st)
        return summary

    # 3) capital for sizing (period start), brake, kill
    eq = book.equity(px)
    mk, wk = _period_keys(t)
    if st.get("month") != mk:
        st["month"], st["mcap"] = mk, eq
    pk = wk if cfg["rebase"] == "W" else mk
    if st.get("period") != pk:
        st["period"], st["cap"] = pk, eq
    cap, mcap = float(st["cap"]), float(st["mcap"])
    bm = 1.0
    mtd = eq / mcap - 1 if mcap > 0 else 0.0
    for lvl, mult in cfg["brake"]:
        if mtd <= -lvl:
            bm = min(bm, mult)
    if cfg.get("wealth"):
        bm *= min([m for lv, m in cfg["wealth"] if cap >= lv] or [1.0])
    log(f"[RISK] equity ${eq:,.2f} | sizing capital ${cap:,.2f} ({pk}) | month start ${mcap:,.2f} ({mtd:+.1%}) | size multiplier {bm:.2f}")

    if cfg.get("kill") and eq < (1 - cfg["kill"]) * mcap:
        log(f"[KILL] equity fell {mtd:.1%} this month (limit -{cfg['kill']:.0%}) -> closing everything and pausing the portfolio")
        for lot in book.lots():
            book.close(lot, px.get(lot.symbol, lot.avg_entry_price), "KILL: -30% in a month")
        portfolio.is_paused = 1
        st["last_bar"] = str(t)
        _save(db, portfolio, st)
        db.commit()
        return summary

    total, alloc = cap, cfg.get("alloc", 1.0)       # share of the wallet V10 sizes from (brake and wealth steps look at all of it)
    old = float(st.get("alloc", 1.0))
    if old != alloc:                                # strategy changed with trades open: they keep their size until closed, like after a deposit
        keep = [l for l in book.lots() if l.lot_kind not in SIDE_KINDS]
        for l in keep:
            m = meta(l)
            m["dep"] = float(m.get("dep", 1.0)) * old / alloc
            set_meta(l, m)
        st["alloc"] = alloc
        _save(db, portfolio, st, commit=False)
        db.commit()
        log(f"[SHARE] V10 now sizes from {alloc:.0%} of the wallet (was {old:.0%}); {len(keep)} open trades keep their size")
    cap = total * alloc

    # 4) time exits
    for lot in book.lots(TRADE_KINDS):
        if int(meta(lot).get("held", 0)) >= cfg["max_hold"]:
            book.close(lot, px.get(lot.symbol, lot.avg_entry_price), f"TIME EXIT ({cfg['max_hold'] // 6} days)")
            summary["closed"].append(lot.symbol)

    if not snap["ok"]:
        log("[DATA] last bar incomplete -> no new trades this tick (SMALL.md: never open on missing data)")
        st["last_bar"] = str(t)
        _save(db, portfolio, st)
        return summary

    # 5) new listing / news shorts per book
    sig = snap["sig"]
    conf = cfg.get("confident")
    book_cap = cap / 3
    news_by_sym = {}
    for e in snap["news"]:
        news_by_sym.setdefault(e["sym"], []).append(e["source"])
    b1 = {s: ("listing", "bar-3 listing short") for s in sig["e3"]}
    for s in sig["reshort"]:
        b1.setdefault(s, ("reshort", "re-short after -50% / +50% bounce"))
    for s, srcs in news_by_sym.items():
        b1.setdefault(s, ("news", "short after " + "/".join(srcs) + " listing news"))
    books = {1: b1, 2: {s: ("listing", "bar-6 listing short") for s in sig["e6"]},
             3: {s: ("listing", "flow listing short (24h taker selling)") for s in sig["flow"]}}
    gross = {b: sum(l.amount * px.get(l.symbol, l.avg_entry_price) for l in book.lots(TRADE_KINDS) if l.book == b) for b in (1, 2, 3)}
    pending = st.setdefault("pending", [])
    for bno, entries in books.items():
        held_syms = {l.symbol for l in book.lots(TRADE_KINDS) if l.book == bno} | {p["sym"] for p in pending if bno == 1}
        cand = []
        for sym, (kind, why) in entries.items():
            if sym in held_syms or sym not in px or sym == HEDGE_SYM:
                continue
            mult = SAME_MULT if spot_group_same(db, sym, snap["base"][sym], snap["onb"][sym]) else 1.0
            for src in news_by_sym.get(sym, []):
                mult *= NEWS_MULT[src]
            if conf:
                cm = 1.0
                if news_by_sym.get(sym):
                    cm = max(cm, conf["news"])
                if sym in sig["e3"] or sym in sig["reshort"]:
                    prem = market.premium_close(sym, t)
                    if sym in sig["e3"] and (snap["lvol"].get(sym, 0) >= conf["lvol"] or (prem == prem and prem <= conf["prem"])):
                        cm = max(cm, conf["listing"])
                    if sym in sig["reshort"] and prem == prem and prem <= conf["prem"]:
                        cm = max(cm, conf["reshort"])
                mult *= cm
            cand.append((sym, kind, why, cfg["size"] * mult))
        if not cand:
            continue
        scale = 1.0
        if cfg.get("max_gross"):
            room = max(cfg["max_gross"] - gross[bno] / book_cap, 0) if book_cap > 0 else 0
            need = sum(c[3] for c in cand)
            scale = min(1.0, room / need) if need > 0 else 0
        for sym, kind, why, size in cand:
            notional = size * book_cap * scale * bm
            if cfg.get("max_part"):
                notional = min(notional, cfg["max_part"] * snap["adv"].get(sym, 0))
            if notional < max(cfg.get("min_order", 0), 1e-9):
                log(f"skip {sym} book {bno}: size ${notional:.2f} too small")
                continue
            price = px[sym]
            extra = {"signal_bar": str(t), "why": why}
            if bno == 1:                       # v11: book-1 entries rest as a limit 5% above the open for one bar
                lim = price * (1 + LIMIT)
                p = dict(sym=sym, kind=kind, notional=notional, limit=lim, bar=str(t + market.BAR), extra=extra, reason=why)
                if real:
                    try:
                        q = bf.round_qty(sym, notional / lim, lim, market_order=False)
                        book._ensure_symbol(sym)
                    except (bf.TooSmall, bf.BinanceError) as e:
                        log(f"[REAL] NOT OPENED limit {kind} SHORT {sym} ${notional:,.2f}: {bf.why(e) if isinstance(e, bf.BinanceError) else e}")
                        continue
                    p.update(cid=book.new_id(), qty=q, t=time.time())
                    pending.append(p)
                    _save(db, portfolio, st)        # written down before it is sent
                    try:
                        while not p.get("order_id"):
                            try:
                                p["order_id"] = bf.limit_order(sym, "SELL", "SHORT", q, lim, client_id=p["cid"])
                            except bf.BinanceError as e:      # position limit: same size again at lower leverage, see lots._send_entry
                                if e.code != bf.OVER_LIMIT or isinstance(e, bf.BinanceUnknown) or not book.lower_leverage(sym, q * lim, kind):
                                    raise
                                p.update(cid=book.new_id(), t=time.time())
                                _save(db, portfolio, st)
                    except bf.BinanceUnknown as e:
                        log(f"[REAL] limit entry {sym}: {e} -> will ask Binance, not sending it again")
                    except bf.BinanceError as e:
                        log(f"[REAL] NOT OPENED limit {kind} SHORT {sym} ${notional:,.2f}: {bf.why(e) if isinstance(e, bf.BinanceError) else e}")
                        pending.remove(p)
                        _save(db, portfolio, st)
                        continue
                else:
                    pending.append(p)
                _save(db, portfolio, st)
                log(f"LIMIT short {sym} ${notional:,.2f} @ {lim:.6g} ({why})")
            else:
                lot = book.open(sym, "SHORT", notional, price, kind, bno, SL, TP, extra, why)
                if lot is not None:
                    m = meta(lot); m["last_bar"] = str(t); set_meta(lot, m); db.commit()
                    summary["opened"].append(sym)
            gross[bno] += notional

    # pyramid: +0.5 tranche into an open book-1 short after a 20% fall (exit levels unchanged)
    for lot in book.lots(TRADE_KINDS):
        if lot.book == 1 and lot.symbol in sig["pyramid"] and not meta(lot).get("added") and lot.direction == "SHORT":
            mult = SAME_MULT if spot_group_same(db, lot.symbol, snap["base"][lot.symbol], snap["onb"][lot.symbol]) else 1.0
            notional = cfg["size"] * mult * PYR_ADD * book_cap * bm * meta(lot).get("dep", 1.0)
            if cfg.get("max_part"):
                notional = min(notional, cfg["max_part"] * snap["adv"].get(lot.symbol, 0))
            if notional >= max(cfg.get("min_order", 0), 1e-9):
                book.add(lot, notional, px[lot.symbol], "pyramid +0.5 after -20%")

    # 6) BNB hedge = 75% of open listing-short notional
    net = sum(side_sign(l.direction) * l.amount * px.get(l.symbol, l.avg_entry_price) for l in book.lots(TRADE_KINDS) if l.symbol != HEDGE_SYM)
    bpx = px[HEDGE_SYM]
    book.set_target(HEDGE_SYM, "hedge", -HEDGE_RATIO * net / bpx, bpx, HEDGE_BAND * cap / 3, "BNB hedge 75% of shorts")

    # 7) overlay (long sleeves + money flow), rebalanced when off target by > 5% of capital
    W = {s: w * cfg["k"] for s, w in snap["W"].items()}
    for s, w in snap["F"].items():
        W[s] = W.get(s, 0.0) + w * cfg["flow_w"]
    current = {l.symbol: (side_sign(l.direction), float(meta(l).get("dep", 1.0))) for l in book.lots("overlay")}
    for sym in sorted(set(W) | set(current)):
        p_ = px.get(sym)
        if p_ is None:
            continue
        side, dep = current.get(sym, (0.0, 1.0))
        dep = dep if W.get(sym, 0.0) * side >= 0 else 1.0      # opened before a deposit: old size until closed; other direction = new trade
        tn = W.get(sym, 0.0) * bm * cap * dep
        if cfg.get("max_part"):
            lim = 3 * cfg["max_part"] * snap["adv"].get(sym, 0)
            tn = np.sign(tn) * min(abs(tn), lim)
        if 0 < abs(tn) < cfg.get("min_order", 0) and sym not in current:
            continue
        book.set_target(sym, "overlay", tn / p_, p_, OV_BAND * cap * dep, "overlay rebalance")

    st["last_bar"] = str(t)
    _save(db, portfolio, st)
    db.commit()

    # 8) N2 on its own share, last: a problem in it must not touch V10
    if cfg.get("n2"):
        try:
            n2_core.step(book, st, snap.get("n2") or [], t, cfg["n2"], total * cfg["n2"]["alloc"], px, log, lambda: _save(db, portfolio, st), summary)
            _save(db, portfolio, st)
        except Exception as e:
            db.rollback()
            log(f"[N2] [ALERT] round not finished: {type(e).__name__}: {e}")
            summary["n2_error"] = f"{type(e).__name__}: {e}"

    # 9) the two legs, after everything else: a problem in them must not touch V10 or N2
    if cfg.get("legs"):
        try:
            legs_core.step(book, snap.get("legs"), total, cfg["legs"], px, log)
        except Exception as e:
            db.rollback()
            log(f"[LEGS] [ALERT] round not finished: {type(e).__name__}: {e}")
            summary["legs_error"] = f"{type(e).__name__}: {e}"
    return summary
