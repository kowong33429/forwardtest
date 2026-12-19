"""
Fake MT5 bridge for QA.

Speaks the same HTTP API as mt5-bridge/main.py (/, /account, /trade, /positions,
/modify, /close, /deals, /symbol, /history) with the same Bearer-token check, but keeps an in-memory
account instead of talking to MetaTrader. Pre-deploy QA points the backend at this
server so order open / close flows can be tested without touching a real account.

Extra endpoints for tests (same token required):
  POST /_qa/reset              clear positions/deals, restore balance
  GET  /_qa/state              positions + every deal received
  POST /_qa/config             {"margin_mode": "hedging"|"netting", "market_open": bool}

Run:  python qa/mock_mt5_bridge.py --port 8099 --token qa-bridge-token
"""
import argparse
import itertools
import math
import os
import threading
import time

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

TOKEN = os.getenv("MOCK_MT5_TOKEN", "qa-bridge-token")
START_BALANCE = 10000.0

_lock = threading.Lock()
_tickets = itertools.count(900001)
STATE = {}


def _reset():
    STATE.clear()
    STATE.update({
        "balance": START_BALANCE,
        "positions": [],   # dicts shaped like MT5 TradePosition._asdict()
        "exits": {},       # ticket -> exit summary of closed positions (served by /deals)
        "deals": [],       # every /trade, /modify and /close request received
        "margin_mode": os.getenv("MOCK_MT5_MARGIN_MODE", "hedging"),  # Exness default is hedging
        "market_open": True,
    })


_reset()


def _price(symbol: str) -> float:
    # Deterministic-ish gold-like price around 2650 with a small wave
    base = 2650.0 if "XAU" in symbol.upper() else 1.1
    return round(base * (1 + 0.002 * math.sin(time.time() / 60)), 3)


class TradeRequest(BaseModel):
    symbol: str
    action: str
    volume: float
    magic_number: int = 234000
    sl: float = 0.0
    tp: float = 0.0
    comment: str = "API_Order"


class ModifyRequest(BaseModel):
    ticket: int
    sl: float = 0.0
    tp: float = 0.0


class CloseRequest(BaseModel):
    ticket: int
    comment: str = "Close position"


class QAConfig(BaseModel):
    margin_mode: str | None = None
    market_open: bool | None = None


app = FastAPI(title="Mock MT5 Bridge (QA)")


@app.middleware("http")
async def token_auth(request: Request, call_next):
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return JSONResponse(status_code=401, content={"detail": "Unauthorized: Invalid or missing API Token."})
    return await call_next(request)


@app.get("/")
def health():
    return {"status": "ok", "connected": True}


@app.get("/account")
def account():
    with _lock:
        floating = sum(p["profit"] for p in STATE["positions"])
        return {
            "login": 12345678, "server": "QA-Mock-Server", "currency": "USC",
            "balance": STATE["balance"], "equity": STATE["balance"] + floating,
            "margin_free": STATE["balance"], "leverage": 1000,
            "margin_mode": 2 if STATE["margin_mode"] == "hedging" else 0,
        }


@app.post("/trade")
def trade(req: TradeRequest):
    action = req.action.lower()
    if action not in ("buy", "sell"):
        raise HTTPException(status_code=400, detail="Action must be 'buy' or 'sell'")
    with _lock:
        STATE["deals"].append({"kind": "trade", **req.model_dump(), "time": time.time()})
        if not STATE["market_open"]:
            return {"success": False, "error_code": 10018, "message": "Market closed"}
        price = _price(req.symbol)
        ticket = next(_tickets)
        side = 0 if action == "buy" else 1  # POSITION_TYPE_BUY / SELL

        if STATE["margin_mode"] == "netting":
            existing = next((p for p in STATE["positions"] if p["symbol"] == req.symbol), None)
            if existing and existing["type"] != side:
                # Opposite deal reduces / closes / reverses the netted position
                remaining = round(existing["volume"] - req.volume, 2)
                if remaining > 0:
                    existing["volume"] = remaining
                else:
                    STATE["positions"].remove(existing)
                    if remaining < 0:
                        STATE["positions"].append(_new_pos(ticket, req, side, price, -remaining))
                return {"success": True, "order_ticket": ticket, "price": price, "volume": req.volume}
            if existing:
                existing["volume"] = round(existing["volume"] + req.volume, 2)
                return {"success": True, "order_ticket": ticket, "price": price, "volume": req.volume}

        # Hedging (or first netting position): every deal opens its own position
        STATE["positions"].append(_new_pos(ticket, req, side, price, req.volume))
        return {"success": True, "order_ticket": ticket, "price": price, "volume": req.volume}


