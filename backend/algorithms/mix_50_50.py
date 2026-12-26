"""50 + 50 - SMALL V10 and N2 (short after listing news of 7 exchanges), each at half size on ONE wallet (research lab/MIXES.md, e508-e511).
Both size from half of the total equity every Monday; profit, loss and margin are shared. Logic in v15_core.py (V10) and n2_core.py (N2)."""
from algorithms import v15_core

MODE = "orders"


def run(db, portfolio, log):
    return v15_core.run_portfolio(db, portfolio, v15_core.MIX_50_50, log)
