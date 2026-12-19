import os
import time
import traceback
import threading
from datetime import datetime, timedelta
import logging
import json
import re
import numpy as np
from database import SessionLocal, Portfolio, Position, Trade, EngineLog, FuturesPosition, FuturesTrade
from services import binance_service, mt5_service
import inspect

class NpEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super(NpEncoder, self).default(obj)

def safe_dumps(data):
    if data is None:
        return None
    return json.dumps(data, cls=NpEncoder)

from algorithms import data_fetcher
import importlib
from logger_setup import setup_logger, set_trace_id
import uuid

logger = setup_logger("TradingEngine")

# Global lock dictionary to prevent race conditions per algorithm
engine_locks = {}
lock_for_locks = threading.Lock()

def cleanup_old_logs(db):
    """
    Clean up old engine logs if enabled in config.
    Default is disabled (ENABLE_LOG_CLEANUP="false").
    """
    try:
        enable_cleanup = os.getenv("ENABLE_LOG_CLEANUP", "false").lower() in ("true", "1", "yes")
        if not enable_cleanup:
            return
            
        retention_days = int(os.getenv("LOG_RETENTION_DAYS", "30"))
        cutoff_date = datetime.utcnow() - timedelta(days=retention_days)
        
        deleted_count = db.query(EngineLog).filter(EngineLog.timestamp < cutoff_date).delete(synchronize_session=False)
        if deleted_count > 0:
            db.commit()
            logger.info(f"Cleaned up {deleted_count} old engine logs older than {retention_days} days (before {cutoff_date}).")
    except Exception as e:
        logger.error(f"Error during log cleanup: {e}")

MT5_MAGIC = 234000  # magic number the bridge stamps on every order we send
MT5_DEAL_REASONS = {0: "Manual (Client)", 1: "Mobile", 2: "Web", 3: "Expert/API", 4: "Stop Loss", 5: "Take Profit", 6: "Stop Out"}

def log_system_event(db, portfolio_id, message, **extra):
    """Write a SYSTEM entry to engine_logs so every MT5 action is traceable from the UI."""
    db.add(EngineLog(portfolio_id=portfolio_id, logs_json=safe_dumps({"SYSTEM": {"decision_logic": message, **extra}})))
    db.commit()

def forex_contract_size(symbol):
    # XAU: 1 lot = 100 oz (Cent account: 100 USC per $1 move), FX pairs: 100,000 units/lot
    return 100 if "XAU" in symbol.upper() else 100000

def calc_futures_pnl(f_pos, exit_price, algo_type):
    """Returns (profit_pct, profit_usd) for a futures position closed at exit_price."""
    diff = exit_price - f_pos.avg_entry_price if f_pos.direction == "LONG" else f_pos.avg_entry_price - exit_price
    profit_pct = (diff / f_pos.avg_entry_price) * 100
    multiplier = forex_contract_size(f_pos.symbol) if algo_type == 'forex' else 1
    return profit_pct, f_pos.amount * diff * multiplier

def sync_mt5_balance(db, portfolio, label):
    """Overwrite portfolio cash with the real MT5 balance (realized P&L is owned by MT5)."""
    try:
        mt5_acc = mt5_service.check_health()
        if mt5_acc.get("status") == "connected" and mt5_acc.get("balance") and mt5_acc["balance"] > 0:
            portfolio.balance_usd = mt5_acc["balance"]
            db.commit()
            logger.info(f"  [SYNC] {label}: portfolio {portfolio.algorithm_name} cash balance from MT5: {portfolio.balance_usd} (equity {mt5_acc.get('equity')})")
    except Exception as e:
        logger.error(f"  [SYNC] Failed to sync MT5 balance: {e}")

def close_mt5_position(f_pos, comment):
    """
    Close one MT5 position by its ticket (never by sending an opposite order:
    on a hedging account that opens a second position instead of closing).
    Returns {"ok": bool, "price": float|None, "profit": float|None, "message": str}.
    """
    if not f_pos.ticket_id:
        return {"ok": False, "message": f"{f_pos.symbol} position has no MT5 ticket; refusing blind close"}
    res = mt5_service.close_position(f_pos.ticket_id, comment=comment)
    if res.get("status") == "success":
        profit = res.get("profit")
        if profit is not None:
            profit += (res.get("commission") or 0) + (res.get("swap") or 0)
        return {"ok": True, "price": res.get("price"), "profit": profit, "message": "already closed" if res.get("already_closed") else "closed"}
    if res.get("status") == "not_found":
        return {"ok": True, "price": None, "profit": None, "message": "position not found on MT5"}
    return {"ok": False, "message": res.get("message", "Unknown error")}

