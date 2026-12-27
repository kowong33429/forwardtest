"""
UI: click through the web app in Chromium and check what the user sees against the API.
Screenshots of failures land in <artifacts>/screenshots.
"""
import re
import uuid

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def _ignorable(msg):
    # dev-mode / favicon noise that is not an app bug
    return any(s in msg for s in ("favicon", "Download the React DevTools", "[HMR]", "[Fast Refresh]"))


@pytest.mark.smoke
def test_dashboard_loads_and_matches_api(page, cfg, api):
    page.goto(cfg.web_url + "/")
    expect(page.get_by_role("heading", name=re.compile("Quantitative Live Paper Trading"))).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("Force Engine Tick"))).to_be_visible()

    visible = [p for p in api.get("/portfolios").json() if not p["is_hidden"]]
    if visible:
        for p in visible[:5]:
            expect(page.get_by_role("heading", name=re.compile(re.escape(p["algorithm_name"])))).to_be_visible()
        expect(page.get_by_role("button", name=re.compile("View Full Trading History"))).to_have_count(len(visible))
    else:
        expect(page.get_by_text("No portfolios found.")).to_be_visible()

    errors = [e for e in page.console_errors if not _ignorable(e)]
    assert not errors, f"browser console errors: {errors}"


@pytest.mark.smoke
def test_ticker_shows_live_prices(page, cfg):
    page.goto(cfg.web_url + "/")
    page.wait_for_timeout(3000)
    warn = page.get_by_text("Cannot connect to Backend API")
    assert warn.count() == 0, "dashboard ticker says the backend is unreachable (check NEXT_PUBLIC_API_URL / CORS / Binance)"
    expect(page.locator(".ticker-item").first).to_contain_text("USDT")


@pytest.mark.smoke
def test_algorithms_page_requires_login(page, cfg):
    page.goto(cfg.web_url + "/algorithms")
    page.wait_for_url(re.compile(r"/login$"))
    expect(page.get_by_role("heading", name="Admin Login")).to_be_visible()


@pytest.mark.smoke
def test_login_wrong_password_shows_error(page, cfg):
    page.goto(cfg.web_url + "/login")
    page.get_by_placeholder("Password").fill("wrong-" + uuid.uuid4().hex[:6])
    page.get_by_role("button", name="Login").click()
    expect(page.get_by_text("Invalid password")).to_be_visible()
    assert page.evaluate("localStorage.getItem('admin_token')") is None


@pytest.mark.smoke
def test_login_logout(logged_in_page, cfg):
    page = logged_in_page
    assert page.evaluate("localStorage.getItem('admin_token')")
    page.get_by_role("button", name="Logout").click()
    expect(page.get_by_role("button", name="Logout")).to_have_count(0)
    assert page.evaluate("localStorage.getItem('admin_token')") is None


@pytest.mark.smoke
def test_algorithms_page_lists_library(logged_in_page, cfg, algorithms):
    page = logged_in_page
    page.get_by_role("button", name=re.compile("Algorithms & Portfolios")).click()
    page.wait_for_url(re.compile(r"/algorithms$"))
    expect(page.get_by_role("heading", name=re.compile("Start a New Portfolio"))).to_be_visible()
    for a in algorithms:
        expect(page.get_by_role("button", name=re.compile(re.escape(a["name"]) + r"\s*(crypto|forex|stock)"))).to_be_visible()


@pytest.mark.smoke
def test_add_algorithm_form_lists_files(logged_in_page, cfg):
    page = logged_in_page
    page.goto(cfg.web_url + "/algorithms")
    page.get_by_role("button", name=re.compile("Add algorithm to library")).click()
    select = page.locator("select").first
    expect(select.locator("option", has_text="v43.py")).to_have_count(1)
    expect(select.locator("option", has_text="data_fetcher.py")).to_have_count(0)
    page.get_by_role("button", name=re.compile("Cancel")).click()


