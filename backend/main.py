from trading import memory
memory.tune()                                       # before pandas: the settings only count for memory taken after them
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import traceback
from datetime import datetime, timedelta, timezone
import threading
import time
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import text, inspect
from typing import List
import uvicorn

import database, schemas
from database import SessionLocal, Portfolio
import engine
from services import mt5_service
from algorithms import data_fetcher, v15_core
from trading import market, news_status, state
from apscheduler.schedulers.background import BackgroundScheduler
from auth import auth_router, get_current_admin
from logger_setup import setup_logger, set_trace_id
import uuid
import os
import importlib

logger = setup_logger("FastAPI")

def migrate_db(engine):
    try:
        inspector = inspect(engine)
        columns = [col['name'] for col in inspector.get_columns('portfolios')]
        fp_columns = [col['name'] for col in inspector.get_columns('futures_positions')]
        ft_columns = [col['name'] for col in inspector.get_columns('futures_trades')]
        
        with engine.begin() as conn:
            if 'is_hidden' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN is_hidden INTEGER DEFAULT 0"))
            if 'is_deleted' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN is_deleted INTEGER DEFAULT 0"))
            if 'file_name' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN file_name VARCHAR"))
            if 'trading_type' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN trading_type VARCHAR DEFAULT 'spot'"))
            if 'initial_balance' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN initial_balance FLOAT DEFAULT 10000.0"))
            if 'execution_type' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN execution_type VARCHAR DEFAULT 'paper'"))
            if 'algo_type' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN algo_type VARCHAR DEFAULT 'crypto'"))
            if 'high_water_mark' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN high_water_mark FLOAT"))
            if 'algorithm_id' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN algorithm_id INTEGER REFERENCES algorithms(id)"))
            if 'is_paused' not in columns:
                conn.execute(text("ALTER TABLE portfolios ADD COLUMN is_paused INTEGER DEFAULT 0"))
                
            # Migrate futures_positions
            if 'asset_class' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN asset_class VARCHAR"))
            if 'margin_type' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN margin_type VARCHAR DEFAULT 'cross'"))
            if 'liquidation_price' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN liquidation_price FLOAT"))
            if 'margin_used' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN margin_used FLOAT DEFAULT 0.0"))
            if 'accumulated_swap_or_funding' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN accumulated_swap_or_funding FLOAT DEFAULT 0.0"))
            if 'raw_risk_pct' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN raw_risk_pct FLOAT"))
            if 'entry_atr' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN entry_atr FLOAT"))
            if 'ticket_id' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN ticket_id VARCHAR"))
            if 'sl' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN sl FLOAT"))
            if 'tp' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN tp FLOAT"))
            if 'lot_kind' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN lot_kind VARCHAR"))
            if 'book' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN book INTEGER"))
            if 'entry_time' not in fp_columns:
                conn.execute(text(f"ALTER TABLE futures_positions ADD COLUMN entry_time {'TIMESTAMP' if engine.dialect.name == 'postgresql' else 'DATETIME'}"))
            if 'meta_json' not in fp_columns:
                conn.execute(text("ALTER TABLE futures_positions ADD COLUMN meta_json VARCHAR"))
                
            # Migrate futures_trades
            if 'asset_class' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN asset_class VARCHAR"))
            if 'margin_type' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN margin_type VARCHAR"))
            if 'commission' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN commission FLOAT DEFAULT 0.0"))
            if 'swap_or_funding' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN swap_or_funding FLOAT DEFAULT 0.0"))
            if 'net_profit_usd' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN net_profit_usd FLOAT"))
            if 'ticket_id' not in ft_columns:
                conn.execute(text("ALTER TABLE futures_trades ADD COLUMN ticket_id VARCHAR"))
    except Exception as e:
        print("Migration error:", e)

    # Portfolio names no longer need to be unique: many portfolios can run the same algorithm.
    # Separate transaction so a failure here can't roll back the column migrations above.
    try:
        inspector = inspect(engine)
        with engine.begin() as conn:
            for idx in inspector.get_indexes('portfolios'):
                if idx.get('column_names') == ['algorithm_name'] and idx.get('unique'):
                    conn.execute(text(f"DROP INDEX {idx['name']}"))
                    conn.execute(text(f"CREATE INDEX {idx['name']} ON portfolios (algorithm_name)"))
            if engine.dialect.name == 'postgresql':
                for uc in inspector.get_unique_constraints('portfolios'):
                    if uc.get('column_names') == ['algorithm_name']:
                        conn.execute(text(f'ALTER TABLE portfolios DROP CONSTRAINT "{uc["name"]}"'))

    except Exception as e:
        print("Index migration error:", e)