def reconcile_mt5_positions(db, portfolio, tradable_symbols):
    """
    Make futures_positions match what is really open on MT5:
      - DB position whose ticket is gone from MT5 -> closed by broker (SL/TP/manual): record real P&L
      - DB position whose volume/entry differs      -> update from MT5
      - MT5 position (our magic) not tracked in DB  -> adopt it if it belongs to this portfolio (owns_mt5_position)
    Returns False if MT5 positions could not be fetched (caller must not trade blind).
    """
    mt5_positions = mt5_service.get_open_positions()
    if mt5_positions is None:
        return False
    open_by_ticket = {str(p.get('ticket')): p for p in mt5_positions}

    f_positions = db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == portfolio.id).all()
    for f_pos in f_positions:
        mp = open_by_ticket.get(str(f_pos.ticket_id)) if f_pos.ticket_id else None
        if mp:
            mp_dir = "LONG" if mp.get('type') == 0 else "SHORT"
            if abs(float(mp['volume']) - f_pos.amount) > 1e-9 or mp_dir != f_pos.direction or abs(float(mp['price_open']) - f_pos.avg_entry_price) > 1e-6:
                msg = (f"MT5 SYNC: corrected {f_pos.symbol} #{f_pos.ticket_id} from {f_pos.direction} {f_pos.amount}@{f_pos.avg_entry_price} "
                       f"to {mp_dir} {mp['volume']}@{mp['price_open']}")
                logger.warning(f"  {msg}")
                f_pos.amount, f_pos.direction, f_pos.avg_entry_price = float(mp['volume']), mp_dir, float(mp['price_open'])
                f_pos.sl, f_pos.tp = (mp.get('sl') or None), (mp.get('tp') or None)
                db.commit()
                log_system_event(db, portfolio.id, msg)
            continue

        if not f_pos.ticket_id:
            logger.warning(f"  MT5 SYNC: {f_pos.symbol} DB position has no ticket; cannot reconcile")
            continue

        deals = mt5_service.get_position_deals(f_pos.ticket_id)
        if not deals:
            logger.warning(f"  MT5 SYNC: #{f_pos.ticket_id} not open on MT5 and no exit deals found; leaving DB position untouched")
            continue

        exit_price = float(deals['price'])
        profit_pct, _ = calc_futures_pnl(f_pos, exit_price, portfolio.algo_type)
        profit_usd = (deals.get('profit') or 0) + (deals.get('commission') or 0) + (deals.get('swap') or 0)
        why = MT5_DEAL_REASONS.get(deals.get('reason'), f"reason {deals.get('reason')}")
        msg = f"MT5 SYNC: {f_pos.symbol} #{f_pos.ticket_id} was closed on MT5 ({why}) at {exit_price}, P&L {profit_usd:.2f}"
        logger.info(f"  {msg}")
        db.add(FuturesTrade(portfolio_id=portfolio.id, symbol=f_pos.symbol, direction=f_pos.direction, action="CLOSE", amount=f_pos.amount,
                            price=exit_price, profit_pct=profit_pct, profit_usd=profit_usd, reason=msg, ticket_id=f_pos.ticket_id))
        db.delete(f_pos)
        db.commit()
        log_system_event(db, portfolio.id, msg)

    sole_owner = db.query(Portfolio).filter(Portfolio.id != portfolio.id, Portfolio.is_deleted == 0, Portfolio.algo_type == 'forex',
                                            Portfolio.execution_type == 'real').count() == 0
    tracked = {str(t[0]) for t in db.query(FuturesPosition.ticket_id).filter(FuturesPosition.ticket_id.isnot(None)).all()}
    for ticket, mp in open_by_ticket.items():
        if ticket in tracked or mp.get('magic') != MT5_MAGIC or mp.get('symbol') not in tradable_symbols:
            continue
        if not owns_mt5_position(portfolio.id, mp.get('comment'), sole_owner):
            logger.warning(f"  MT5 SYNC: ignoring {mp['symbol']} #{ticket} (comment '{mp.get('comment')}'): not opened by portfolio {portfolio.id}")
            continue
        direction = "LONG" if mp.get('type') == 0 else "SHORT"
        msg = (f"MT5 SYNC: adopted untracked MT5 position {mp['symbol']} #{ticket} {direction} {mp['volume']}@{mp['price_open']} "
               f"(comment '{mp.get('comment')}'); engine will manage it from now on")
        logger.warning(f"  {msg}")
        db.add(FuturesPosition(portfolio_id=portfolio.id, symbol=mp['symbol'], direction=direction, amount=float(mp['volume']),
                               avg_entry_price=float(mp['price_open']), sl=(mp.get('sl') or None), tp=(mp.get('tp') or None), ticket_id=ticket))
        db.add(FuturesTrade(portfolio_id=portfolio.id, symbol=mp['symbol'], direction=direction, action="OPEN", amount=float(mp['volume']),
                            price=float(mp['price_open']), reason=msg, ticket_id=ticket))
        db.commit()
        log_system_event(db, portfolio.id, msg)
    return True

