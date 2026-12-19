"""
Shared pytest fixtures for the QA suites.

Configuration comes from environment variables (run_qa.py sets them for you):

  QA_MODE              pre | post
  QA_API_URL           backend base URL         (pre: started locally, post: deployed)
  QA_WEB_URL           frontend base URL
  QA_ADMIN_PASSWORD    admin password for /api/login
  QA_ALLOW_WRITES      1 = tests may create / pause / delete QA portfolios
  QA_MOCK_BRIDGE_URL   pre only: fake MT5 bridge started by run_qa.py
  QA_MOCK_BRIDGE_TOKEN pre only
  QA_MT5_BRIDGE_URL    post, optional: real VPS bridge for direct read-only checks
  QA_MT5_API_SECRET    post, optional
  QA_LIVE_ORDERS       post, human-confirmed only: open + close a real 0.01 lot
  QA_ARTIFACTS         folder for screenshots / reports
"""
import os
import sys
import uuid
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"


def _env(name, default=None):
    v = os.getenv(name)
    return v if v not in (None, "") else default


class Cfg:
    mode = _env("QA_MODE", "pre")
    api_url = _env("QA_API_URL", "http://127.0.0.1:8011").rstrip("/")
    web_url = _env("QA_WEB_URL", "http://127.0.0.1:3011").rstrip("/")
    admin_password = _env("QA_ADMIN_PASSWORD")
    allow_writes = _env("QA_ALLOW_WRITES", "0") == "1"
    mock_bridge_url = (_env("QA_MOCK_BRIDGE_URL") or "").rstrip("/")
    mock_bridge_token = _env("QA_MOCK_BRIDGE_TOKEN", "qa-bridge-token")
    mt5_bridge_url = (_env("QA_MT5_BRIDGE_URL") or "").rstrip("/")
    mt5_api_secret = _env("QA_MT5_API_SECRET")
    live_orders = _env("QA_LIVE_ORDERS", "0") == "1"
    artifacts = Path(_env("QA_ARTIFACTS", str(ROOT / "qa" / "reports" / "latest")))
    run_id = uuid.uuid4().hex[:6]


QA_PREFIX = "QA-AUTO"


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "pre_only" in item.keywords and Cfg.mode != "pre":
            item.add_marker(pytest.mark.skip(reason="pre-deploy only (needs local backend code / mock MT5 bridge)"))
        if "writes" in item.keywords and not Cfg.allow_writes:
            item.add_marker(pytest.mark.skip(reason="writes disabled (post-deploy is read-only unless --allow-writes)"))
        if "mt5_live" in item.keywords and Cfg.mode != "post":
            item.add_marker(pytest.mark.skip(reason="live MT5 checks run in post-deploy mode only"))
        if "live_orders" in item.keywords and not (Cfg.mode == "post" and Cfg.live_orders):
            item.add_marker(pytest.mark.skip(reason="live orders need --live-orders and a human confirmation"))


@pytest.fixture(scope="session")
def cfg():
    Cfg.artifacts.mkdir(parents=True, exist_ok=True)
    return Cfg


@pytest.fixture(scope="session")
def api(cfg):
    s = requests.Session()
    s.headers["User-Agent"] = "forwardtest-qa"

    class Api:
        url = cfg.api_url

        def get(self, path, **kw):
            kw.setdefault("timeout", 30)
            return s.get(cfg.api_url + path, **kw)

        def post(self, path, **kw):
            kw.setdefault("timeout", 60)
            return s.post(cfg.api_url + path, **kw)

        def delete(self, path, **kw):
            kw.setdefault("timeout", 30)
            return s.delete(cfg.api_url + path, **kw)

    return Api()


@pytest.fixture(scope="session")
def admin_token(cfg, api):
    if not cfg.admin_password:
        pytest.skip("QA_ADMIN_PASSWORD not set")
    r = api.post("/api/login", json={"password": cfg.admin_password})
    assert r.status_code == 200, f"admin login failed: {r.status_code} {r.text[:200]}"
    return r.json()["access_token"]