def _new_pos(ticket, req, side, price, volume):
    return {
        "ticket": ticket, "identifier": ticket, "symbol": req.symbol, "type": side,
        "volume": volume, "price_open": price, "price_current": price,
        "sl": req.sl, "tp": req.tp, "profit": 0.0, "swap": 0.0,
        "magic": req.magic_number, "comment": req.comment, "time": int(time.time()),
    }


@app.get("/positions")
def positions():
    with _lock:
        return [dict(p) for p in STATE["positions"]]


@app.post("/modify")
def modify(req: ModifyRequest):
    with _lock:
        STATE["deals"].append({"kind": "modify", **req.model_dump(), "time": time.time()})
        pos = next((p for p in STATE["positions"] if p["ticket"] == req.ticket), None)
        if not pos:
            return {"success": False, "error_code": 10013, "message": "Invalid request: position not found"}
        pos["sl"], pos["tp"] = req.sl, req.tp
        return {"success": True, "order_ticket": req.ticket, "message": "Modification successful"}


@app.post("/close")
def close(req: CloseRequest):
    """Like the real bridge: closes exactly this ticket, on hedging and netting accounts alike."""
    with _lock:
        STATE["deals"].append({"kind": "close", **req.model_dump(), "time": time.time()})
        pos = next((p for p in STATE["positions"] if p["ticket"] == req.ticket), None)
        if not pos:
            if req.ticket in STATE["exits"]:
                return {"success": True, "already_closed": True, **STATE["exits"][req.ticket]}
            raise HTTPException(status_code=404, detail=f"Position {req.ticket} not found")
        if not STATE["market_open"]:
            return {"success": False, "error_code": 10018, "message": "Market closed"}
        price = _price(pos["symbol"])
        diff = price - pos["price_open"] if pos["type"] == 0 else pos["price_open"] - price
        profit = round(diff * pos["volume"] * (100 if "XAU" in pos["symbol"].upper() else 100000), 2)
        STATE["positions"].remove(pos)
        STATE["balance"] = round(STATE["balance"] + profit, 2)
        STATE["exits"][req.ticket] = {"price": price, "volume": pos["volume"], "profit": profit, "commission": 0.0,
                                      "swap": 0.0, "time": int(time.time()), "reason": 3}
        return {"success": True, "already_closed": False, "order_ticket": next(_tickets), **STATE["exits"][req.ticket]}


@app.get("/deals")
def deals(ticket: int):
    with _lock:
        if ticket not in STATE["exits"]:
            raise HTTPException(status_code=404, detail=f"No exit deals for position {ticket}")
        return STATE["exits"][ticket]


@app.get("/symbol")
def symbol(symbol: str):
    if not symbol or symbol.upper().startswith("NOPE"):
        raise HTTPException(status_code=404, detail=f"Symbol {symbol} not found")
    p = _price(symbol)
    with _lock:
        trade_mode = 4 if STATE["market_open"] else 0
    return {"name": symbol, "bid": p - 0.1, "ask": p + 0.1, "trade_mode": trade_mode,
            "volume_min": 0.01, "volume_step": 0.01, "digits": 3}


@app.get("/history")
def history(symbol: str, timeframe: str = "4h", limit: int = 250):
    step = {"1h": 3600, "4h": 14400, "1d": 86400}.get(timeframe.lower(), 14400)
    now = int(time.time()) // step * step
    out = []
    price = 2500.0
    for i in range(limit):
        drift = 1.5 * math.sin(i / 9) + 0.4
        o = price
        c = price + drift
        out.append({"time": now - (limit - i) * step, "open": o, "high": max(o, c) + 3,
                    "low": min(o, c) - 3, "close": c, "tickVolume": 1000 + i, "realVolume": 0})
        price = c
    return out


@app.post("/_qa/reset")
def qa_reset():
    with _lock:
        _reset()
    return {"status": "reset"}


@app.get("/_qa/state")
def qa_state():
    with _lock:
        return {k: v for k, v in STATE.items()}


@app.post("/_qa/config")
def qa_config(cfg: QAConfig):
    with _lock:
        if cfg.margin_mode:
            if cfg.margin_mode not in ("hedging", "netting"):
                raise HTTPException(400, "margin_mode must be hedging or netting")
            STATE["margin_mode"] = cfg.margin_mode
        if cfg.market_open is not None:
            STATE["market_open"] = cfg.market_open
        return {"margin_mode": STATE["margin_mode"], "market_open": STATE["market_open"]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--token", default=TOKEN)
    args = ap.parse_args()
    TOKEN = args.token
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