_ROUND = threading.Lock()                            # one 4h round at a time in this process

def _active_crypto(db):
    return db.query(Portfolio).filter(Portfolio.is_deleted == 0, Portfolio.is_paused == 0, Portfolio.algo_type == 'crypto').all()

def run_crypto_ticks(only=None):
    """The 4h round. only = portfolio ids to run (a round that was cut off); None = all."""
    if not _ROUND.acquire(blocking=False):
        logger.warning("a 4h round is already running -> not started again")
        return
    print("Scheduler running tick for ALL crypto algorithms...")
    db = SessionLocal()
    try:
        ids = [p.id for p in _active_crypto(db)]
        for pid in ids:
            if only is None or pid in only:
                engine.tick_engine(portfolio_id=pid)
    except Exception as e:
        print(f"Error in run_crypto_ticks: {e}")
    finally:
        db.close()
        _ROUND.release()

CATCH_UP_AFTER = timedelta(minutes=3)                # after a start: on a deploy the old server may still be finishing the round
CATCH_UP_WITHIN = timedelta(minutes=60)              # later than this the prices have moved on: wait for the next round
CATCH_UP_TRIES = 2                                   # per round: a round that kills the server must not kill it for an hour

REFUSED = "ERROR: Binance rate limit"                # a round that stopped before trading because Binance told this server to pause

def run_refused_round():
    """Every 5 minutes: a round that Binance refused is run again as soon as the pause is over (2 Jan 2027: a 48-minute pause cost the whole 03:00 round)."""
    if market._blocked_until[0] <= time.time():
        run_missed_round(refused_only=True)

def run_missed_round(refused_only=False):
    """Once after every start: run the current 4h round for the portfolios that have no log of it (the server died or restarted during it).
    refused_only: just the portfolios whose last log of this round says that Binance refused it."""
    db, ids = SessionLocal(), []
    try:
        now = database.get_bkk_time().replace(tzinfo=None)
        begin = (now - timedelta(hours=7)).replace(minute=0, second=0, microsecond=0)
        begin = begin - timedelta(hours=begin.hour % 4) + timedelta(hours=7)          # 4h close in Thai time, like the logs
        if now - begin > CATCH_UP_WITHIN or _ROUND.locked():
            return
        for p in _active_crypto(db):
            done = db.query(database.EngineLog).filter(database.EngineLog.portfolio_id == p.id, database.EngineLog.timestamp >= begin).order_by(database.EngineLog.timestamp.desc()).first()
            refused = done is not None and REFUSED in (done.logs_json or "")
            if (refused or (done is None and not refused_only)) and p.created_at and p.created_at.replace(tzinfo=None) < begin:
                ids.append(p.id)
        if not ids:
            return
        seen = state.get(db, "catch_up", default={}) or {}
        tries = seen.get("tries", 0) if seen.get("round") == str(begin) else 0
        if tries >= CATCH_UP_TRIES:
            logger.error(f"round {begin:%d %b %H:%M} was cut off {tries + 1} times -> waiting for the next one")
            return
        state.put(db, "catch_up", {"round": str(begin), "tries": tries + 1})          # written down first: this try may die too
        logger.warning(f"round {begin:%d %b %H:%M} is missing for portfolios {ids} -> running it now")
    except Exception as e:
        logger.error(f"check for a missed round failed: {e}")
        return
    finally:
        db.close()
    run_crypto_ticks(only=ids)

