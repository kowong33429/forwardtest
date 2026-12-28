"""Real Binance USDT-M futures client for orders-mode algorithms.

Safety rules built in:
- every quantity is rounded DOWN to the symbol's step size; orders below the minimum quantity / notional are refused
  (raise TooSmall) instead of being sent;
- any HTTP error raises BinanceError, so a rejected order can never be recorded as a filled position;
- a lost connection / 5xx / timeout raises BinanceUnknown: the order MAY have been executed. Every order carries our own id, so
  the caller looks it up later (find_order) instead of sending it again;
- market orders use newOrderRespType=RESULT, so the real fill price (avgPrice) and filled quantity are returned;
- stop-loss / take-profit live ON THE EXCHANGE as conditional (algo) orders: since 2025-12-09 Binance only accepts them on
  POST /fapi/v1/algoOrder (POST /fapi/v1/order rejects them with -4120);
- the account must be in Hedge Mode (separate LONG / SHORT positions per coin), because v15 can hold a listing short and an
  overlay long on the same coin; ensure_setup() switches it on and refuses to trade if that fails.

Keys: BINANCE_API_KEY / BINANCE_API_SECRET (env). BINANCE_FUTURES_URL overrides the endpoint (e.g. the testnet
https://testnet.binancefuture.com)."""
import os
import time
import hmac
import math
import hashlib
import logging
import urllib.parse
import requests
from decimal import Decimal, ROUND_DOWN

logger = logging.getLogger("BinanceFutures")


class BinanceError(Exception):
    def __init__(self, code, msg, status=None):
        super().__init__(f"Binance error {code}: {msg}")
        self.code, self.msg, self.status = code, msg, status


class BinanceUnknown(BinanceError):
    """No clear answer: the request may or may not have been executed. Never send the order again before looking it up."""


class TooSmall(Exception):
    pass


def _cfg():
    return (os.getenv("BINANCE_API_KEY", ""), os.getenv("BINANCE_API_SECRET", ""),
            os.getenv("BINANCE_FUTURES_URL", "https://fapi.binance.com"))


def configured():
    k, s, _ = _cfg()
    return bool(k and s) and k != "disabled" and s != "disabled"


def _request(method, path, params=None, signed=True):
    key, secret, base = _cfg()
    if signed and not configured():
        raise BinanceError(-1, "BINANCE_API_KEY / BINANCE_API_SECRET not configured")
    params = {k: v for k, v in (params or {}).items() if v is not None}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        q = urllib.parse.urlencode(params)
        q += "&signature=" + hmac.new(secret.encode(), q.encode(), hashlib.sha256).hexdigest()
    else:
        q = urllib.parse.urlencode(params)
    try:
        r = requests.request(method, f"{base}{path}?{q}", headers={"X-MBX-APIKEY": key}, timeout=20)
    except requests.RequestException as e:     # do not put str(e) in the message: it contains the signed URL
        raise BinanceUnknown(-9002, f"no answer from Binance ({type(e).__name__}) on {method} {path}") from None
    try:
        data = r.json()
    except ValueError:
        data = {"code": r.status_code, "msg": r.text[:200]}
    if r.status_code >= 500 or r.status_code == 408 or (isinstance(data, dict) and data.get("code") in (-1006, -1007)):
        raise BinanceUnknown(data.get("code", r.status_code) if isinstance(data, dict) else r.status_code, f"status unknown on {method} {path}", r.status_code)
    if r.status_code != 200 or (isinstance(data, dict) and isinstance(data.get("code"), int) and data["code"] < 0):
        raise BinanceError(data.get("code", r.status_code) if isinstance(data, dict) else r.status_code,
                           data.get("msg", str(data)) if isinstance(data, dict) else str(data), r.status_code)
    return data


# ---------------- symbol rules ----------------
def _filters(sym):
    from trading import market
    info = market.exchange_info().get(sym)
    if info is None:
        raise BinanceError(-1121, f"{sym} is not a trading USDT perpetual")
    return info["filters"]


def _floor_step(x, step):
    step = Decimal(str(step))
    return float((Decimal(str(x)) / step).to_integral_value(rounding=ROUND_DOWN) * step)