def monitor_forex_positions(portfolio_id: int):
    """
    Run hourly to check Trailing Stop and Emergency Exit for Forex positions.
    """
    db = SessionLocal()
    try:
        portfolio = db.query(Portfolio).filter(Portfolio.id == portfolio_id).first()
        if not portfolio: return
        
        is_real = getattr(portfolio, 'execution_type', 'paper') == 'real'
        if is_real and not reconcile_mt5_positions(db, portfolio, {"XAUUSDc"}):
            logger.error("Monitor: could not fetch MT5 positions; skipping this run")
            return

        f_positions = db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == portfolio_id).all()
        if not f_positions: return
        
        # We need live prices
        symbols = [p.symbol for p in f_positions]
        prices_data = data_fetcher.get_market_data(symbols, algo_type='forex')
        if not prices_data: return
        
        for f_pos in f_positions:
            if f_pos.symbol not in prices_data: continue
            current_price = float(prices_data[f_pos.symbol]['close'].iloc[-1])
            entry_price = f_pos.avg_entry_price
            entry_atr = getattr(f_pos, 'entry_atr', 0)
            
            if not entry_atr: continue # Backward compatibility
            
            # 1. Trailing Stop (move SL to breakeven once price runs 1.5 ATR in our favour)
            new_sl = None
            if f_pos.direction == "LONG" and (current_price - entry_price) >= 1.5 * entry_atr:
                new_sl = max(f_pos.sl or 0, entry_price)
            elif f_pos.direction == "SHORT" and (entry_price - current_price) >= 1.5 * entry_atr:
                new_sl = min(f_pos.sl or float('inf'), entry_price)
            if new_sl is not None and new_sl != f_pos.sl and f_pos.ticket_id:
                res = mt5_service.modify_position(f_pos.ticket_id, new_sl, f_pos.tp or 0)
                if res.get("status") == "success":
                    f_pos.sl = new_sl
                    db.commit()
                    msg = f"TRAILING STOP: {f_pos.symbol} {f_pos.direction} #{f_pos.ticket_id} SL moved to {new_sl} (price {current_price})"
                    logger.info(msg)
                    log_system_event(db, portfolio.id, msg)
                else:
                    logger.error(f"Trailing Stop modify failed for #{f_pos.ticket_id}: {res.get('message')}")
                            
            # 2. Emergency Exit
            raw_risk = getattr(f_pos, 'raw_risk_pct', 0)
            if raw_risk and raw_risk > 0.10:
                is_emergency = False
                if f_pos.direction == "LONG" and (entry_price - current_price) >= 0.8 * entry_atr:
                    is_emergency = True
                elif f_pos.direction == "SHORT" and (current_price - entry_price) >= 0.8 * entry_atr:
                    is_emergency = True
                    
                if is_emergency:
                    exit_price, profit_usd = current_price, None
                    if is_real:
                        res = close_mt5_position(f_pos, comment="Emergency Exit")
                        if not res["ok"]:
                            msg = f"EMERGENCY EXIT FAILED: {f_pos.symbol} #{f_pos.ticket_id}: {res['message']}"
                            logger.error(msg)
                            log_system_event(db, portfolio.id, msg)
                            continue
                        exit_price = res.get("price") or current_price
                        profit_usd = res.get("profit")
                            
                    profit_pct, calc_usd = calc_futures_pnl(f_pos, exit_price, portfolio.algo_type)
                    if profit_usd is None:
                        profit_usd = calc_usd
                    msg = f"EMERGENCY EXIT: {f_pos.symbol} {f_pos.direction} #{f_pos.ticket_id} closed at {exit_price} (adverse move >= 0.8 ATR), P&L {profit_usd:.2f}"
                    logger.info(msg)
                    f_trade = FuturesTrade(portfolio_id=portfolio.id, symbol=f_pos.symbol, direction=f_pos.direction, action="CLOSE", amount=f_pos.amount, price=exit_price, profit_pct=profit_pct, profit_usd=profit_usd, reason="Emergency Exit", ticket_id=f_pos.ticket_id)
                    db.add(f_trade)
                    db.delete(f_pos)
                    db.commit()
                    log_system_event(db, portfolio.id, msg)

        if is_real:
            sync_mt5_balance(db, portfolio, "after monitor")

    except Exception as e:
        logger.error(f"Error in monitor_forex_positions: {e}")
        traceback.print_exc()
    finally:
        db.close()


def mt5_order_comment(portfolio_id):
    """MT5 order comment that tags which portfolio opened the order (several portfolios can share one MT5 account)."""
    return f"FT-P{portfolio_id}"

def owns_mt5_position(portfolio_id, comment, sole_owner):
    """Orders tagged FT-P<id> belong to that portfolio only. Orders without a tag (opened before tagging) are
    accepted only when this is the only real forex portfolio, because otherwise the owner is unknown."""
    tag = re.match(r"FT-P(\d+)$", (comment or "").strip())
    return int(tag.group(1)) == portfolio_id if tag else sole_owner

def _algo_module(portfolio):
    if not portfolio.file_name:
        return None
    try:
        return importlib.import_module(f"algorithms.{portfolio.file_name.replace('.py', '')}")
    except Exception as e:
        logger.error(f"Failed to load algorithm {portfolio.file_name}: {e}")
        return None


def _is_orders_mode(portfolio):
    mod = _algo_module(portfolio)
    return getattr(mod, "MODE", None) == "orders"