def run_order_guard():
    """Every 20 s: protect limit fills and finish orders whose answer was lost (real Binance portfolios only)."""
    db = SessionLocal()
    try:
        v15_core.guard(db)
    except Exception as e:
        print(f"Error in run_order_guard: {e}")
    finally:
        db.close()

def run_forex_ticks():
    print("Scheduler running tick for ALL forex algorithms...")
    db = SessionLocal()
    try:
        portfolios = db.query(Portfolio).filter(Portfolio.is_deleted == 0, Portfolio.is_paused == 0, Portfolio.algo_type == 'forex').all()
        for p in portfolios:
            engine.tick_engine(portfolio_id=p.id)
    except Exception as e:
        print(f"Error in run_forex_ticks: {e}")
    finally:
        db.close()

def run_forex_position_monitor():
    print("Scheduler running hourly forex position monitor...")
    is_open, reason = mt5_service.is_forex_market_open("XAUUSDc")
    if not is_open:
        print(f"Skipping monitor: {reason}")
        return
        
    db = SessionLocal()
    try:
        portfolios = db.query(Portfolio).filter(Portfolio.is_deleted == 0, Portfolio.is_paused == 0, Portfolio.algo_type == 'forex').all()
        for p in portfolios:
            engine.monitor_forex_positions(p.id)
    except Exception as e:
        print(f"Error in run_forex_position_monitor: {e}")
    finally:
        db.close()

DEFAULT_ALGORITHMS = {
    "V4.0 Aggressive": {"desc": "A momentum and volatility-based algorithm that aggressively enters top-performing assets during macro bull regimes, and liquidates entirely to USDT during bear regimes.", "file": "v4.py"},
    "V5.0 Low-Cap Sniper": {"desc": "Targets breakout Low-Cap gems (10M-300M Market Cap) on 4H candles with strict fundamental filters.", "file": "v5.py"},
    "V5.1 God Mode": {"desc": "An advanced portfolio allocator that dynamically rebalances based on market sentiment and volume anomalies, aiming for steady growth with managed drawdowns.", "file": "v5_1.py"},
    "V9 Kinetic God": {"desc": "Production Quantitative Scanner using Kinetic Energy Math, Calculus Deceleration, and dynamic Z-scores.", "file": "algo_v9_kinetic_god.py"},
    "V15 Listing Short": {"desc": "Shorts new Binance futures listings in 3 books (bar 3 / bar 6 / taker-selling), re-shorts and Upbit/OKX/Coinbase listing news; BNB hedge 75%; long overlay (trend, momentum, pump, money flow). Stop +30%, take profit -40%, trail 40%, 21 days. Monthly brake 10/15%, pauses at -30% in a month.", "file": "v15.py", "trading_type": "future"},
    "SMALL V10": {"desc": "V15 at 2x for small accounts: confident signals up to x4, max 3x per book, weekly sizing, brake 35/50%, 28-day hold, liquidity cap, scales down above $20k and $100k. Very volatile (research: a -50% month is normal).", "file": "small_v10.py", "trading_type": "future"},
    "50 + 50": {"desc": "V10 (small-account version) and N2, each at half size on one shared wallet. N2 shorts a coin after Upbit, OKX, Coinbase, KuCoin, Bybit, Binance spot or Bithumb lists it (stop +30%, target -40%, 28 days, BTC hedge). Research 2023-2026: smaller drawdowns than V10 alone (a -50% fall is still possible).", "file": "mix_50_50.py", "trading_type": "future"},
    "50 + 50 + legs": {"desc": "The 50 + 50 strategy (V10 and N2 at half size each) plus two long / short legs on the same wallet: every day long the top 20% and short the bottom 20% of the 50 most traded coins by taker buying (7 days) and by closeness to the 1-year high, up to 1x the wallet in total. Out of a coin for 7 days after a 20% move against it within 24 h; smaller when the legs swing more than usual. A -50% fall is still possible.", "file": "mix_50_50_legs.py", "trading_type": "future"},
    "ML Predict Entry Point": {"desc": "Pooled XGBoost model scoring P(+100%/30d rally starts here) per coin from strict n-1 features (scale-free TA + publication-lagged macro + Fear&Greed). Allocates to the top probabilities above the model's trained threshold.", "file": "ml_predict_entry.py"},
    "V43 Whipsaw Killer": {"desc": "The ultimate Gold Future AI using HMM and Kalman Filter with CHOP indicator to avoid fractal consolidations. Supports Exness MT5 Cent account.", "file": "v43.py", "algo_type": "forex", "trading_type": "future"},
}