def round_qty(sym, qty, price, market_order=True):
    """Round quantity down to the step size and check min qty / min notional. Raises TooSmall."""
    f = _filters(sym)
    lot = f.get("MARKET_LOT_SIZE") if market_order and f.get("MARKET_LOT_SIZE") else f["LOT_SIZE"]
    step = float(lot["stepSize"]) or float(f["LOT_SIZE"]["stepSize"])
    q = _floor_step(abs(qty), step)
    q = min(q, _floor_step(float(lot.get("maxQty", q) or q), step)) if float(lot.get("maxQty", 0) or 0) > 0 else q
    min_qty = float(lot.get("minQty", 0) or 0)
    min_notional = float(f.get("MIN_NOTIONAL", {}).get("notional", 5) or 5)
    if q <= 0 or q < min_qty or q * price < min_notional:
        raise TooSmall(f"{sym}: qty {qty:.6g} (~${abs(qty) * price:.2f}) below Binance minimum (min qty {min_qty}, min notional ${min_notional})")
    return q


def round_price(sym, price):
    tick = float(_filters(sym)["PRICE_FILTER"]["tickSize"])
    return _floor_step(price, tick) if tick > 0 else price


def fmt(x):
    return ("%.12f" % x).rstrip("0").rstrip(".")


# ---------------- account setup ----------------
def ensure_setup():
    """Hedge Mode on (required). Raises BinanceError if it cannot be switched on (e.g. positions already open in one-way mode)."""
    d = _request("GET", "/fapi/v1/positionSide/dual")
    if not d.get("dualSidePosition"):
        _request("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "true"})
        logger.info("Switched the Binance futures account to Hedge Mode")


def ensure_symbol(sym, leverage=10):
    """Cross margin + leverage for a symbol (tries lower leverage if the coin's bracket does not allow it)."""
    try:
        _request("POST", "/fapi/v1/marginType", {"symbol": sym, "marginType": "CROSSED"})
    except BinanceError as e:
        if e.code != -4046:       # -4046 = already CROSSED
            raise
    for lev in [leverage, 8, 5, 4, 3, 2, 1]:
        if lev > leverage:
            continue
        try:
            _request("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": lev})
            return lev
        except BinanceError as e:
            last = e
    raise last


OVER_LIMIT = -2027                    # "Exceeded the maximum allowable position at current leverage": certainly not executed
LOWER_LEVERAGE = (9, 8, 7, 6, 5, 4, 3, 2, 1)


def lower_leverage(sym, now, need, floor=1):
    """Set the highest leverage below `now` (not under `floor`) that lets the coin hold `need` USDT. Returns it, or None if Binance allows none.
    The order size does not change: lower leverage only locks more of the wallet as margin."""
    for lev in LOWER_LEVERAGE:
        if lev >= now or lev < floor:
            continue
        try:
            r = _request("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": lev})
        except BinanceUnknown:
            return None               # connection trouble: leave it for the next round
        except BinanceError:
            continue
        if float(r.get("maxNotionalValue") or "inf") >= need:
            return lev
    return None


WHY = {-2027: "over Binance's position limit for this coin", -2019: "not enough free margin in the wallet",
       -4164: "below Binance's minimum order", -4005: "above Binance's maximum order", -1121: "the coin is not traded on Binance now",
       -4140: "the coin is not open for trading now", -4131: "too few orders in the book (price would slip too far)", -1003: "too many requests to Binance"}


def why(e):
    """Plain reason of a refusal, with Binance's own words behind it."""
    return f"{WHY[e.code]} ({e})" if e.code in WHY else str(e)


def account():
    return _request("GET", "/fapi/v2/account")


def position_qty(acc):
    """{(symbol, 'LONG' / 'SHORT'): open quantity (positive)} from account()."""
    return {(p["symbol"], p["positionSide"]): abs(float(p["positionAmt"])) for p in acc.get("positions", []) if float(p["positionAmt"])}


def funding_income(start_ms, kind="FUNDING_FEE"):
    """Funding paid (-) / received (+) since start_ms, oldest first: list of dict(symbol, asset, income, time, tranId).
    kind="TRANSFER": money moved into (+) / out of (-) the futures wallet."""
    out, seen = [], set()
    while True:
        rows = _request("GET", "/fapi/v1/income", {"incomeType": kind, "startTime": int(start_ms), "limit": 1000})
        new = [r for r in rows if str(r["tranId"]) not in seen]
        out += new
        seen |= {str(r["tranId"]) for r in new}
        if len(rows) < 1000 or not new:
            return sorted(out, key=lambda r: int(r["time"]))
        start_ms = max(int(r["time"]) for r in rows)


# ---------------- orders ----------------
NOT_FOUND = (-2013,)
FINAL = ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED")


def find_order(sym, client_id):
    """Order by our own id, or None if Binance does not know it. Raises BinanceUnknown if Binance cannot be reached."""
    try:
        return query_order(sym, client_id=client_id)
    except BinanceError as e:
        if e.code in NOT_FOUND:
            return None
        raise


