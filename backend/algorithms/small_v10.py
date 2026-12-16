"""SMALL V10 - v15 at 2x for small accounts ($300 start, research lab/SMALL.md): confident signals up to x4, max 3x
per book, weekly sizing, brake 35%/50%, no kill switch, liquidity cap, scales down above $20k / $100k. Logic in v15_core.py."""
from algorithms import v15_core

MODE = "orders"


def run(db, portfolio, log):
    return v15_core.run_portfolio(db, portfolio, v15_core.SMALL_V10, log)