ALGORITHMS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "algorithms")
NON_STRATEGY_FILES = {"backtester.py", "data_fetcher.py", "__init__.py", "v15_core.py", "n2_core.py", "legs_core.py"}

def seed_algorithm_library(db: Session):
    """Upsert the built-in algorithms into the library and link existing portfolios to them."""
    for name, data in DEFAULT_ALGORITHMS.items():
        algo = db.query(database.Algorithm).filter(database.Algorithm.name == name).first()
        if not algo:
            algo = database.Algorithm(name=name)
            db.add(algo)
        algo.description = data["desc"]
        algo.file_name = data["file"]
        algo.algo_type = data.get("algo_type", "crypto")
        algo.trading_type = data.get("trading_type", "spot")
    db.flush()

    # Existing portfolios (created before the library existed) -> link by file name,
    # registering any unknown file (e.g. AI-generated ones) as its own library entry.
    for port in db.query(Portfolio).filter(Portfolio.algorithm_id.is_(None), Portfolio.file_name.isnot(None)).all():
        algo = db.query(database.Algorithm).filter(database.Algorithm.file_name == port.file_name).first()
        if not algo:
            algo = database.Algorithm(
                name=port.algorithm_name, description=port.description, file_name=port.file_name,
                algo_type=port.algo_type or "crypto", trading_type=port.trading_type or "spot",
            )
            db.add(algo)
            db.flush()
        port.algorithm_id = algo.id
    db.commit()

def setup_50_50(db: Session):
    """Once, ordered by the user on 27 Dec 2026: the real SMALL V10 portfolio runs 50 + 50 from now on (same row: history, open trades and state stay;
    v15_core keeps the size of open trades), and a paper portfolio of the same strategy starts beside it."""
    real = db.query(Portfolio).filter(Portfolio.algorithm_name == "SMALL V10 - REAL $300", Portfolio.execution_type == "real", Portfolio.file_name == "small_v10.py", Portfolio.is_deleted == 0).all()
    algo = db.query(database.Algorithm).filter(database.Algorithm.file_name == "mix_50_50.py").first()
    if len(real) != 1 or algo is None:
        return
    p, paper = real[0], "50 + 50 - PAPER $300"
    p.algorithm_name, p.algorithm_id, p.file_name, p.description = "50 + 50 - REAL $300", algo.id, algo.file_name, algo.description
    if not db.query(Portfolio).filter(Portfolio.algorithm_name == paper, Portfolio.is_deleted == 0).first():
        db.add(Portfolio(algorithm_name=paper, algorithm_id=algo.id, file_name=algo.file_name, algo_type=algo.algo_type, trading_type=algo.trading_type, execution_type="paper",
                         balance_usd=300.0, initial_balance=300.0, high_water_mark=300.0, description=algo.description, is_paused=0, is_deleted=0))
    db.commit()
    logger.info(f"portfolio {p.id} now runs 50 + 50; paper portfolio created")

