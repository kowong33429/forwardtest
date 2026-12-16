"""One-time setup: create the three v15-family portfolios (skips any that already exist by name).

    cd backend && python create_v15_portfolios.py

Run it after the backend has started once with this code (that run adds the new columns and registers the
"V15 Listing Short" and "SMALL V10" algorithms). The real-money portfolio is created PAUSED: add BINANCE_API_KEY /
BINANCE_API_SECRET (futures trading enabled, no withdrawals) to backend/.env, put $300 in the USDT-M futures wallet, then
press Resume on the Algorithms page."""
from database import SessionLocal, Portfolio, Algorithm

PORTS = [
    ("V15 Listing Short - PAPER $10k", "V15 Listing Short", "paper", 10000.0, 0),
    ("SMALL V10 - PAPER $300", "SMALL V10", "paper", 300.0, 0),
    ("SMALL V10 - REAL $300", "SMALL V10", "real", 300.0, 1),
]

def futures_wallet():
    """USDT-M futures wallet balance, or None if the keys are missing / Binance cannot be reached."""
    try:
        from trading import binance_futures as bf
        return float(bf.account()["totalWalletBalance"]) if bf.configured() else None
    except Exception as e:
        print(f"could not read the Binance futures wallet: {e}")
        return None


db = SessionLocal()
for name, algo_name, mode, bal, paused in PORTS:
    if mode == "real":
        w = futures_wallet()
        if w:
            print(f"real portfolio starts from the Binance futures wallet: ${w:,.2f}")
            bal = w
    algo = db.query(Algorithm).filter(Algorithm.name == algo_name, Algorithm.is_deleted == 0).first()
    if algo is None:
        raise SystemExit(f"Algorithm '{algo_name}' is not in the library yet: start the backend once with the new code first.")
    if db.query(Portfolio).filter(Portfolio.algorithm_name == name, Portfolio.is_deleted == 0).first():
        print(f"exists: {name}")
        continue
    db.add(Portfolio(algorithm_name=name, algorithm_id=algo.id, file_name=algo.file_name, algo_type=algo.algo_type,
                     trading_type=algo.trading_type, execution_type=mode, balance_usd=bal, initial_balance=bal,
                     high_water_mark=bal, description=algo.description, is_paused=paused, is_deleted=0))
    db.commit()
    print(f"created: {name}{' (paused until you add Binance keys and press Resume)' if paused else ''}")
