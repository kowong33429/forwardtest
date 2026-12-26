"""N2 inside the 50 + 50 strategy: short a Binance perp after another exchange lists the coin (research lab/N2.md, frozen 26 Dec 2026).
Not an algorithm file itself: v15_core calls it with N2's share of the wallet.

  entry   first listing on Upbit, OKX, Coinbase, KuCoin, Bybit, Binance spot or Bithumb; perp >= 10 days old; 0.5 x N2's capital, all N2 shorts <= 2 x,
          <= 1% of the coin's daily volume; one N2 short per coin (V10 may hold its own)
  exit    stop +30%, target -40% (on the exchange in real mode), or 168 bars (28 days); no trailing stop
  hedge   BTC long = all N2 shorts, moved when > 10% off, in real Binance steps (0.001 BTC, >= $50)"""
import pandas as pd

from trading import market, n2_sources
from trading.lots import meta, set_meta

N2 = dict(alloc=0.5, size=0.5, cap=2.0, part=0.01, sl=0.30, tp=0.40, hold=168, min_age=10)
KIND, HEDGE, BTC = "n2", "n2hedge", "BTCUSDT"
KINDS = (KIND, HEDGE)
CATCH_UP = 4            # bars: a listing missed by a broken round may still be entered (research: up to 12 bars late cost little)


def key(e):
    return f"{e['source']}:{e['base']}"


def daily_volume(sym):
    d = market._get("/fapi/v1/klines", dict(symbol=sym, interval="1d", limit=31))[:-1]
    return sum(float(k[7]) for k in d) / max(len(d), 1)


def step(book, st, events, t, n2, cap, px, log, save, summary):
    """One round of N2. cap = N2's share of the wallet's sizing capital. save() commits st."""
    if "n2_done" not in st:                          # first round of this strategy: only the last bar's news is ours
        st["n2_done"] = [key(e) for e in events if e["bar"] < t]
    done = st["n2_done"]
    price = lambda s, d: px.get(s) or d

    for lot in book.lots(KIND):
        if int(meta(lot).get("held", 0)) >= n2["hold"]:
            book.close(lot, price(lot.symbol, lot.avg_entry_price), f"N2 TIME EXIT ({n2['hold'] // 6} days)")
            summary["closed"].append(lot.symbol)
    for lot in book.lots(KIND):                      # the listed coin had no price at entry: compare as soon as it has one
        m = meta(lot)
        if m.get("checked") is None:
            m["checked"] = n2_sources.same_coin(m["source"], m["base"], lot.symbol, price(lot.symbol, lot.avg_entry_price))
            set_meta(lot, m)
            book.db.commit()
            if m["checked"] is False:
                book.close(lot, price(lot.symbol, lot.avg_entry_price), "WRONG COIN: price differs from the listed coin")

    for e in events:
        if key(e) in done:
            continue
        sym, tag = e["sym"], f"{e['source']} listed {e['base']} {e['t']:%d %b %H:%M}"
        why = f"perp is {e['age']} days old" if e["age"] < n2["min_age"] else "already short" if any(l.symbol == sym for l in book.lots(KIND)) else None
        p = None if why else market.last_price(sym)
        ok = None if why else n2_sources.same_coin(e["source"], e["base"], sym, p)
        if ok is False:
            why = f"price does not match {sym}: another coin with the same ticker"
        usd = 0.0
        if why is None:
            short = sum(l.amount * price(l.symbol, l.avg_entry_price) for l in book.lots(KIND))
            usd = min(n2["size"] * cap, n2["cap"] * cap - short, n2["part"] * daily_volume(sym))
            if usd < 5:
                why = f"no room (N2 shorts ${short:,.0f} of ${n2['cap'] * cap:,.0f})"
        st["n2_done"] = done = (done + [key(e)])[-500:]
        save()                                       # written down before the order: a crash can lose a trade, never double it
        if why:
            log(f"[N2] {tag}: no trade, {why}")
            continue
        extra = dict(source=e["source"], base=e["base"], signal_bar=str(e["bar"]), last_bar=str(t), checked=ok)
        if book.open(sym, "SHORT", usd, p, KIND, 0, n2["sl"], n2["tp"], extra, f"N2 short: {tag}" + ("" if ok else " (price not compared yet)")) is not None:
            summary["opened"].append(sym)

    short = sum(l.amount * price(l.symbol, l.avg_entry_price) for l in book.lots(KIND))
    q = round(short / px[BTC], 3)
    if short < 50 or q * px[BTC] < 50:
        q = 0.0
        if short:
            log(f"[N2] shorts ${short:,.0f} are too small for a BTC hedge (Binance minimum $50) -> not hedged")
    book.set_target(BTC, HEDGE, q, px[BTC], 0.10 * short, "N2 hedge = all N2 shorts")
    if book.lots(KINDS) or events:
        log(f"[N2] {len(book.lots(KIND))} shorts ${short:,.0f} of ${n2['cap'] * cap:,.0f} | news {[key(e) for e in events]}")