def setup_legs(db: Session):
    """Once, ordered by the user on 28 Dec 2026: the real 50 + 50 portfolio runs 50 + 50 + legs from now on (same row: history, open trades and state stay
    as they are), and a paper portfolio of the same strategy starts beside it. The paper 50 + 50 keeps running: it is what the legs have to beat."""
    real = db.query(Portfolio).filter(Portfolio.algorithm_name == "50 + 50 - REAL $300", Portfolio.execution_type == "real", Portfolio.file_name == "mix_50_50.py", Portfolio.is_deleted == 0).all()
    algo = db.query(database.Algorithm).filter(database.Algorithm.file_name == "mix_50_50_legs.py").first()
    if len(real) != 1 or algo is None:
        return
    p, paper = real[0], "50 + 50 + legs - PAPER $300"
    p.algorithm_name, p.algorithm_id, p.file_name, p.description = "50 + 50 + legs - REAL $300", algo.id, algo.file_name, algo.description
    if not db.query(Portfolio).filter(Portfolio.algorithm_name == paper, Portfolio.is_deleted == 0).first():
        db.add(Portfolio(algorithm_name=paper, algorithm_id=algo.id, file_name=algo.file_name, algo_type=algo.algo_type, trading_type=algo.trading_type, execution_type="paper",
                         balance_usd=300.0, initial_balance=300.0, high_water_mark=300.0, description=algo.description, is_paused=0, is_deleted=0))
    db.commit()
    logger.info(f"portfolio {p.id} now runs 50 + 50 + legs; paper portfolio created")

def validate_algorithm_file(file_name: str):
    if not file_name.endswith(".py") or os.path.basename(file_name) != file_name or file_name in NON_STRATEGY_FILES:
        raise HTTPException(status_code=400, detail="Invalid algorithm file name")
    if not os.path.isfile(os.path.join(ALGORITHMS_DIR, file_name)):
        raise HTTPException(status_code=400, detail=f"File algorithms/{file_name} not found")
    try:
        module = importlib.import_module(f"algorithms.{file_name[:-3]}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Cannot import {file_name}: {e}")
    if not hasattr(module, "get_target_allocations") and getattr(module, "MODE", None) != "orders":
        raise HTTPException(status_code=400, detail=f"{file_name} has no get_target_allocations()")

def run_news_check():
    db = SessionLocal()
    try:
        news_status.get(db)
    except Exception as e:
        db.rollback()
        logger.warning(f"news check failed: {e}")
    finally:
        db.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    
    # Initialize DB schema
    migrate_db(database.engine)
    
    # Initialize the algorithm library (portfolios are created by the user from the UI)
    db = SessionLocal()
    try:
        seed_algorithm_library(db)
    except Exception as e:
        print(f"Error initializing algorithm library: {e}")
        db.rollback()
    try:
        setup_50_50(db)
        setup_legs(db)
    except Exception as e:
        print(f"Error setting up 50 + 50: {e}")
        db.rollback()
    finally:
        db.close()

    scheduler = BackgroundScheduler()
    # Dynamic schedulers based on algo_type
    scheduler.add_job(run_crypto_ticks, 'cron', hour='0,4,8,12,16,20', minute=0, second=20, timezone='UTC', misfire_grace_time=600)  # 20s after the 4h close so Binance has the bar
    scheduler.add_job(run_missed_round, 'date', run_date=datetime.now(timezone.utc) + CATCH_UP_AFTER, misfire_grace_time=600)
    scheduler.add_job(run_refused_round, 'interval', minutes=5, max_instances=1, coalesce=True)
    scheduler.add_job(run_order_guard, 'interval', seconds=20, max_instances=1, coalesce=True)
    scheduler.add_job(run_news_check, 'cron', minute=40, timezone='UTC', max_instances=1, coalesce=True)  # hourly history for the news status page, away from the 4h round
    # รันทุกวัน 18:30 New York (America/New_York จัดการ DST อัตโนมัติ)
    # - ฤดูร้อน (EDT, UTC-4): 18:30 EDT = 05:30 ไทย (ตลาดเปิดแล้ว 30 นาที)
    # - ฤดูหนาว (EST, UTC-5): 18:30 EST = 06:30 ไทย (ตลาดเปิดแล้ว 30 นาที)
    scheduler.add_job(run_forex_ticks, 'cron', hour=18, minute=30, timezone='America/New_York')
    
    # Forex Hourly: ทุก 1 ชม. (Trailing Stop + Emergency Exit)
    scheduler.add_job(run_forex_position_monitor, 'cron', minute=15, timezone='America/New_York')
    
    scheduler.start()
    print("Background scheduler started.")
    yield
    scheduler.shutdown()
    print("Background scheduler shutdown.")

