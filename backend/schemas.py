from pydantic import BaseModel
from datetime import datetime
from typing import List, Optional

class TradeBase(BaseModel):
    symbol: str
    action: str
    amount: float
    price: float
    profit_pct: Optional[float] = None
    reason: Optional[str] = None

class TradeResponse(TradeBase):
    id: int
    portfolio_id: int
    timestamp: Optional[datetime] = None
    
    class Config:
        from_attributes = True

class FuturesTradeBase(BaseModel):
    symbol: str
    direction: str
    action: str
    amount: float
    price: float
    profit_pct: Optional[float] = None
    profit_usd: Optional[float] = None
    reason: Optional[str] = None
    ticket_id: Optional[str] = None
    commission: Optional[float] = None
    net_profit_usd: Optional[float] = None

class FuturesTradeResponse(FuturesTradeBase):
    id: int
    portfolio_id: int
    timestamp: Optional[datetime] = None
    
    class Config:
        from_attributes = True

class PositionResponse(BaseModel):
    id: int
    symbol: str
    amount: float
    avg_entry_price: float
    
    class Config:
        from_attributes = True

class FuturesPositionResponse(BaseModel):
    id: int
    symbol: str
    direction: str
    amount: float
    avg_entry_price: float
    sl: Optional[float] = None
    tp: Optional[float] = None
    leverage: Optional[float] = 1.0
    ticket_id: Optional[str] = None
    # orders-mode lots (V15 family)
    lot_kind: Optional[str] = None
    book: Optional[int] = None
    entry_time: Optional[datetime] = None
    
    class Config:
        from_attributes = True

class AlgorithmBase(BaseModel):
    name: str
    description: Optional[str] = None
    file_name: str
    algo_type: Optional[str] = "crypto"
    trading_type: Optional[str] = "spot"

class AlgorithmCreate(AlgorithmBase):
    pass

class AlgorithmResponse(AlgorithmBase):
    id: int
    created_at: Optional[datetime] = None
    portfolio_count: int = 0

    class Config:
        from_attributes = True

class AlgorithmBrief(BaseModel):
    id: int
    name: str
    file_name: Optional[str] = None
    algo_type: Optional[str] = None
    trading_type: Optional[str] = None

    class Config:
        from_attributes = True

class PortfolioCreate(BaseModel):
    name: Optional[str] = None
    algorithm_id: int
    execution_type: str = "paper"  # "paper" or "real"
    initial_balance: float = 10000.0
    description: Optional[str] = None

class PortfolioBase(BaseModel):
    algorithm_name: str
    description: Optional[str] = None
    balance_usd: float
    initial_balance: float = 10000.0
    is_hidden: Optional[bool] = False
    is_deleted: Optional[bool] = False
    file_name: Optional[str] = None
    trading_type: Optional[str] = "spot"
    algo_type: Optional[str] = "crypto"
    execution_type: Optional[str] = "paper"
    algorithm_id: Optional[int] = None
    is_paused: Optional[bool] = False

class PortfolioResponse(PortfolioBase):
    id: int
    algorithm: Optional[AlgorithmBrief] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    positions: List[PositionResponse] = []
    futures_positions: List[FuturesPositionResponse] = []
    
    class Config:
        from_attributes = True

class EngineLogResponse(BaseModel):
    id: int
    portfolio_id: int
    timestamp: datetime
    logs_json: str
    
    class Config:
        from_attributes = True

class PaginatedTradeResponse(BaseModel):
    data: List[TradeResponse]
    total: int
    page: int
    limit: int
    total_pages: int

class PaginatedFuturesTradeResponse(BaseModel):
    data: List[FuturesTradeResponse]
    total: int
    page: int
    limit: int
    total_pages: int