@pytest.mark.writes
def test_create_paper_portfolio_flow(logged_in_page, cfg, api, auth, algorithms):
    """Select Paper + an algorithm, set money + name, Go -> row appears; pause, hide, delete via UI."""
    page = logged_in_page
    page.goto(cfg.web_url + "/algorithms")
    algo = next(a for a in algorithms if a["algo_type"] == "crypto")
    name = f"QA-AUTO-ui-{cfg.run_id}"

    page.get_by_role("button", name=re.compile("Paper \\(simulated\\)")).click()
    page.get_by_role("button", name=re.compile(re.escape(algo["name"]))).first.click()
    page.locator("input[type=number]").fill("777")
    page.get_by_placeholder(re.compile(re.escape(algo["name"]))).fill(name)
    expect(page.get_by_role("button", name=re.compile("start PAPER portfolio"))).to_be_enabled()
    page.get_by_role("button", name=re.compile("start PAPER portfolio")).click()

    row = page.locator("tr", has_text=name)
    expect(row).to_be_visible()
    expect(row).to_contain_text("PAPER")
    expect(row).to_contain_text(f"Algo: {algo['name']}")
    expect(row).to_contain_text("$777.00")

    port = next(p for p in api.get("/portfolios").json() if p["algorithm_name"] == name)
    try:
        assert port["algorithm_id"] == algo["id"] and port["initial_balance"] == 777
        assert port["execution_type"] == "paper"

        row.get_by_role("button", name=re.compile("Pause")).click()
        expect(row).to_contain_text("PAUSED")
        assert api.get(f"/portfolios/{port['id']}").json()["is_paused"] is True
        row.get_by_role("button", name=re.compile("Resume")).click()
        expect(row).not_to_contain_text("PAUSED")

        row.get_by_role("button", name="Hide").click()
        expect(row).to_contain_text("Hidden")
        page.goto(cfg.web_url + "/")
        expect(page.get_by_role("heading", name=re.compile(re.escape(name)))).to_have_count(0)
        page.goto(cfg.web_url + "/algorithms")
        row = page.locator("tr", has_text=name)
        row.get_by_role("button", name="Show").click()
        expect(row).to_contain_text("Visible")

        page.goto(cfg.web_url + "/")
        expect(page.get_by_role("heading", name=re.compile(re.escape(name)))).to_be_visible()

        page.goto(cfg.web_url + "/algorithms")
        page.once("dialog", lambda d: d.accept())
        page.locator("tr", has_text=name).get_by_role("button", name="Delete").click()
        expect(page.locator("tr", has_text=name)).to_have_count(0)
        assert api.get(f"/portfolios/{port['id']}").status_code == 404
    finally:
        api.delete(f"/portfolios/{port['id']}", headers=auth)


@pytest.mark.writes
def test_real_mode_warns_and_cancel_creates_nothing(logged_in_page, cfg, api):
    page = logged_in_page
    page.goto(cfg.web_url + "/algorithms")
    before = len(api.get("/portfolios").json())
    page.get_by_role("button", name=re.compile("Real \\(live orders\\)")).click()
    expect(page.get_by_text(re.compile("Real mode sends live orders"))).to_be_visible()
    messages = []

    def dismiss(d):
        messages.append(d.message)
        d.dismiss()

    page.once("dialog", dismiss)
    page.get_by_role("button", name=re.compile("start REAL portfolio")).click()
    page.wait_for_timeout(1000)
    assert messages and "REAL MONEY" in messages[0]
    assert len(api.get("/portfolios").json()) == before, "cancelling the REAL confirm still created a portfolio"


@pytest.mark.writes
def test_zero_balance_rejected_in_ui(logged_in_page, cfg, api):
    page = logged_in_page
    page.goto(cfg.web_url + "/algorithms")
    before = len(api.get("/portfolios").json())
    page.locator("input[type=number]").fill("0")
    msgs = []
    page.once("dialog", lambda d: (msgs.append(d.message), d.dismiss()))
    page.get_by_role("button", name=re.compile("start PAPER portfolio")).click()
    page.wait_for_timeout(800)
    assert msgs and "greater than 0" in msgs[0]
    assert len(api.get("/portfolios").json()) == before


@pytest.mark.smoke
def test_history_page(page, cfg, api):
    ports = [p for p in api.get("/portfolios").json() if not p["is_hidden"]]
    if not ports:
        pytest.skip("no visible portfolio")
    port = ports[0]
    page.goto(cfg.web_url + "/")
    page.get_by_role("button", name=re.compile("View Full Trading History")).first.click()
    page.wait_for_url(re.compile(r"/history/\d+$"))
    expect(page.get_by_placeholder("Search symbol or date...")).to_be_visible()
    expect(page.get_by_text(re.compile(re.escape(port["algorithm_name"])))).to_be_visible()
    errors = [e for e in page.console_errors if not _ignorable(e)]
    assert not errors, f"browser console errors on history page: {errors}"