app = FastAPI(title="Forward Testing Platform API", lifespan=lifespan)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    print(f"Global Error handling request {request.method} {request.url}")
    traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={"message": "Internal Server Error", "details": str(exc)},
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def trace_id_middleware(request: Request, call_next):
    trace_id = f"Req-{str(uuid.uuid4())[:6]}"
    set_trace_id(trace_id)
    response = await call_next(request)
    response.headers["X-Trace-ID"] = trace_id
    return response

app.include_router(auth_router)

# Dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ---------------- Algorithm library ----------------

@app.get("/algorithms", response_model=List[schemas.AlgorithmResponse])
def read_algorithms(db: Session = Depends(get_db)):
    algos = db.query(database.Algorithm).filter(database.Algorithm.is_deleted == 0).order_by(database.Algorithm.id).all()
    result = []
    for a in algos:
        item = schemas.AlgorithmResponse.model_validate(a)
        item.portfolio_count = sum(1 for p in a.portfolios if not p.is_deleted)
        result.append(item)
    return result

@app.get("/algorithms/files")
def list_algorithm_files(admin: str = Depends(get_current_admin)):
    """Strategy files in backend/algorithms that can be registered in the library."""
    files = sorted(f for f in os.listdir(ALGORITHMS_DIR) if f.endswith(".py") and f not in NON_STRATEGY_FILES)
    return {"files": files}

