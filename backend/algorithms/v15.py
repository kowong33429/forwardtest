"""V15 - listing-short system with BNB hedge and long overlay (research lab/STRATEGY.md). Full size, monthly sizing,
monthly brake 10%/15%, stops trading for the month and pauses at -30%. Logic lives in v15_core.py."""
from algorithms import v15_core

MODE = "orders"   # the engine calls run() instead of get_target_allocations()


def run(db, portfolio, log):
    return v15_core.run_portfolio(db, portfolio, v15_core.V15, log)
