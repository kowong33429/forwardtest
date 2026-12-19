r"""Runs the bot's real order code against the Binance futures DEMO account (play money) and reports PASS / FAIL per step.

  .venv\Scripts\python qa\binance_demo_check.py            (asks for a DEMO key and secret; they are not shown and not saved)
  .venv\Scripts\python qa\binance_demo_check.py --dry      (no network: checks this script itself against the fake Binance)

The address is fixed to the demo exchange, so a real key cannot trade here. Uses a throw-away database, never the bot's own.
Takes about 2-3 minutes. Any position it opens on the demo account is closed again at the end."""
import argparse
import getpass
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = "https://demo-fapi.binance.com"
ap = argparse.ArgumentParser()
ap.add_argument("--dry", action="store_true")
ap.add_argument("--symbol", default="XRPUSDT")
ap.add_argument("--usd", type=float, default=60)
A = ap.parse_args()
SYM = A.symbol

# Everything below is set BEFORE the bot is imported: values already present win over backend/.env
key, secret = ("dry", "dry") if A.dry else (getpass.getpass("DEMO API key: ").strip(), getpass.getpass("DEMO secret: ").strip())
tmp = tempfile.mkdtemp(prefix="demo_check_")
os.environ.update(BINANCE_API_KEY=key, BINANCE_API_SECRET=secret, BINANCE_FUTURES_URL=DEMO, DATABASE_URL="sqlite:///" + Path(tmp, "demo.db").as_posix())
sys.path.insert(0, str(ROOT / "backend"))
import pandas as pd
import requests
import database as D
from algorithms import v15_core as V
from trading import binance_futures as bf, lots, market, state

assert bf._cfg()[2] == DEMO and D.engine.url.get_backend_name() == "sqlite", "not the demo exchange / throw-away database"
if A.dry:
    sys.path.insert(0, str(ROOT / "qa" / "tests"))
    from test_08_real_order_safety import FakeBinance
    fx = FakeBinance(bf)
    fx.px[SYM] = 2.0
    clock = [time.time()]
    time.time = lambda: clock[0]
    time.sleep = lambda s: clock.__setitem__(0, clock[0] + s)

    def fake(method, path, params=None, signed=True):
        r = fx.request(method, path, params, signed)
        if method == "POST" and path.endswith("/v1/order") and params["type"] == "LIMIT" and params["side"] == "SELL" and float(params["price"]) <= fx.px[SYM]:
            fx.fill(fx.orders[str(r["orderId"])])
        for a in fx.algos.values():        # a close trigger (within 0.5%) fires at once
            if a["status"] == "NEW" and a["type"] == "STOP_MARKET" and abs(a["trigger"] / fx.px[SYM] - 1) < .005:
                o = fx.handle("POST", "/fapi/v1/order", dict(newClientOrderId="stop" + a["id"], symbol=SYM, side="BUY", positionSide="SHORT", type="MARKET", quantity=a["qty"]))
                a.update(status="FINISHED", actual=o["orderId"])
        return r
    bf._request = fake
    filters = {"LOT_SIZE": {"stepSize": "0.1", "minQty": "0.1", "maxQty": "1000000"}, "PRICE_FILTER": {"tickSize": "0.0001"}, "MIN_NOTIONAL": {"notional": "5"}}
    price = lambda: fx.px[SYM]
else:
    info = requests.get(DEMO + "/fapi/v1/exchangeInfo", timeout=20).json()
    filters = {f["filterType"]: f for s in info["symbols"] if s["symbol"] == SYM for f in s["filters"]}
    price = lambda: float(requests.get(DEMO + "/fapi/v1/ticker/price", params={"symbol": SYM}, timeout=20).json()["price"])
bf._filters = lambda sym: filters
send = bf._request

db = D.SessionLocal()
port = D.Portfolio(algorithm_name="DEMO-CHECK", file_name="small_v10.py", algo_type="crypto", trading_type="future", execution_type="real",
                   balance_usd=300.0, initial_balance=300.0, is_paused=0)
db.add(port)
db.commit()
say = lambda m: print("      ", m)
book = lots.Book(db, port, True, say)
results = []


