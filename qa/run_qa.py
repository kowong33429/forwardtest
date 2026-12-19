"""
QA runner: one command per stage.

  1. BEFORE deploy (local, isolated):
       .venv\\Scripts\\python qa\\run_qa.py pre
     - compiles all backend code, builds the frontend (next build)
     - starts a fake MT5 bridge, the backend on a throw-away SQLite DB and the built frontend
     - runs ALL suites: API, MT5 open/close/balance via fake bridge, engine order flow, UI clicks
     - never touches your real DB, MT5 account or Binance keys

  2. AFTER deploy (against the deployed URLs):
       $env:QA_ADMIN_PASSWORD="..."; .venv\\Scripts\\python qa\\run_qa.py post --api https://api.example.com --web https://app.example.com
     - read-only smoke: API, auth, library, history, prices, UI pages, deployed backend -> VPS MT5 health/balance
     - --allow-writes   also create / pause / hide / delete a QA paper portfolio (via API and UI)
     - --live-orders    open + close a REAL 0.01 lot on MT5 (asks you to type a confirmation)
     - set QA_MT5_BRIDGE_URL + QA_MT5_API_SECRET to also check the VPS bridge directly

Results: qa/reports/<timestamp>-<stage>/report.md (+ junit.xml, server logs, failure screenshots).
Exit code 0 = all required checks passed.
"""
import argparse
import datetime as dt
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
QA = ROOT / "qa"
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
PY = sys.executable
IS_WIN = os.name == "nt"


def log(msg):
    print(f"[qa] {msg}", flush=True)


def port_free(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def wait_http(url, timeout, headers=None, name=""):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            r = requests.get(url, timeout=5, headers=headers or {})
            if r.status_code < 500:
                return
            last = r.status_code
        except Exception as e:
            last = e
        time.sleep(1)
    raise RuntimeError(f"{name or url} did not come up in {timeout}s (last: {last})")


class Procs:
    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.items = []

    def start(self, name, cmd, cwd, env):
        logf = open(self.out_dir / f"{name}.log", "w", encoding="utf-8", errors="replace")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=logf, stderr=subprocess.STDOUT,
                             creationflags=flags, shell=False)
        self.items.append((name, p, logf))
        log(f"started {name} (pid {p.pid}) -> {name}.log")
        return p

    def stop_all(self):
        for name, p, logf in reversed(self.items):
            if p.poll() is None:
                if IS_WIN:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                else:
                    p.terminate()
                try:
                    p.wait(10)
                except Exception:
                    pass
            logf.close()
            log(f"stopped {name}")