@pytest.fixture(scope="session")
def auth(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="session")
def algorithms(api):
    r = api.get("/algorithms")
    assert r.status_code == 200
    return r.json()


@pytest.fixture
def make_portfolio(api, auth, algorithms):
    """Create QA paper portfolios; every one is deleted again at teardown."""
    created = []

    def _make(algo=None, name=None, execution_type="paper", balance=1234.5):
        algo = algo or next(a for a in algorithms if a["algo_type"] == "crypto")
        name = name or f"{QA_PREFIX}-{Cfg.run_id}-{uuid.uuid4().hex[:4]}"
        r = api.post("/portfolios", headers=auth, json={
            "name": name, "algorithm_id": algo["id"],
            "execution_type": execution_type, "initial_balance": balance})
        assert r.status_code == 200, r.text
        port = r.json()
        created.append(port["id"])
        return port

    yield _make
    for pid in created:
        api.delete(f"/portfolios/{pid}", headers=auth)


@pytest.fixture(scope="session")
def mock_bridge(cfg):
    if not cfg.mock_bridge_url:
        pytest.skip("mock MT5 bridge not running")
    h = {"Authorization": f"Bearer {cfg.mock_bridge_token}"}

    class Bridge:
        url = cfg.mock_bridge_url
        headers = h

        def reset(self, **config):
            requests.post(f"{self.url}/_qa/reset", headers=h, timeout=5).raise_for_status()
            if config:
                requests.post(f"{self.url}/_qa/config", headers=h, json=config, timeout=5).raise_for_status()

        def state(self):
            return requests.get(f"{self.url}/_qa/state", headers=h, timeout=5).json()

    return Bridge()


@pytest.fixture(scope="session")
def backend_modules(cfg):
    """Import backend code in-process (pre-deploy only). run_qa.py points DATABASE_URL at a
    throw-away SQLite file and MT5_BRIDGE_URL at the mock bridge before pytest starts."""
    if cfg.mode != "pre":
        pytest.skip("in-process backend tests run pre-deploy only")
    db_url = os.getenv("DATABASE_URL", "")
    assert db_url.startswith("sqlite") and "qa" in db_url.lower(), \
        f"Refusing to import backend against a non-QA database: {db_url!r}"
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    import database, engine, main  # noqa: E401
    from services import mt5_service
    database.Base.metadata.create_all(bind=database.engine)
    main.migrate_db(database.engine)
    db = database.SessionLocal()
    try:
        main.seed_algorithm_library(db)
    finally:
        db.close()
    return {"database": database, "engine": engine, "main": main, "mt5_service": mt5_service}


# ---------------- Playwright (UI) ----------------

@pytest.fixture(scope="session")
def browser(cfg):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("playwright not installed (pip install -r qa/requirements.txt)")
    with sync_playwright() as p:
        b = p.chromium.launch(headless=_env("QA_HEADED", "0") != "1")
        yield b
        b.close()


@pytest.fixture
def page(browser, cfg, request):
    ctx = browser.new_context(viewport={"width": 1400, "height": 1000})
    pg = ctx.new_page()
    pg.set_default_timeout(20000)
    console_errors = []
    pg.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    pg.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
    pg.console_errors = console_errors
    yield pg
    rep = getattr(request.node, "rep_call", None)
    if rep is not None and rep.failed:
        shot = cfg.artifacts / "screenshots" / f"{request.node.name}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        try:
            pg.screenshot(path=str(shot), full_page=True)
        except Exception:
            pass
    ctx.close()


@pytest.fixture
def logged_in_page(page, cfg):
    if not cfg.admin_password:
        pytest.skip("QA_ADMIN_PASSWORD not set")
    page.goto(f"{cfg.web_url}/login")
    page.get_by_placeholder("Password").fill(cfg.admin_password)
    page.get_by_role("button", name="Login").click()
    page.wait_for_url(f"{cfg.web_url}/")
    page.get_by_role("button", name="Logout").wait_for()
    return page


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
