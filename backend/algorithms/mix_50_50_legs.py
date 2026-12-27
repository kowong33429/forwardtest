"""50 + 50 + legs - SMALL V10 and N2 at half size each, plus two long / short legs with a coin stop, all on ONE wallet (research lab/MIXES.md, e538).
V10 and N2 are exactly the 50 + 50 strategy (mix_50_50.py). The legs (legs_core.py) add up to 1 x the wallet in positions."""
from algorithms import v15_core

MODE = "orders"


def run(db, portfolio, log):
    return v15_core.run_portfolio(db, portfolio, v15_core.MIX_LEGS, log)
