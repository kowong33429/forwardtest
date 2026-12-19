"""Algorithm library: seeded algorithms, file listing, register validation."""
import pytest

EXPECTED_SEEDED = {
    "V4.0 Aggressive": ("v4.py", "crypto", "spot"),
    "V5.0 Low-Cap Sniper": ("v5.py", "crypto", "spot"),
    "V5.1 God Mode": ("v5_1.py", "crypto", "spot"),
    "V9 Kinetic God": ("algo_v9_kinetic_god.py", "crypto", "spot"),
    "V15 Listing Short": ("v15.py", "crypto", "future"),
    "SMALL V10": ("small_v10.py", "crypto", "future"),
    "V43 Whipsaw Killer": ("v43.py", "forex", "future"),
}


@pytest.mark.smoke
def test_algorithm_list_shape(algorithms):
    assert algorithms, "algorithm library is empty"
    for a in algorithms:
        assert {"id", "name", "file_name", "algo_type", "trading_type", "portfolio_count"} <= a.keys()
        assert a["algo_type"] in ("crypto", "forex", "stock")
        assert a["trading_type"] in ("spot", "future")
        assert a["portfolio_count"] >= 0


@pytest.mark.smoke
def test_builtin_algorithms_seeded(algorithms):
    by_name = {a["name"]: a for a in algorithms}
    missing = [n for n in EXPECTED_SEEDED if n not in by_name]
    assert not missing, f"built-in algorithms missing: {missing}"
    for name, (file_name, algo_type, trading_type) in EXPECTED_SEEDED.items():
        a = by_name[name]
        assert (a["file_name"], a["algo_type"], a["trading_type"]) == (file_name, algo_type, trading_type), name


@pytest.mark.smoke
def test_algorithm_files_listed(api, auth, algorithms):
    r = api.get("/algorithms/files", headers=auth)
    assert r.status_code == 200
    files = r.json()["files"]
    for f in ("backtester.py", "data_fetcher.py", "__init__.py", "v15_core.py"):
        assert f not in files, f"helper module {f} must not be offered as a strategy"
    for a in algorithms:
        assert a["file_name"] in files, f"library entry {a['name']} points at missing file {a['file_name']}"


@pytest.mark.writes
@pytest.mark.parametrize("payload,fragment", [
    ({"name": "", "file_name": "v4.py"}, "Name is required"),
    ({"name": "QA bad type", "file_name": "v4.py", "algo_type": "bonds"}, "algo_type"),
    ({"name": "QA bad trading", "file_name": "v4.py", "trading_type": "options"}, "trading_type"),
    ({"name": "QA traversal", "file_name": "../main.py"}, "Invalid algorithm file name"),
    ({"name": "QA helper", "file_name": "data_fetcher.py"}, "Invalid algorithm file name"),
    ({"name": "QA missing", "file_name": "does_not_exist_qa.py"}, "not found"),
])
def test_register_algorithm_rejects_bad_input(api, auth, payload, fragment):
    r = api.post("/algorithms", headers=auth, json=payload)
    assert r.status_code == 400, r.text
    assert fragment.lower() in r.text.lower()


@pytest.mark.writes
def test_register_duplicate_name_rejected(api, auth, algorithms):
    r = api.post("/algorithms", headers=auth, json={"name": algorithms[0]["name"], "file_name": algorithms[0]["file_name"]})
    assert r.status_code == 400
    assert "already exists" in r.text


@pytest.mark.writes
@pytest.mark.pre_only
def test_register_and_delete_algorithm(api, auth, cfg):
    name = f"QA-AUTO-algo-{cfg.run_id}"
    r = api.post("/algorithms", headers=auth, json={"name": name, "file_name": "v4_ver2.py", "description": "qa"})
    assert r.status_code == 200, r.text
    algo = r.json()
    assert algo["name"] == name and algo["portfolio_count"] == 0
    assert any(a["id"] == algo["id"] for a in api.get("/algorithms").json())

    # cannot delete while a portfolio uses it
    p = api.post("/portfolios", headers=auth, json={"algorithm_id": algo["id"], "initial_balance": 100})
    assert p.status_code == 200
    r = api.delete(f"/algorithms/{algo['id']}", headers=auth)
    assert r.status_code == 400 and "portfolios" in r.text
    api.delete(f"/portfolios/{p.json()['id']}", headers=auth)

    r = api.delete(f"/algorithms/{algo['id']}", headers=auth)
    assert r.status_code == 200
    assert not any(a["id"] == algo["id"] for a in api.get("/algorithms").json())
