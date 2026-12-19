"""Key/value state for algorithms, stored in the algo_state table (survives restarts and redeploys)."""
import json
from database import AlgoState


def get(db, key, portfolio_id=None, default=None):
    q = db.query(AlgoState).filter(AlgoState.key == key)
    q = q.filter(AlgoState.portfolio_id.is_(None)) if portfolio_id is None else q.filter(AlgoState.portfolio_id == portfolio_id)
    row = q.first()
    return json.loads(row.value_json) if row else default


def put(db, key, value, portfolio_id=None, commit=True):
    """commit=False: the caller commits, so the state changes together with its other rows or not at all."""
    q = db.query(AlgoState).filter(AlgoState.key == key)
    q = q.filter(AlgoState.portfolio_id.is_(None)) if portfolio_id is None else q.filter(AlgoState.portfolio_id == portfolio_id)
    row = q.first()
    if row is None:
        row = AlgoState(key=key, portfolio_id=portfolio_id)
        db.add(row)
    row.value_json = json.dumps(value, default=str)
    if commit:
        db.commit()
    else:
        db.flush()