def run_step(name, cmd, cwd, env, out_dir, timeout=900):
    log(f"step: {name}")
    with open(out_dir / f"{name}.log", "w", encoding="utf-8", errors="replace") as f:
        r = subprocess.run(cmd, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT, timeout=timeout,
                           shell=IS_WIN and cmd[0] in ("npm", "npx"))
    if r.returncode != 0:
        tail = (out_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace")[-3000:]
        raise RuntimeError(f"{name} failed (exit {r.returncode}). Last output:\n{tail}")


def write_report(out_dir, stage, junit, extra_lines, started):
    lines = [f"# QA report: {stage}-deploy", "",
             f"- Run: {started:%Y-%m-%d %H:%M:%S} (took {(dt.datetime.now() - started).seconds}s)",
             f"- Folder: `{out_dir}`", *extra_lines, ""]
    rows, counts = [], {"passed": 0, "failed": 0, "error": 0, "skipped": 0, "xfail": 0}
    if junit.exists():
        for tc in ET.parse(junit).getroot().iter("testcase"):
            name = f"{tc.get('classname', '').split('.')[-1]}::{tc.get('name')}"
            status, detail = "passed", ""
            for child in tc:
                tag = child.tag
                msg = (child.get("message") or "").replace("\n", " ").replace("|", "/")[:220]
                if tag == "failure":
                    status, detail = "failed", msg
                elif tag == "error":
                    status, detail = "error", msg
                elif tag == "skipped":
                    if child.get("type") == "pytest.xfail" or "xfail" in (child.get("message") or "").lower():
                        status, detail = "xfail", msg
                    else:
                        status, detail = "skipped", msg
            counts[status] += 1
            rows.append((status, name, detail))
    verdict = "PASS" if junit.exists() and counts["failed"] == 0 and counts["error"] == 0 else "FAIL"
    lines += [f"## Verdict: **{verdict}**", "",
              "| passed | failed | error | skipped | known bugs (xfail) |", "|---|---|---|---|---|",
              f"| {counts['passed']} | {counts['failed']} | {counts['error']} | {counts['skipped']} | {counts['xfail']} |", ""]
    icon = {"passed": "PASS", "failed": "**FAIL**", "error": "**ERROR**", "skipped": "skip", "xfail": "known-bug"}
    order = {"failed": 0, "error": 0, "xfail": 1, "passed": 2, "skipped": 3}
    lines += ["## Checks", "", "| result | check | detail |", "|---|---|---|"]
    for status, name, detail in sorted(rows, key=lambda r: (order[r[0]], r[1])):
        lines.append(f"| {icon[status]} | `{name}` | {detail} |")
    shots = list((out_dir / "screenshots").glob("*.png")) if (out_dir / "screenshots").exists() else []
    if shots:
        lines += ["", "## Failure screenshots", *[f"- `{s}`" for s in shots]]
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    latest = QA / "reports" / "latest"
    if latest.exists():
        shutil.rmtree(latest, ignore_errors=True)
    shutil.copytree(out_dir, latest, dirs_exist_ok=True)
    log(f"report: {out_dir / 'report.md'}  -> {verdict}")
    return verdict


def pytest_cmd(out_dir, extra):
    return [PY, "-m", "pytest", "-c", str(QA / "pytest.ini"), "--rootdir", str(QA),
            "-p", "no:cacheprovider", f"--junitxml={out_dir / 'junit.xml'}", *extra]


# --------------------------------------------------------------------------- pre

def stage_pre(args, out_dir, started):
    api_port, web_port, bridge_port = args.api_port, args.web_port, args.bridge_port
    for p in (api_port, web_port, bridge_port):
        if not port_free(p):
            raise SystemExit(f"port {p} is busy; stop what is using it or pass --api-port/--web-port/--bridge-port")

    password = "qa-" + secrets.token_hex(6)
    bridge_token = "qa-bridge-" + secrets.token_hex(6)
    api_url, web_url, bridge_url = (f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{web_port}",
                                    f"http://127.0.0.1:{bridge_port}")
    server_db = out_dir / "qa_server.db"
    inproc_db = out_dir / "qa_inproc.db"

    safe = {
        # Isolation: never use the real DB, MT5 account, Binance keys or notification bots
        "MT5_BRIDGE_URL": bridge_url, "MT5_API_SECRET": bridge_token,
        "BINANCE_API_KEY": "", "BINANCE_API_SECRET": "", "BINANCE_FUTURES_URL": "http://127.0.0.1:9",
        "METAAPI_TOKEN": "", "METAAPI_ACCOUNT_ID": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
        "ADMIN_PASSWORD": password, "JWT_SECRET_KEY": secrets.token_hex(16),
        "ENABLE_LOG_CLEANUP": "false", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
    }
    base_env = {**os.environ, **safe}
    procs = Procs(out_dir)
    extra = [f"- Stage: pre-deploy (isolated: SQLite in report folder, fake MT5 bridge, no Binance keys)"]
    try:
        run_step("compile_backend", [PY, "-m", "compileall", "-q", "-x", r"(venv|\.venv|__pycache__)", str(BACKEND)],
                 ROOT, base_env, out_dir, timeout=300)
        extra.append("- Backend compiles: yes")

        if args.ui and not args.skip_build:
            fe_env = {**base_env, "NEXT_PUBLIC_API_URL": api_url}
            run_step("frontend_build", ["npx", "next", "build"], FRONTEND, fe_env, out_dir, timeout=900)
            extra.append("- Frontend production build: yes")

        procs.start("mock_mt5_bridge", [PY, str(QA / "mock_mt5_bridge.py"), "--port", str(bridge_port),
                                        "--token", bridge_token], ROOT, base_env)
        wait_http(bridge_url + "/", 30, {"Authorization": f"Bearer {bridge_token}"}, "mock MT5 bridge")

        be_env = {**base_env, "DATABASE_URL": f"sqlite:///{server_db.as_posix()}"}
        procs.start("backend", [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(api_port)],
                    BACKEND, be_env)
        wait_http(api_url + "/api/ping", 120, name="backend")

        if args.ui:
            fe_env = {**base_env, "NEXT_PUBLIC_API_URL": api_url}
            if args.skip_build:
                procs.start("frontend", ["cmd", "/c", "npx", "next", "dev", "-p", str(web_port)] if IS_WIN else
                            ["npx", "next", "dev", "-p", str(web_port)], FRONTEND, fe_env)
            else:
                procs.start("frontend", ["cmd", "/c", "npx", "next", "start", "-p", str(web_port)] if IS_WIN else
                            ["npx", "next", "start", "-p", str(web_port)], FRONTEND, fe_env)
            wait_http(web_url + "/", 240, name="frontend")

        test_env = {**base_env,
                    "QA_MODE": "pre", "QA_API_URL": api_url, "QA_WEB_URL": web_url,
                    "QA_ADMIN_PASSWORD": password, "QA_ALLOW_WRITES": "1",
                    "QA_MOCK_BRIDGE_URL": bridge_url, "QA_MOCK_BRIDGE_TOKEN": bridge_token,
                    "QA_ARTIFACTS": str(out_dir), "DATABASE_URL": f"sqlite:///{inproc_db.as_posix()}"}
        selection = [] if args.ui else ["-m", "not ui"]
        if args.k:
            selection += ["-k", args.k]
        log("running pre-deploy suites ...")
        rc = subprocess.run(pytest_cmd(out_dir, selection + args.pytest_args), cwd=QA, env=test_env).returncode
    except Exception as e:
        log(f"SETUP FAILED: {e}")
        extra.append(f"- **Setup failed:** {str(e)[:1500]}")
        rc = 2
    finally:
        procs.stop_all()
    verdict = write_report(out_dir, "pre", out_dir / "junit.xml", extra, started)
    return 0 if (rc == 0 and verdict == "PASS") else 1


# --------------------------------------------------------------------------- post

def stage_post(args, out_dir, started):
    api_url = (args.api or os.getenv("QA_API_URL") or "").rstrip("/")
    web_url = (args.web or os.getenv("QA_WEB_URL") or "").rstrip("/")
    if not api_url or not web_url:
        raise SystemExit("post needs --api and --web (or QA_API_URL / QA_WEB_URL)")
    if not os.getenv("QA_ADMIN_PASSWORD"):
        log("WARNING: QA_ADMIN_PASSWORD not set -> admin checks (MT5 health, file list, writes) will be skipped")

    env = {**os.environ, "QA_MODE": "post", "QA_API_URL": api_url, "QA_WEB_URL": web_url,
           "QA_ALLOW_WRITES": "1" if args.allow_writes else "0", "QA_ARTIFACTS": str(out_dir),
           "QA_LIVE_ORDERS": "0", "PYTHONUTF8": "1"}
    if args.live_orders:
        if not sys.stdin.isatty():
            raise SystemExit("--live-orders must be run by a person in an interactive terminal")
        print("\n!!! --live-orders will OPEN and CLOSE a REAL 0.01 lot XAUUSDc order on your MT5 account.")
        print("!!! If the account is a hedging account and closing fails, you must close it manually.")
        if input("Type  I ACCEPT REAL ORDERS  to continue: ").strip() != "I ACCEPT REAL ORDERS":
            raise SystemExit("aborted")
        env["QA_LIVE_ORDERS"] = "1"

    extra = [f"- Stage: post-deploy", f"- API: {api_url}", f"- Web: {web_url}",
             f"- Writes: {'on (QA paper portfolios created then deleted)' if args.allow_writes else 'off (read-only)'}",
             f"- Direct VPS bridge checks: {'on' if os.getenv('QA_MT5_BRIDGE_URL') else 'off'}",
             f"- Live orders: {'ON' if env['QA_LIVE_ORDERS'] == '1' else 'off'}"]
    selection = [] if args.ui else ["-m", "not ui"]
    if args.k:
        selection += ["-k", args.k]
    log("running post-deploy suites ...")
    rc = subprocess.run(pytest_cmd(out_dir, selection + args.pytest_args), cwd=QA, env=env).returncode
    verdict = write_report(out_dir, "post", out_dir / "junit.xml", extra, started)
    return 0 if (rc == 0 and verdict == "PASS") else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["pre", "post"])
    ap.add_argument("--no-ui", dest="ui", action="store_false", help="skip browser tests")
    ap.add_argument("-k", help="only run tests matching this pytest expression")
    ap.add_argument("--api", help="post: deployed backend URL")
    ap.add_argument("--web", help="post: deployed frontend URL")
    ap.add_argument("--allow-writes", action="store_true", help="post: create/delete QA paper portfolios")
    ap.add_argument("--live-orders", action="store_true", help="post: real 0.01 lot open/close (asks to confirm)")
    ap.add_argument("--skip-build", action="store_true", help="pre: use next dev instead of next build + start")
    ap.add_argument("--api-port", type=int, default=8011)
    ap.add_argument("--web-port", type=int, default=3011)
    ap.add_argument("--bridge-port", type=int, default=8099)
    ap.add_argument("pytest_args", nargs="*", help="extra args after -- are passed to pytest")
    args = ap.parse_args()

    started = dt.datetime.now()
    out_dir = QA / "reports" / f"{started:%Y%m%d-%H%M%S}-{args.stage}"
    out_dir.mkdir(parents=True, exist_ok=True)
    rc = stage_pre(args, out_dir, started) if args.stage == "pre" else stage_post(args, out_dir, started)
    sys.exit(rc)


if __name__ == "__main__":
    main()
