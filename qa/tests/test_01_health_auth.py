"""Backend is up, docs are served, login and route protection work."""
import pytest

pytestmark = pytest.mark.smoke

PROTECTED = [
    ("GET", "/algorithms/files"),
    ("POST", "/algorithms"),
    ("DELETE", "/algorithms/999999"),
    ("POST", "/portfolios"),
    ("POST", "/portfolios/999999/toggle_pause"),
    ("POST", "/portfolios/999999/toggle_hide"),
    ("POST", "/portfolios/999999/tick"),
    ("DELETE", "/portfolios/999999"),
    ("POST", "/engine/tick"),
    ("GET", "/api/mt5/health"),
]


def test_ping(api):
    r = api.get("/api/ping")
    assert r.status_code == 200
    assert r.json()["status"] == "alive"
    assert r.headers.get("X-Trace-ID", "").startswith("Req-"), "trace-id middleware missing"


def test_openapi_lists_core_routes(api):
    r = api.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for p in ["/api/login", "/algorithms", "/portfolios", "/portfolios/{portfolio_id}",
              "/trades/{portfolio_id}", "/futures_trades/{portfolio_id}",
              "/engine_logs/{portfolio_id}", "/market/prices", "/api/mt5/health"]:
        assert p in paths, f"route {p} missing from deployed API"


def test_cors_allows_frontend(api, cfg):
    r = api.get("/api/ping", headers={"Origin": cfg.web_url})
    assert r.headers.get("access-control-allow-origin") in ("*", cfg.web_url)


def test_login_wrong_password_rejected(api):
    r = api.post("/api/login", json={"password": "definitely-wrong-qa-password"})
    assert r.status_code == 401


def test_login_ok_returns_bearer_token(admin_token):
    assert admin_token.count(".") == 2  # JWT


@pytest.mark.parametrize("method,path", PROTECTED)
def test_admin_routes_require_token(api, method, path):
    fn = {"GET": api.get, "POST": api.post, "DELETE": api.delete}[method]
    r = fn(path)
    assert r.status_code in (401, 403), f"{method} {path} is not protected ({r.status_code})"
    r = fn(path, headers={"Authorization": "Bearer not-a-real-token"})
    assert r.status_code == 401, f"{method} {path} accepted a forged token ({r.status_code})"
