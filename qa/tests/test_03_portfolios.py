"""Create portfolio + select algorithm, pause/resume, hide/show, delete, validation."""
import pytest

PORTFOLIO_KEYS = {"id", "algorithm_name", "balance_usd", "initial_balance", "execution_type",
                  "algo_type", "trading_type", "is_paused", "is_hidden", "algorithm_id",
                  "algorithm", "positions", "futures_positions", "created_at"}


@pytest.mark.smoke
def test_portfolio_list_shape(api):
    r = api.get("/portfolios")
    assert r.status_code == 200
    for p in r.json():
        assert PORTFOLIO_KEYS <= p.keys(), f"portfolio {p.get('id')} missing {PORTFOLIO_KEYS - p.keys()}"
        assert p["is_deleted"] in (False, 0)
        assert p["execution_type"] in ("paper", "real")
        assert p["balance_usd"] is not None


@pytest.mark.smoke
def test_unknown_portfolio_404(api):
    assert api.get("/portfolios/99999999").status_code == 404


@pytest.mark.writes
def test_create_portfolio_for_every_algorithm(api, make_portfolio, algorithms):
    """Selecting each algorithm in the library yields a portfolio linked to it."""
    for algo in algorithms:
        port = make_portfolio(algo=algo, balance=2500)
        assert port["algorithm_id"] == algo["id"]
        assert port["algorithm"]["name"] == algo["name"]
        assert port["file_name"] == algo["file_name"]
        assert port["algo_type"] == algo["algo_type"]
        assert port["trading_type"] == algo["trading_type"]
        assert port["execution_type"] == "paper"
        assert port["balance_usd"] == port["initial_balance"] == 2500
        assert port["is_paused"] is False
        fetched = api.get(f"/portfolios/{port['id']}").json()
        assert fetched["id"] == port["id"]


@pytest.mark.writes
def test_default_name_generated(api, auth, algorithms):
    algo = algorithms[0]
    r = api.post("/portfolios", headers=auth, json={"algorithm_id": algo["id"], "initial_balance": 50})
    assert r.status_code == 200
    port = r.json()
    try:
        assert port["algorithm_name"].startswith(f"{algo['name']} - PAPER #")
        # count reflects existing portfolios on the algorithm
        algos = {a["id"]: a for a in api.get("/algorithms").json()}
        assert algos[algo["id"]]["portfolio_count"] >= 1
    finally:
        api.delete(f"/portfolios/{port['id']}", headers=auth)


@pytest.mark.writes
def test_pause_resume_hide_show(api, auth, make_portfolio):
    port = make_portfolio()
    pid = port["id"]
    r = api.post(f"/portfolios/{pid}/toggle_pause", headers=auth)
    assert r.json() == {"status": "success", "is_paused": True}
    assert api.get(f"/portfolios/{pid}").json()["is_paused"] is True
    r = api.post(f"/portfolios/{pid}/toggle_pause", headers=auth)
    assert r.json()["is_paused"] is False

    r = api.post(f"/portfolios/{pid}/toggle_hide", headers=auth)
    assert r.json()["is_hidden"] is True
    assert api.get(f"/portfolios/{pid}").json()["is_hidden"] is True
    r = api.post(f"/portfolios/{pid}/toggle_hide", headers=auth)
    assert r.json()["is_hidden"] is False


@pytest.mark.writes
def test_delete_portfolio(api, auth, algorithms):
    r = api.post("/portfolios", headers=auth, json={"algorithm_id": algorithms[0]["id"], "initial_balance": 10,
                                                    "name": "QA-AUTO-delete-me"})
    pid = r.json()["id"]
    assert api.delete(f"/portfolios/{pid}", headers=auth).status_code == 200
    assert api.get(f"/portfolios/{pid}").status_code == 404
    assert pid not in [p["id"] for p in api.get("/portfolios").json()]


@pytest.mark.writes
@pytest.mark.parametrize("body,status,fragment", [
    ({"algorithm_id": 99999999}, 404, "Algorithm not found"),
    ({"execution_type": "margin"}, 400, "execution_type"),
    ({"initial_balance": 0}, 400, "greater than 0"),
    ({"initial_balance": -5}, 400, "greater than 0"),
])
def test_create_portfolio_validation(api, auth, algorithms, body, status, fragment):
    payload = {"algorithm_id": algorithms[0]["id"], "initial_balance": 100, "name": "QA-AUTO-invalid", **body}
    r = api.post("/portfolios", headers=auth, json=payload)
    assert r.status_code == status, r.text
    assert fragment.lower() in r.text.lower()


@pytest.mark.writes
@pytest.mark.pre_only
def test_real_portfolio_allowed_for_forex_and_crypto_only(api, auth, cfg):
    """Real mode creation rules (pre-deploy only: never create REAL portfolios on production)."""
    r = api.post("/algorithms", headers=auth, json={"name": f"QA-AUTO-stock-{cfg.run_id}", "file_name": "v5_ver2.py",
                                                    "algo_type": "stock"})
    assert r.status_code == 200, r.text
    stock = r.json()
    r = api.post("/portfolios", headers=auth, json={"algorithm_id": stock["id"], "execution_type": "real",
                                                    "initial_balance": 100})
    assert r.status_code == 400 and "not supported" in r.text
    api.delete(f"/algorithms/{stock['id']}", headers=auth)
