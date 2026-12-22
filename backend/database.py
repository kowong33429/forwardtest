import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime, ForeignKey
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from datetime import datetime, timezone, timedelta

def get_bkk_time():
    return datetime.now(timezone(timedelta(hours=7))).replace(tzinfo=None)

load_dotenv()

try:
    import numpy as np
    import psycopg2
    from psycopg2.extensions import register_adapter, adapt
    
    register_adapter(np.float64, lambda x: adapt(float(x)))
    register_adapter(np.float32, lambda x: adapt(float(x)))
    register_adapter(np.int64, lambda x: adapt(int(x)))
    register_adapter(np.int32, lambda x: adapt(int(x)))
    register_adapter(np.bool_, lambda x: adapt(bool(x)))
except ImportError:
    pass
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./forwardtest.db")

if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    # A connection that died silently must raise an error within about a minute, not hang the 4h tick forever.
    # pre_ping replaces dead pooled connections before use; keepalives / tcp_user_timeout end a wait on a dead one.
    engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=300, connect_args={
        "connect_timeout": 15, "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
        "tcp_user_timeout": 60000})
    
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class Algorithm(Base):
    """Algorithm library entry: one strategy file that many portfolios can run."""
    __tablename__ = "algorithms"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)
    description = Column(String, nullable=True)
    file_name = Column(String)
    algo_type = Column(String, default="crypto")  # "crypto", "stock", "forex"
    trading_type = Column(String, default="spot")  # "spot" or "future"
    is_deleted = Column(Integer, default=0)
    created_at = Column(DateTime, default=get_bkk_time)

    portfolios = relationship("Portfolio", back_populates="algorithm")

class Portfolio(Base):
    __tablename__ = "portfolios"
    id = Column(Integer, primary_key=True, index=True)
    # Display name of the portfolio (kept as "algorithm_name" for backward compatibility).
    algorithm_name = Column(String, index=True)
    algorithm_id = Column(Integer, ForeignKey("algorithms.id"), nullable=True)
    is_paused = Column(Integer, default=0)
    description = Column(String, nullable=True) 
    balance_usd = Column(Float, default=10000.0)
    initial_balance = Column(Float, default=10000.0)
    high_water_mark = Column(Float, nullable=True)
    is_hidden = Column(Integer, default=0) 
    is_deleted = Column(Integer, default=0)
    file_name = Column(String, nullable=True) 
    trading_type = Column(String, default="spot") # "spot" or "future"
    algo_type = Column(String, default="crypto") # "crypto", "stock", "forex"
    execution_type = Column(String, default="paper") # "paper" or "real"
    created_at = Column(DateTime, default=get_bkk_time)
    updated_at = Column(DateTime, default=get_bkk_time, onupdate=get_bkk_time)
    
    algorithm = relationship("Algorithm", back_populates="portfolios")
    trades = relationship("Trade", back_populates="portfolio")
    positions = relationship("Position", back_populates="portfolio")
    futures_positions = relationship("FuturesPosition", back_populates="portfolio")
    futures_trades = relationship("FuturesTrade", back_populates="portfolio")

class Position(Base):
    __tablename__ = "positions"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"))
    symbol = Column(String, index=True)
    amount = Column(Float, default=0.0)
    avg_entry_price = Column(Float, default=0.0)
    
    portfolio = relationship("Portfolio", back_populates="positions")

class Trade(Base):
    __tablename__ = "trades"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"))
    symbol = Column(String, index=True)
    action = Column(String) 
    amount = Column(Float)
    price = Column(Float)
    timestamp = Column(DateTime, default=get_bkk_time)
    profit_pct = Column(Float, nullable=True) 
    reason = Column(String, nullable=True) 
    
    portfolio = relationship("Portfolio", back_populates="trades")

class FuturesPosition(Base):
    __tablename__ = "futures_positions"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"))
    symbol = Column(String, index=True)
    direction = Column(String) # LONG or SHORT
    amount = Column(Float, default=0.0)
    avg_entry_price = Column(Float, default=0.0)
    asset_class = Column(String, nullable=True) # crypto, forex, metal
    margin_type = Column(String, default="cross")
    liquidation_price = Column(Float, nullable=True)
    margin_used = Column(Float, default=0.0)
    accumulated_swap_or_funding = Column(Float, default=0.0)
    sl = Column(Float, nullable=True)
    tp = Column(Float, nullable=True)
    leverage = Column(Float, default=1.0)
    ticket_id = Column(String, nullable=True) # Exness MT5 ticket ID
    raw_risk_pct = Column(Float, nullable=True)
    entry_atr = Column(Float, nullable=True)
    # Lot tracking for "orders" mode algorithms (v15 family): several independent lots per symbol.
    lot_kind = Column(String, nullable=True)   # listing / news / reshort / overlay / hedge
    book = Column(Integer, nullable=True)       # 1..3 for listing-short books, 0 for overlay / hedge
    entry_time = Column(DateTime, nullable=True)
    meta_json = Column(String, nullable=True)   # per-lot exit state (best price, bars held, exchange order ids, ...)
    
    portfolio = relationship("Portfolio", back_populates="futures_positions")

class FuturesTrade(Base):
    __tablename__ = "futures_trades"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"))
    symbol = Column(String, index=True)
    direction = Column(String) # LONG or SHORT
    action = Column(String) # OPEN or CLOSE
    amount = Column(Float)
    price = Column(Float)
    timestamp = Column(DateTime, default=get_bkk_time)
    profit_pct = Column(Float, nullable=True) 
    profit_usd = Column(Float, nullable=True)
    asset_class = Column(String, nullable=True)
    margin_type = Column(String, nullable=True)
    commission = Column(Float, default=0.0)
    swap_or_funding = Column(Float, default=0.0)
    net_profit_usd = Column(Float, nullable=True)
    reason = Column(String, nullable=True) 
    ticket_id = Column(String, nullable=True)
    
    portfolio = relationship("Portfolio", back_populates="futures_trades")

class EngineLog(Base):
    __tablename__ = "engine_logs"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"))
    timestamp = Column(DateTime, default=get_bkk_time)
    logs_json = Column(String) 

class AlgoState(Base):
    """Small key/value store for algorithms (period capital, already-seen listing news, exchange setup, ...).
    portfolio_id NULL = shared by all portfolios."""
    __tablename__ = "algo_state"
    id = Column(Integer, primary_key=True, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"), nullable=True, index=True)
    key = Column(String, index=True)
    value_json = Column(String)
    updated_at = Column(DateTime, default=get_bkk_time, onupdate=get_bkk_time)

Base.metadata.create_all(bind=engine)