def check(name, ok, note=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {note}")


def on_exchange():
    return bf.position_qty(bf.account()).get((SYM, "SHORT"), 0.0)


def algo(i):
    return bf.query_conditional(i).get("algoStatus")


def guard():
    V.guard(db, say)
    db.expire_all()


def in_order(name):
    """Book = exchange, and every lot has a live stop and take-profit."""
    ls = book.lots()
    a, b = sum(l.amount for l in ls), on_exchange()
    legs = [algo(lots.meta(l).get(k)) if lots.meta(l).get(k) else "missing" for l in ls for k in ("sl_algo", "tp_algo")]
    check(name, abs(a - b) < 1e-6 and all(x == "NEW" for x in legs), f"(bot {a:g}, Binance {b:g}, stops {legs})")


def lose_answers(part):
    """Binance executes the POST, but the bot never sees the answer and cannot ask either."""
    def f(method, path, params=None, signed=True):
        if path.endswith(part):
            if method == "POST":
                send(method, path, params, signed)
            raise bf.BinanceUnknown(-9002, "simulated lost connection")
        return send(method, path, params, signed)
    bf._request = f


def run():
    bf.ensure_setup()
    if on_exchange():
        raise SystemExit(f"The demo account already has a {SYM} short: close it first.")
    check("account: hedge mode, margin and leverage", bf.ensure_symbol(SYM, 10) >= 1)
    check("unknown order id is reported as not found", bf.find_order(SYM, book.new_id()) is None)

    px = price()
    q = bf.round_qty(SYM, A.usd / px, px)
    cid = book.new_id()
    bf.limit_order(SYM, "SELL", "SHORT", q, px * 1.04, client_id=cid)
    a = bf.find_order(SYM, cid)["status"]
    bf.cancel_order(SYM, client_id=cid)
    b = bf.find_order(SYM, cid)["status"]
    check("limit order: place, find by our id, cancel", (a, b) == ("NEW", "CANCELED"), f"({a} -> {b})")
    bf.cancel_order(SYM, client_id=cid)                 # an error here would stop the run
    check("cancelling it twice does no harm", bf.find_order(SYM, cid)["status"] == "CANCELED")

    bar = pd.Timestamp(market.now()).floor("4h")
    pnd = dict(sym=SYM, kind="listing", notional=A.usd, limit=px * .997, bar=str(bar), extra={}, reason="demo", cid=book.new_id(), qty=q, t=time.time())
    state.put(db, "v15", {"pending": [pnd]}, port.id)
    bf.limit_order(SYM, "SELL", "SHORT", q, px * .997, client_id=pnd["cid"])       # below the market: fills at once
    time.sleep(2)
    guard()
    check("filled limit order became exactly one lot", len(book.lots()) == 1)
    in_order("... with stop and take-profit on Binance")

    lot = book.lots()[0]
    old = lots.meta(lot)["sl_algo"]
    book.move_stop(lot, lot.sl * .95)
    time.sleep(1)
    check("trailing stop: old one cancelled", algo(old) != "NEW", f"({algo(old)})")
    in_order("... new one in place")

    lose_answers("/fapi/v1/order")
    try:
        none = book.open_qty(SYM, "SHORT", q, px, "flow", 2, .3, .6, {}, "demo lost answer")
    finally:
        bf._request = send
    check("lost answer: nothing is assumed, nothing is sent twice", none is None and len(book.intents()) == 1)
    time.sleep(16)
    guard()
    check("... the order is found again and booked once", len(book.lots()) == 2 and not book.intents())
    in_order("... book equals Binance")

    lot = book.lots()[0]
    lose_answers("/fapi/v1/algoOrder")
    try:
        book.close(lot, price(), "demo partial close", qty=lot.amount / 2)
    finally:
        bf._request = send
    guard()
    time.sleep(16)
    guard()
    in_order("partial close with lost stop answers is repaired")

    for l in book.lots():
        book.close(l, price(), "demo close")
    time.sleep(1)
    check("full close: position gone", not book.lots() and on_exchange() == 0)
    time.sleep(16)
    guard()
    check("... no stop orders left to cancel", not state.get(db, "stale_algos", port.id, default=[]))

    px = price()
    lot = book.open_qty(SYM, "SHORT", q, px, "listing", 1, .001, .6, {}, "demo tight stop")
    if lot is None:
        print("SKIP  stop that really triggers (price moved too fast, run again)")
    else:
        for _ in range(24):
            book.reconcile_real({SYM: price()})
            if not book.lots():
                break
            time.sleep(5)
        if book.lots():
            print("SKIP  stop that really triggers (price did not move enough in 2 minutes, run again)")
        else:
            check("stop triggered on Binance and was booked", on_exchange() == 0)
    check("funding history can be read", isinstance(bf.funding_income((time.time() - 7 * 86400) * 1000), list))
    book.check_positions({SYM: price()})


err = None
try:
    run()
except SystemExit:
    raise
except Exception as e:
    err = e
    print(f"FAIL  stopped by {type(e).__name__}: {e}")
finally:
    bf._request = send
    try:                                   # leave the demo account clean
        for l in book.lots():
            book.close(l, price(), "demo cleanup")
        time.sleep(1)
        left = on_exchange() if results else 0
        if left and results[0]:
            print(f"NOTE  {left:g} {SYM} short is still open on the demo account: close it by hand")
    except Exception as e:
        print(f"NOTE  cleanup failed ({type(e).__name__}): check the demo account by hand")
print(f"\n{'ALL PASS' if all(results) and results and not err else 'NOT PASSED'}: {sum(results)} of {len(results)} checks")
sys.exit(0 if all(results) and results and not err else 1)