def run_orders_portfolio(db, portfolio):
    """Run an orders-mode algorithm: it reads Binance itself and opens / closes its own lots (paper or real)."""
    mod = _algo_module(portfolio)
    lines = []

    def log(msg):
        logger.info(f"  [{portfolio.algorithm_name}] {msg}")
        lines.append(str(msg))
    try:
        summary = mod.run(db, portfolio, log)
        status = "ok"
    except Exception as e:
        db.rollback()
        summary = {"error": str(e)}
        status = "error"
        log(f"ERROR: {e}")
        logger.error(traceback.format_exc())
    db.add(EngineLog(portfolio_id=portfolio.id, logs_json=safe_dumps({
        "SYSTEM": {"decision_logic": "\n".join(lines[-200:]), "status": status, "summary": summary}})))
    db.commit()


def tick_engine(algo_name=None, portfolio_id=None):
    """
    Core paper trading engine loop.
    Supports running a single portfolio (by id, or by name for backward compatibility) or all of them.
    Paused portfolios are always skipped.
    """
    # Get or create a lock for this specific execution scope
    if portfolio_id is not None:
        lock_key = f"P{portfolio_id}"
    else:
        lock_key = algo_name if algo_name else "ALL"
    with lock_for_locks:
        if lock_key not in engine_locks:
            engine_locks[lock_key] = threading.Lock()
        algo_lock = engine_locks[lock_key]
        
    if not algo_lock.acquire(blocking=False):
        logger.warning(f"Engine tick for {lock_key} is already running. Skipping this concurrent tick request.")
        return
        
    set_trace_id(f"Tick-{lock_key.replace(' ', '')}-{str(uuid.uuid4())[:6]}")
        
    db = SessionLocal()
    try:
        logger.info(f"=== Engine Tick Started for {lock_key} ===")
    
        # 1. Fetch Market Data (Optimization: Only fetch for the specific algo's holdings if algo_name provided)
        query = db.query(Portfolio).filter(Portfolio.is_deleted == 0, Portfolio.is_paused == 0)
        if portfolio_id is not None:
            query = query.filter(Portfolio.id == portfolio_id)
        elif algo_name:
            query = query.filter(Portfolio.algorithm_name == algo_name)
        active_portfolios = query.all()
        
        if not active_portfolios:
            logger.warning(f"No active portfolios found for {lock_key}.")
            return

        # Orders-mode algorithms (v15 family) fetch their own data and manage their own lots.
        legacy = []
        for port in active_portfolios:
            if _is_orders_mode(port):
                run_orders_portfolio(db, port)
            else:
                legacy.append(port)
        active_portfolios = legacy
        if not active_portfolios:
            return
            
        # Get holdings for these specific portfolios
        holding_symbols = []
        for port in active_portfolios:
            positions = db.query(Position).filter(Position.portfolio_id == port.id).all()
            holding_symbols.extend([p.symbol for p in positions])
            # Also get futures positions
            f_positions = db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == port.id).all()
            holding_symbols.extend([p.symbol for p in f_positions])
            
        holding_symbols = list(set(holding_symbols))
        
        logger.info(f"Step 1: Fetching current market data...")
        market_data_by_type = {}
        for port in active_portfolios:
            algo_type = getattr(port, "algo_type", "crypto")
            if algo_type not in market_data_by_type:
                market_data_by_type[algo_type] = []
                
            positions = db.query(Position).filter(Position.portfolio_id == port.id).all()
            market_data_by_type[algo_type].extend([p.symbol for p in positions])
            
            f_positions = db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == port.id).all()
            market_data_by_type[algo_type].extend([p.symbol for p in f_positions])

        all_market_data = {}
        for algo_type, symbols in market_data_by_type.items():
            symbols = list(set(symbols))
            data = data_fetcher.get_market_data(symbols, algo_type=algo_type)
            if data:
                all_market_data.update(data)
                
        if not all_market_data:
            logger.error("Failed to fetch market data. Aborting tick.")
            return
            
        logger.info(f"Successfully fetched market data for {len(all_market_data)} symbols.")
        market_data = all_market_data
        
        for portfolio in active_portfolios:
            current_algo_name = portfolio.algorithm_name
            if not portfolio.file_name:
                logger.warning(f"Portfolio {current_algo_name} has no file_name. Skipping.")
                continue
            
            algo_type = getattr(portfolio, 'algo_type', 'crypto')
            if algo_type == 'forex':
                is_open, close_reason = mt5_service.is_forex_market_open()
                if not is_open:
                    logger.info(f"Skipping {current_algo_name}: {close_reason}")
                    engine_log = EngineLog(
                        portfolio_id=portfolio.id,
                        logs_json=safe_dumps({"SYSTEM": {"decision_logic": close_reason}})
                    )
                    db.add(engine_log)
                    db.commit()
                    continue
            
            try:
                module_name = f"algorithms.{portfolio.file_name.replace('.py', '')}"
                algo_module = importlib.import_module(module_name)
                algo_func = algo_module.get_target_allocations
            except Exception as e:
                logger.error(f"Failed to load algorithm {portfolio.file_name} for {current_algo_name}: {e}")
                continue
                
            # --- SYNC REAL ACCOUNT BALANCE ---
            execution_type = getattr(portfolio, 'execution_type', 'paper')
            if execution_type == 'real' and algo_type == 'forex':
                # Reconcile DB positions with MT5 before deciding anything; never trade blind
                if not reconcile_mt5_positions(db, portfolio, set(market_data.keys())):
                    msg = "MT5 SYNC FAILED: could not fetch open positions from bridge. Skipping tick to avoid duplicate orders."
                    logger.error(f"  {msg}")
                    log_system_event(db, portfolio.id, msg)
                    continue
                sync_mt5_balance(db, portfolio, "before tick")
            # ---------------------------------
                
            logger.info(f"Step 2: Processing algorithm '{current_algo_name}'... Current Balance: ${portfolio.balance_usd:.2f}")
            
            # 3. Get current holdings
            positions = db.query(Position).filter(Position.portfolio_id == portfolio.id).all()
            current_holdings = [p.symbol for p in positions]
            logger.info(f"  Current holdings for {current_algo_name}: {current_holdings}")

            # 3a. Per-algo FIXED universe (isolated to this portfolio).
            # Some algos (e.g. ML Predict Entry Point) scan a fixed basket rather
            # than the shared top-volume list. If the module declares UNIVERSE,
            # fetch any basket symbols missing from the shared market_data so the
            # engine has prices to BOTH score and execute them. Algos that do not
            # declare UNIVERSE keep the shared market_data unchanged.
            pf_market_data = market_data
            algo_universe = getattr(algo_module, 'UNIVERSE', None)
            if algo_universe:
                pf_market_data = dict(market_data)
                missing = [s for s in algo_universe if s not in pf_market_data]
                fetched = 0
                for s in missing:
                    try:
                        df_s = data_fetcher.fetch_klines(s, interval="4h", algo_type=algo_type)
                        if df_s is not None and not df_s.empty:
                            pf_market_data[s] = df_s
                            fetched += 1
                    except Exception as e:
                        logger.warning(f"  [universe] {s} fetch failed: {e}")
                logger.info(f"  [universe] {current_algo_name}: fetched {fetched}/{len(missing)} "
                            f"basket symbols (scan set {len(pf_market_data)})")

            # Calculate total portfolio value (cash + assets)
            total_value = portfolio.balance_usd
            current_prices = {}
            for sym, df in pf_market_data.items():
                current_prices[sym] = float(df['close'].iloc[-1])
                
            for pos in positions:
                if pos.symbol in current_prices:
                    total_value += pos.amount * current_prices[pos.symbol]
                    
            logger.info(f"  Total Estimated Value: ${total_value:.2f}")
            
            # 3.5. Execute pending Stop Loss & Take Profit (Paper Trading Simulation)
            for pos in positions[:]:
                if pos.symbol in current_prices:
                    current_price = current_prices[pos.symbol]
                    gain_pct = (current_price - pos.avg_entry_price) / pos.avg_entry_price
                    
                    # Hardcoded defaults for V9 / Spot algorithms (-10% SL, +30% TP)
                    # (Bypass for v5 algorithms so they can manage their own exits)
                    is_v5 = (portfolio.file_name or "").lower().startswith("v5")
                    if not is_v5 and (gain_pct <= -0.10 or gain_pct >= 0.30):
                        reason_msg = f"TAKE PROFIT (+{gain_pct*100:.1f}%)" if gain_pct >= 0.30 else f"STOP LOSS ({gain_pct*100:.1f}%)"
                        logger.info(f"  {reason_msg} triggered for {pos.symbol} at {current_price:.4f}")
                        portfolio.balance_usd += pos.amount * current_price
                        
                        trade = Trade(portfolio_id=portfolio.id, symbol=pos.symbol, action="SELL", amount=pos.amount, price=current_price, profit_pct=gain_pct*100, reason=reason_msg)
                        db.add(trade)
                        db.delete(pos)
                        db.commit()
                        
                        
                        positions.remove(pos)
                        if pos.symbol in current_holdings:
                            current_holdings.remove(pos.symbol)
            # 3.6. Execute pending Stop Loss & Take Profit for Futures (Paper Trading Simulation)
            # Real MT5 accounts: SL/TP fire on the broker side and are picked up by reconcile_mt5_positions
            is_real_forex = getattr(portfolio, 'execution_type', 'paper') == 'real' and algo_type == 'forex'
            f_positions = [] if is_real_forex else db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == portfolio.id).all()
            for f_pos in f_positions[:]:
                if f_pos.symbol in current_prices:
                    current_price = current_prices[f_pos.symbol]
                    close_reason = None
                    
                    if f_pos.direction == "LONG":
                        if f_pos.sl and current_price <= f_pos.sl:
                            close_reason = "STOP LOSS"
                        elif f_pos.tp and current_price >= f_pos.tp:
                            close_reason = "TAKE PROFIT"
                    else: # SHORT
                        if f_pos.sl and current_price >= f_pos.sl:
                            close_reason = "STOP LOSS"
                        elif f_pos.tp and current_price <= f_pos.tp:
                            close_reason = "TAKE PROFIT"
                            
                    if close_reason:
                        profit_pct = ((current_price - f_pos.avg_entry_price) / f_pos.avg_entry_price) * 100 if f_pos.direction == "LONG" else ((f_pos.avg_entry_price - current_price) / f_pos.avg_entry_price) * 100
                        logger.info(f"  Futures {close_reason} ({profit_pct:.1f}%) triggered for {f_pos.symbol} at {current_price:.4f}")
                        
                        _, profit_usd = calc_futures_pnl(f_pos, current_price, algo_type)
                        portfolio.balance_usd += profit_usd
                        
                        f_trade = FuturesTrade(portfolio_id=portfolio.id, symbol=f_pos.symbol, direction=f_pos.direction, action="CLOSE", amount=f_pos.amount, price=current_price, profit_pct=profit_pct, profit_usd=profit_usd, reason=f"{close_reason} ({profit_pct:.1f}%)")
                        db.add(f_trade)
                        db.commit()
                        db.refresh(f_trade)
                        
                            
                        db.delete(f_pos)
                        db.commit()
                        f_positions.remove(f_pos)
                        if f_pos.symbol in current_holdings:
                            current_holdings.remove(f_pos.symbol)
            
            # 4. Get target allocations
            
            past_trades = db.query(FuturesTrade).filter(
                FuturesTrade.portfolio_id == portfolio.id,
                FuturesTrade.action == "CLOSE"
            ).order_by(FuturesTrade.timestamp.asc()).all()
            
            trade_history = [1 if (t.profit_pct and t.profit_pct > 0) else 0 for t in past_trades]
            
            logger.info(f"Step 3: Calculating target allocations for {current_algo_name}... (Found {len(trade_history)} past trades)")
            
            kwargs = {"current_holdings": current_holdings, "total_value": total_value}
            sig = inspect.signature(algo_func)
            if 'trade_history' in sig.parameters:
                kwargs['trade_history'] = trade_history
            if 'live_execute' in sig.parameters:
                kwargs['live_execute'] = getattr(portfolio, 'execution_type', 'paper') == 'real'
                
            targets, symbol_reasons = algo_func(pf_market_data, **kwargs)
            logger.info(f"  Target Allocations: {targets}")
            
            # Save Engine Log for calculation process
            engine_log = EngineLog(
                portfolio_id=portfolio.id,
                logs_json=safe_dumps(symbol_reasons)
            )
            db.add(engine_log)
            db.commit()
            
            # 5. Execute Trades (Sells first to free up cash)
            logger.info(f"Step 4: Executing Trades for {current_algo_name}...")
            # Execute Trades for Futures and Spot
            
            # Fetch futures positions
            f_positions = db.query(FuturesPosition).filter(FuturesPosition.portfolio_id == portfolio.id).all()
            
            # First, close out any positions (Spot or Futures) where target is 0 or opposite direction or fell out of targets
            # Spot Closure (Legacy)
            for pos in positions[:]:
                target_weight = float(targets.get(pos.symbol, 0.0))
                current_price = current_prices.get(pos.symbol)
                
                if current_price and target_weight <= 0:
                    profit_pct = ((current_price - pos.avg_entry_price) / pos.avg_entry_price) * 100
                    
                    if getattr(portfolio, 'execution_type', 'paper') == 'real':
                        algo_type = getattr(portfolio, 'algo_type', 'crypto')
                        if algo_type == 'crypto':
                            binance_service.execute_trade(pos.symbol, "SELL", pos.amount)
                            
                    portfolio.balance_usd += pos.amount * current_price
                    trade = Trade(portfolio_id=portfolio.id, symbol=pos.symbol, action="SELL", amount=pos.amount, price=current_price, profit_pct=profit_pct, reason=safe_dumps(symbol_reasons.get(pos.symbol)))
                    db.add(trade)
                    db.delete(pos)
                    db.commit()
                    
            
            # Futures Closure
            for f_pos in f_positions[:]:
                target_weight = float(targets.get(f_pos.symbol, 0.0))
                current_price = current_prices.get(f_pos.symbol)
                
                if current_price:
                    # Early Exit (Momentum Guard) check
                    should_early_exit = False
                    raw_risk = getattr(f_pos, 'raw_risk_pct', 0)
                    if raw_risk and raw_risk > 0.10:
                        state_data = symbol_reasons.get(f_pos.symbol, {})
                        is_trending = state_data.get("is_trending", True)
                        kalman_momentum = state_data.get("kalman_momentum", 0)
                        
                        momentum_flip = (f_pos.direction == "LONG" and kalman_momentum < 0) or \
                                        (f_pos.direction == "SHORT" and kalman_momentum > 0)
                                        
                        if not is_trending or momentum_flip:
                            should_early_exit = True
                            logger.info(f"Momentum Guard: Early Exit triggered for {f_pos.symbol}")
                            
                    # If target is 0, or we need to flip direction, OR should_early_exit
                    if should_early_exit or target_weight == 0 or (target_weight > 0 and f_pos.direction == 'SHORT') or (target_weight < 0 and f_pos.direction == 'LONG'):
                        exit_price = current_price
                        realized_usd = None
                        
                        reason_msg = "Momentum Guard: Early Exit" if should_early_exit else safe_dumps(symbol_reasons.get(f_pos.symbol))
                        if getattr(portfolio, 'execution_type', 'paper') == 'real':
                            algo_type = getattr(portfolio, 'algo_type', 'crypto')
                            close_dir = "LONG" if f_pos.direction == "SHORT" else "SHORT"
                            
                            execution_success = True
                            if algo_type == 'crypto':
                                try:
                                    binance_service.execute_futures_trade(f_pos.symbol, close_dir, f_pos.amount)
                                except Exception as e:
                                    logger.error(f"Binance close failed: {e}")
                                    execution_success = False
                            elif algo_type == 'forex':
                                res = close_mt5_position(f_pos, comment="Close position")
                                if not res["ok"]:
                                    msg = f"MT5 CLOSE FAILED: {f_pos.symbol} #{f_pos.ticket_id}: {res['message']}"
                                    logger.error(msg)
                                    log_system_event(db, portfolio.id, msg)
                                    execution_success = False
                                else:
                                    exit_price = res.get("price") or current_price
                                    realized_usd = res.get("profit")
                                    log_system_event(db, portfolio.id, f"MT5 CLOSE: {f_pos.symbol} {f_pos.direction} #{f_pos.ticket_id} {res['message']} at {exit_price}, P&L {realized_usd}")
                                    
                            if not execution_success:
                                continue # skip saving this trade since execution failed
                                
                        profit_pct, profit_usd = calc_futures_pnl(f_pos, exit_price, algo_type)
                        if realized_usd is not None:
                            profit_usd = realized_usd
                        # Real MT5 accounts: balance is re-synced from MT5 after the tick (no double counting)
                        if not is_real_forex:
                            portfolio.balance_usd += profit_usd
                        
                        f_trade = FuturesTrade(portfolio_id=portfolio.id, symbol=f_pos.symbol, direction=f_pos.direction, action="CLOSE", amount=f_pos.amount, price=exit_price, profit_pct=profit_pct, profit_usd=profit_usd, reason=reason_msg, ticket_id=f_pos.ticket_id)
                        db.add(f_trade)
                        db.commit()
                        db.refresh(f_trade)
                        
                            
                        db.delete(f_pos)
                        db.commit()
                        f_positions.remove(f_pos)

            # Next, open new positions
            for sym, target_weight in targets.items():
                target_weight = float(target_weight)
                current_price = current_prices.get(sym)
                if not current_price and sym in symbol_reasons and 'price' in symbol_reasons[sym]:
                    current_price = symbol_reasons[sym]['price']
                    
                if not current_price or target_weight == 0: continue
                
                # DD-adjusted Kelly (Only for forex/V43)
                raw_risk = abs(target_weight)
                entry_atr = symbol_reasons.get(sym, {}).get("atr", 0)
                
                if getattr(portfolio, 'algo_type', 'crypto') == 'forex':
                    if getattr(portfolio, 'high_water_mark', None) is None:
                        portfolio.high_water_mark = portfolio.initial_balance
                        
                    if portfolio.balance_usd > portfolio.high_water_mark:
                        portfolio.high_water_mark = portfolio.balance_usd
                        db.commit()
                        
                    if portfolio.high_water_mark > 0:
                        dd_ratio = (portfolio.balance_usd / portfolio.high_water_mark) ** 2
                        target_weight = target_weight * dd_ratio
                        logger.info(f"  DD-adjusted Kelly for {sym}: {raw_risk*100:.2f}% -> {abs(target_weight)*100:.2f}%")
                
                target_usd = total_value * abs(target_weight)
                
                if getattr(portfolio, 'algo_type', 'crypto') == 'forex':
                    # คำนวณ Lot Size ตามความเสี่ยง (Risk-based Lot Sizing)
                    # Cent Account (เช่น XAUUSDc): Balance หน่วย USC, P&L ก็ USC ทั้งหมด
                    # ดังนั้น ใช้ target_usd (USC) ตรงๆ ได้เลย ไม่ต้องแปลงหน่วย
                    reason_data = symbol_reasons.get(sym, {})
                    sl_val = reason_data.get("sl")
                    
                    # Contract Size: XAU = 100 oz/lot, คู่เงินปกติ = 100,000 units/lot
                    contract_size = 100 if "XAU" in sym.upper() else 100000
                    
                    if sl_val and current_price != sl_val:
                        sl_distance = abs(current_price - float(sl_val))
                    else:
                        sl_distance = current_price * 0.01 # Fallback 1%
                        
                    # สูตร: Lot Size = จำนวนเงินที่จะยอมเสีย / (ระยะ SL * Contract Size)
                    buy_amount = target_usd / (sl_distance * contract_size)
                    buy_amount = round(buy_amount, 2)
                    if buy_amount < 0.01:
                        buy_amount = 0.01
                else:
                    # ของเก่าสำหรับ Crypto Spot
                    buy_amount = target_usd / current_price
                
                # Is it a futures algorithm?
                if getattr(portfolio, 'trading_type', 'spot') == 'future' or target_weight < 0:
                    f_pos = next((p for p in f_positions if p.symbol == sym), None)
                    if not f_pos:
                        direction = "LONG" if target_weight > 0 else "SHORT"
                        
                        execution_success = True
                        ticket_id = None
                        if getattr(portfolio, 'execution_type', 'paper') == 'real':
                            algo_type = getattr(portfolio, 'algo_type', 'crypto')
                            if algo_type == 'crypto':
                                try:
                                    binance_service.execute_futures_trade(sym, direction, buy_amount)
                                except Exception as e:
                                    logger.error(f"Binance trade failed: {e}")
                                    execution_success = False
                            elif algo_type == 'forex':
                                # Any MT5 position for this symbol was already adopted into f_positions by
                                # reconcile_mt5_positions, so reaching here means MT5 really has nothing open.
                                raw_sl = symbol_reasons.get(sym, {}).get("sl")
                                raw_tp = symbol_reasons.get(sym, {}).get("tp")
                                sl_val_api = round(float(raw_sl), 3) if raw_sl not in (None, "", "None", "null") else 0.0
                                tp_val_api = round(float(raw_tp), 3) if raw_tp not in (None, "", "None", "null") else 0.0
                                
                                res = mt5_service.execute_trade(sym, direction, buy_amount, sl=sl_val_api, tp=tp_val_api, comment=mt5_order_comment(portfolio.id))
                                if res.get("status") != "success":
                                    msg = res.get('message', '')
                                    if "closed" in msg.lower():
                                        logger.info(f"Skipping trade, MT5 Market is closed.")
                                    else:
                                        logger.error(f"MT5 open failed: {msg}")
                                    log_system_event(db, portfolio.id, f"MT5 OPEN FAILED: {direction} {buy_amount} {sym}: {msg}")
                                    execution_success = False
                                else:
                                    ticket_id = res.get("ticket")
                                    if res.get("price"):
                                        current_price = float(res["price"])
                                    if res.get("volume"):
                                        buy_amount = float(res["volume"])
                                    log_system_event(db, portfolio.id, f"MT5 OPEN: {direction} {buy_amount} {sym} #{ticket_id} at {current_price} (SL {sl_val_api}, TP {tp_val_api})")
                                    
                        if execution_success:
                            sl_val = symbol_reasons.get(sym, {}).get("sl")
                            tp_val = symbol_reasons.get(sym, {}).get("tp")
                            try:
                                sl_val = round(float(sl_val), 3) if sl_val not in (None, "", "None", "null") else None
                            except:
                                sl_val = None
                            try:
                                tp_val = round(float(tp_val), 3) if tp_val not in (None, "", "None", "null") else None
                            except:
                                tp_val = None
                            
                            safe_ticket_id = str(ticket_id) if ticket_id is not None else None
                            new_f_pos = FuturesPosition(portfolio_id=portfolio.id, symbol=sym, direction=direction, amount=buy_amount, avg_entry_price=current_price, sl=sl_val, tp=tp_val, ticket_id=safe_ticket_id, raw_risk_pct=raw_risk, entry_atr=entry_atr)
                            db.add(new_f_pos)
                            f_trade = FuturesTrade(portfolio_id=portfolio.id, symbol=sym, direction=direction, action="OPEN", amount=buy_amount, price=current_price, reason=safe_dumps(symbol_reasons.get(sym)), ticket_id=safe_ticket_id)
                            db.add(f_trade)
                            db.commit()
                else:
                    # Legacy Spot Buy
                    pos = next((p for p in positions if p.symbol == sym), None)
                    if not pos and portfolio.balance_usd >= target_usd * 0.99:
                        portfolio.balance_usd -= target_usd
                        
                        if getattr(portfolio, 'execution_type', 'paper') == 'real':
                            algo_type = getattr(portfolio, 'algo_type', 'crypto')
                            if algo_type == 'crypto':
                                binance_service.execute_trade(sym, "LONG", buy_amount)
                                
                        new_pos = Position(portfolio_id=portfolio.id, symbol=sym, amount=buy_amount, avg_entry_price=current_price)
                        db.add(new_pos)
                        trade = Trade(portfolio_id=portfolio.id, symbol=sym, action="BUY", amount=buy_amount, price=current_price, reason=safe_dumps(symbol_reasons.get(sym)))
                        db.add(trade)
                        db.commit()

            if is_real_forex:
                sync_mt5_balance(db, portfolio, "after tick")

        # Step 5: Clean up old logs if enabled
        cleanup_old_logs(db)
        
    except Exception as e:
        logger.error(f"Engine Tick Error: {e}")
        traceback.print_exc()
        if db:
            db.rollback()
    finally:
        if db:
            db.close()
        algo_lock.release()
        
    logger.info(f"=== Engine Tick Completed for {lock_key} ===")

if __name__ == "__main__":
    tick_engine()