@app.post("/algorithms", response_model=schemas.AlgorithmResponse)
def create_algorithm(req: schemas.AlgorithmCreate, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    if db.query(database.Algorithm).filter(database.Algorithm.name == name, database.Algorithm.is_deleted == 0).first():
        raise HTTPException(status_code=400, detail="An algorithm with this name already exists")
    if req.algo_type not in ("crypto", "forex", "stock"):
        raise HTTPException(status_code=400, detail="algo_type must be crypto, forex or stock")
    if req.trading_type not in ("spot", "future"):
        raise HTTPException(status_code=400, detail="trading_type must be spot or future")
    validate_algorithm_file(req.file_name)
    algo = database.Algorithm(name=name, description=req.description, file_name=req.file_name,
                              algo_type=req.algo_type, trading_type=req.trading_type)
    db.add(algo)
    db.commit()
    db.refresh(algo)
    return algo

@app.delete("/algorithms/{algorithm_id}")
def delete_algorithm(algorithm_id: int, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    algo = db.query(database.Algorithm).filter(database.Algorithm.id == algorithm_id).first()
    if not algo:
        raise HTTPException(status_code=404, detail="Not found")
    if any(not p.is_deleted for p in algo.portfolios):
        raise HTTPException(status_code=400, detail="Delete the portfolios using this algorithm first")
    algo.is_deleted = 1
    db.commit()
    return {"status": "success"}

# ---------------- Portfolios ----------------

@app.get("/portfolios", response_model=List[schemas.PortfolioResponse])
def read_portfolios(db: Session = Depends(get_db)):
    P = database.Portfolio   # selectinload: 4 queries in total instead of 3 per portfolio (each one is a slow round trip to the DB)
    return db.query(P).options(selectinload(P.algorithm), selectinload(P.positions), selectinload(P.futures_positions)).filter(P.is_deleted == 0).all()

@app.post("/portfolios", response_model=schemas.PortfolioResponse)
def create_portfolio(req: schemas.PortfolioCreate, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    algo = db.query(database.Algorithm).filter(database.Algorithm.id == req.algorithm_id, database.Algorithm.is_deleted == 0).first()
    if not algo:
        raise HTTPException(status_code=404, detail="Algorithm not found")
    if req.execution_type not in ("paper", "real"):
        raise HTTPException(status_code=400, detail="execution_type must be paper or real")
    if req.execution_type == "real" and algo.algo_type not in ("crypto", "forex"):
        raise HTTPException(status_code=400, detail=f"Real trading is not supported for {algo.algo_type} algorithms")
    if req.initial_balance <= 0:
        raise HTTPException(status_code=400, detail="Initial balance must be greater than 0")

    name = (req.name or "").strip()
    if not name:
        count = db.query(database.Portfolio).filter(database.Portfolio.algorithm_id == algo.id).count()
        name = f"{algo.name} - {req.execution_type.upper()} #{count + 1}"

    port = database.Portfolio(
        algorithm_name=name,
        algorithm_id=algo.id,
        description=req.description or algo.description,
        file_name=algo.file_name,
        algo_type=algo.algo_type,
        trading_type=algo.trading_type,
        execution_type=req.execution_type,
        balance_usd=req.initial_balance,
        initial_balance=req.initial_balance,
        high_water_mark=req.initial_balance,
        is_paused=0,
    )
    db.add(port)
    db.commit()
    db.refresh(port)
    return port

@app.post("/portfolios/{portfolio_id}/toggle_pause")
def toggle_pause(portfolio_id: int, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    port = db.query(database.Portfolio).filter(database.Portfolio.id == portfolio_id).first()
    if not port:
        raise HTTPException(status_code=404, detail="Not found")
    port.is_paused = 0 if port.is_paused else 1
    db.commit()
    return {"status": "success", "is_paused": bool(port.is_paused)}

@app.post("/portfolios/{portfolio_id}/tick")
def tick_portfolio(portfolio_id: int, admin: str = Depends(get_current_admin)):
    engine.tick_engine(portfolio_id=portfolio_id)
    return {"status": "success", "message": f"Engine tick triggered for portfolio {portfolio_id}"}

@app.get("/portfolios/{portfolio_id}", response_model=schemas.PortfolioResponse)
def read_portfolio(portfolio_id: int, db: Session = Depends(get_db)):
    portfolio = db.query(database.Portfolio).filter(database.Portfolio.id == portfolio_id, database.Portfolio.is_deleted == 0).first()
    if not portfolio:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    return portfolio

@app.post("/portfolios/{portfolio_id}/toggle_hide")
def toggle_hide(portfolio_id: int, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    port = db.query(database.Portfolio).filter(database.Portfolio.id == portfolio_id).first()
    if not port:
        raise HTTPException(status_code=404, detail="Not found")
    port.is_hidden = 1 if not port.is_hidden else 0
    db.commit()
    return {"status": "success", "is_hidden": bool(port.is_hidden)}

@app.delete("/portfolios/{portfolio_id}")
def delete_portfolio(portfolio_id: int, db: Session = Depends(get_db), admin: str = Depends(get_current_admin)):
    port = db.query(database.Portfolio).filter(database.Portfolio.id == portfolio_id).first()
    if not port:
        raise HTTPException(status_code=404, detail="Not found")
    port.is_deleted = 1
    db.commit()
    return {"status": "success", "message": "Portfolio deleted"}

@app.get("/trades/{portfolio_id}", response_model=schemas.PaginatedTradeResponse)
def read_trades(portfolio_id: int, page: int = 1, limit: int = 10, search: str = None, db: Session = Depends(get_db)):
    offset = (page - 1) * limit
    query = db.query(database.Trade).filter(database.Trade.portfolio_id == portfolio_id)
    if search:
        query = query.filter(database.Trade.symbol.ilike(f"%{search}%"))
    
    total = query.count()
    trades = query.order_by(database.Trade.timestamp.desc()).offset(offset).limit(limit).all()
    total_pages = (total + limit - 1) // limit if limit > 0 else 1
    
    return {
        "data": trades,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages
    }

@app.get("/futures_trades/{portfolio_id}", response_model=schemas.PaginatedFuturesTradeResponse)
def read_futures_trades(portfolio_id: int, page: int = 1, limit: int = 10, search: str = None, db: Session = Depends(get_db)):
    offset = (page - 1) * limit
    query = db.query(database.FuturesTrade).filter(database.FuturesTrade.portfolio_id == portfolio_id)
    if search:
        query = query.filter(database.FuturesTrade.symbol.ilike(f"%{search}%"))
    
    total = query.count()
    trades = query.order_by(database.FuturesTrade.timestamp.desc()).offset(offset).limit(limit).all()
    total_pages = (total + limit - 1) // limit if limit > 0 else 1
    
    return {
        "data": trades,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages
    }


@app.post("/engine/tick")
def force_tick(admin: str = Depends(get_current_admin)):

    engine.tick_engine()
    return {"status": "success", "message": "Engine tick triggered"}

@app.get("/market/prices")
def get_prices(db: Session = Depends(get_db)):
    """data: ticker + held spot / forex symbols. futures: Binance mark prices of held crypto futures (never MT5, never spot).
    futures_age: seconds since Binance last answered (null = never). A held symbol missing from `futures` has no known price."""
    spot = {s for (s,) in db.query(database.Position.symbol).distinct()}
    held = db.query(database.FuturesPosition.symbol, Portfolio.algo_type).join(Portfolio, Portfolio.id == database.FuturesPosition.portfolio_id).distinct().all()
    forex = {s for s, t in held if t == 'forex'}
    crypto = {s for s, t in held if t != 'forex'}
    marks, age = market.mark_prices() if crypto else ({}, None)
    prices = data_fetcher.get_live_prices(limit=30, spot_symbols=sorted(spot), forex_symbols=sorted(forex))
    return {"status": "success", "data": prices, "futures": {s: marks[s] for s in crypto if s in marks},
            "futures_age": round(age) if age is not None else None, "futures_error": market.marks_error() if crypto else None}

ENGINE_MAX_GAP = timedelta(hours=4, minutes=40)   # a 4h round plus the time it needs

@app.head("/api/engine/health", include_in_schema=False)  # for UptimeRobot: /api/ping stays 200 even when the bot misses its rounds
@app.get("/api/engine/health")
def engine_health(db: Session = Depends(get_db)):
    """503 when an active crypto portfolio missed its 4h round or its last round failed."""
    now, problems = database.get_bkk_time().replace(tzinfo=None), []
    for p in db.query(Portfolio).filter(Portfolio.is_deleted == 0, Portfolio.is_paused == 0, Portfolio.algo_type == 'crypto').all():
        last = db.query(database.EngineLog).filter(database.EngineLog.portfolio_id == p.id).order_by(database.EngineLog.timestamp.desc()).first()
        since = last.timestamp if last else p.created_at
        if since and now - since.replace(tzinfo=None) > ENGINE_MAX_GAP:
            problems.append({"portfolio_id": p.id, "problem": "missed round", "last_round": str(since)})
        elif last and '"status": "error"' in (last.logs_json or ""):
            problems.append({"portfolio_id": p.id, "problem": "last round failed", "last_round": str(since)})
    return JSONResponse(status_code=503 if problems else 200, content={"status": "error" if problems else "ok", "problems": problems})

@app.get("/api/news/status")
def get_news_status(db: Session = Depends(get_db)):
    """Can this server read each listing-news source, and why did each recent listing lead to a trade or not (reused for 10 minutes)."""
    return news_status.get(db)

@app.post("/api/news/check")
def check_news_now(admin: str = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Read all sources again now (at most once a minute)."""
    return news_status.get(db, max_age=60)

@app.head("/api/ping", include_in_schema=False)  # UptimeRobot checks with HEAD
@app.get("/api/ping")
def ping():
    return {"status": "alive", "message": "Pong! Server is awake."}

@app.get("/api/mt5/health")
def mt5_health_check(admin: str = Depends(get_current_admin)):

    health = mt5_service.check_health()
    if health.get("status") == "error":
        print(f"Health Check Failed: {health.get('message')}")
        # Can also raise HTTPException, but returning JSON with error status is fine
        return JSONResponse(status_code=503, content=health)
    return health

@app.get("/engine_logs/{portfolio_id}", response_model=List[schemas.EngineLogResponse])
def get_engine_logs(portfolio_id: int, db: Session = Depends(get_db)):
    logs = db.query(database.EngineLog).filter(database.EngineLog.portfolio_id == portfolio_id).order_by(database.EngineLog.timestamp.desc()).limit(20).all()
    return logs

# Entry point for running the server
if __name__ == "__main__":

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