def _send_order(params):
    """POST an order; if the answer is lost, look it up by our id. Not found yet is still 'unknown' (it may arrive late)."""
    try:
        return _request("POST", "/fapi/v1/order", params)
    except BinanceUnknown:
        if not params.get("newClientOrderId"):
            raise
        for _ in range(3):
            time.sleep(1)
            try:
                o = find_order(params["symbol"], params["newClientOrderId"])
            except BinanceError:
                continue
            if o is not None:
                return o
        raise


def market_order(sym, side, position_side, qty, client_id=None):
    """Market order. Returns dict(order_id, qty=filled qty, price=average fill price). Raises on reject / no fill."""
    r = _send_order({"symbol": sym, "side": side, "positionSide": position_side, "type": "MARKET",
                     "quantity": fmt(qty), "newOrderRespType": "RESULT", "newClientOrderId": client_id})
    filled = float(r.get("executedQty", 0) or 0)
    if filled <= 0:
        # RESULT can come back before the fill is booked: ask once more
        time.sleep(0.5)
        try:
            r = query_order(sym, r["orderId"])
        except BinanceError as e:              # the order was accepted, so its result is unknown, not failed
            raise BinanceUnknown(e.code, f"market order {r.get('orderId')} on {sym} accepted, result not known yet") from None
        filled = float(r.get("executedQty", 0) or 0)
    if filled <= 0:
        kind = BinanceError if r.get("status") in FINAL else BinanceUnknown
        raise kind(-9001, f"market order {r.get('orderId')} on {sym} not filled (status {r.get('status')})")
    return dict(order_id=str(r["orderId"]), qty=filled, price=float(r.get("avgPrice") or 0) or None, status=r.get("status"))


def limit_order(sym, side, position_side, qty, price, client_id=None):
    r = _send_order({"symbol": sym, "side": side, "positionSide": position_side, "type": "LIMIT",
                     "timeInForce": "GTC", "quantity": fmt(qty), "price": fmt(round_price(sym, price)),
                     "newClientOrderId": client_id})
    return str(r["orderId"])


def query_order(sym, order_id=None, client_id=None):
    return _request("GET", "/fapi/v1/order", {"symbol": sym, "orderId": order_id, "origClientOrderId": None if order_id else client_id})


def cancel_order(sym, order_id=None, client_id=None):
    try:
        return _request("DELETE", "/fapi/v1/order", {"symbol": sym, "orderId": order_id, "origClientOrderId": None if order_id else client_id})
    except BinanceError as e:
        if e.code in (-2011, -2013):   # unknown order / already gone
            return None
        raise


def conditional_order(sym, side, position_side, qty, trigger, kind, client_id=None):
    """Exchange-side STOP_MARKET / TAKE_PROFIT_MARKET (algo order). Returns algoId (str)."""
    p = {"algoType": "CONDITIONAL", "symbol": sym, "side": side, "positionSide": position_side, "type": kind,
         "quantity": fmt(qty), "triggerPrice": fmt(round_price(sym, trigger)), "workingType": "CONTRACT_PRICE", "clientAlgoId": client_id}
    try:
        return str(_request("POST", "/fapi/v1/algoOrder", p)["algoId"])
    except BinanceUnknown:
        for _ in range(3 if client_id else 0):
            time.sleep(1)
            try:
                return str(query_conditional(client_id)["algoId"])
            except BinanceError:
                continue
        raise


def _algo_ref(i):
    """Binance algo ids are numbers; our own client ids start with letters."""
    return {"algoId": i} if str(i).isdigit() else {"clientAlgoId": i}


def query_conditional(algo_id):
    return _request("GET", "/fapi/v1/algoOrder", _algo_ref(algo_id))


def cancel_conditional(algo_id):
    try:
        return _request("DELETE", "/fapi/v1/algoOrder", _algo_ref(algo_id))
    except BinanceError as e:
        if e.code in (-2011, -2013, -20130):
            return None
        raise


def conditional_fill(algo_id):
    """If the conditional order has triggered and filled: dict(qty, price). If it is still waiting: None.
    If it ended without a fill (cancelled / expired / rejected): {'dead': True}."""
    a = query_conditional(algo_id)
    actual = a.get("actualOrderId")
    if actual:
        o = query_order(a["symbol"], actual)
        filled = float(o.get("executedQty", 0) or 0)
        if filled > 0:
            return dict(qty=filled, price=float(o.get("avgPrice") or a.get("actualPrice") or 0))
        if o.get("status") in ("CANCELED", "EXPIRED", "REJECTED"):
            return {"dead": True}
        return None
    if str(a.get("algoStatus", "")).upper() in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FINISHED"):
        return {"dead": True}
    return None
