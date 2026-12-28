# 1. Pre-deploy QA checklist

Run this **before every deploy**, on the code you are about to ship. It is fully isolated:
throw-away SQLite DB in the report folder, a fake MT5 bridge, Binance keys blanked. It never
touches the real database, the VPS / MT5 account or Binance.

## Steps

1. **Ports free**: 8011 (backend), 3011 (frontend), 8099 (fake MT5 bridge).
   Stop any dev servers using them, or pass `--api-port/--web-port/--bridge-port`.
2. **Dependencies** (first time / after requirements change):
   ```powershell
   .venv\Scripts\python -m pip install -r backend\requirements.txt -r qa\requirements.txt
   .venv\Scripts\python -m playwright install chromium
   cd frontend; npm install; cd ..
   ```
3. **Run the suite**:
   ```powershell
   .venv\Scripts\python qa\run_qa.py pre
   ```
   (faster loop while fixing: `--skip-build` uses `next dev`; `--no-ui` skips browser tests;
   `-k mt5` runs only matching tests.)
4. **Read** `qa/reports/latest/report.md`. Verdict must be **PASS**.
5. For every FAIL / ERROR: open the screenshot (`qa/reports/latest/screenshots/`) and the logs
   (`backend.log`, `frontend.log`, `mock_mt5_bridge.log`), find the root cause, fix, re-run.
6. **Known bugs (xfail)** are allowed but must be listed in the deploy notes. If one turns
   into `XPASS(strict)` = the bug was fixed: remove its `xfail` marker.
7. Only deploy when the verdict is PASS.

## What it covers

| Area | Checks |
|---|---|
| Build | all backend Python compiles; `next build` succeeds |
| Health & auth | `/api/ping`, OpenAPI routes, CORS, login ok / wrong password, every admin route rejects missing / forged tokens |
| Algorithm library | 7 built-in algorithms seeded with correct file/type, strategy file list hides helpers, register validation (empty name, bad type, path traversal, helper file, missing file, duplicate), register → in use can't delete → delete |
| Portfolios | create a paper portfolio for **every** algorithm (linked correctly), default naming, pause/resume, hide/show, delete, validation (unknown algo, bad mode, 0 / negative balance), real mode refused for stock |
| Orders / logs / prices | trade + futures trade history pagination, ordering and search, engine logs, market prices shape (+ live Binance data, `external`) |
| MT5 bridge (VPS) via fake bridge | backend `/api/mt5/health` connects and returns **balance**; bad token rejected; **open** buy/sell, **get orders** (positions + portfolio tag), modify SL/TP, **close** (netting), market-closed error, weekend / broker-disabled market check, daily candles |
| Engine order flow | REAL forex tick opens order on MT5 with `FT-P<id>` tag, correct lot size, ticket saved in DB, no duplicate on next tick; next flat signal **closes** it (netting + hedging); paper never sends orders; orphan order of this portfolio recovered, other portfolio's ignored; paused skipped |
| Deposits (real v15 family) via fake Binance | a USDT transfer into / out of the futures wallet is counted once and sizes only NEW trades; open trades, their stops and the monthly brake are unchanged; lost connection, crash, money not on Binance, too large withdrawal |
| 50 + 50 (real-money mode) via fake Binance | V10 trades exactly half size, N2 short with stop / target / BTC hedge, limits, wrong coin, exits, lost answers, same coin in both halves; switching a portfolio leaves its open trades alone; trouble in N2 never stops V10; the one-time portfolio setup |
| 50 + 50 + legs (real-money mode) via fake Binance | leg targets become orders at the right size, V10 and N2 orders unchanged, Binance minimum orders, missing data leaves positions and sets off an alert, same coin in V10 and a leg on both sides, lost and refused orders, switching leaves open trades alone; coin stop, size rule and coin choice formulas; the one-time portfolio setup |
| Position limit at the coin's leverage (-2027) via fake Binance | same order size again at lower leverage down to 1x, never a double order, other refusals unchanged, overlay and legs keep half of the wallet free for news shorts, open trades untouched, a plain reason for every order not opened |
| News status (`/news`) via fake exchanges | each source readable / blocked / timed out / spare address; reason per listing (traded, waiting, not on Binance, too young, missed by the bot) equals the bot's own conditions; never writes the table the bot trades from |
| UI (Chromium) | dashboard matches API, ticker has prices, no console errors, `/algorithms` requires login, wrong password error, login/logout, library cards, add-algorithm file list, **create paper portfolio by clicking** (mode → algorithm → money → name → Go) then pause/resume, hide/show (dashboard reflects it), delete; REAL mode warning + cancel creates nothing; 0 balance blocked; history page |
