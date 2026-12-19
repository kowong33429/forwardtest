# 2. Post-deploy QA checklist

Run this **right after every deploy**, against the deployed backend (Render) and frontend (Vercel).
Default is **read-only**: it does not change production data.

## Steps

1. **Wait for the deploy to finish** (Render free tier may sleep: the first request can take ~1 min;
   the suite retries via its timeouts).
2. **Set secrets for this terminal only** (never commit them):
   ```powershell
   $env:QA_ADMIN_PASSWORD = "<admin password of the deployed backend>"
   # optional, to also check the VPS bridge directly:
   $env:QA_MT5_BRIDGE_URL = "http://<vps-ip>:8000"
   $env:QA_MT5_API_SECRET = "<MT5_API_SECRET of the bridge>"
   ```
3. **Run the read-only smoke suite**:
   ```powershell
   .venv\Scripts\python qa\run_qa.py post --api https://<backend>.onrender.com --web https://<frontend>.vercel.app
   ```
4. **Optional write check** (creates a `QA-AUTO-…` *paper* portfolio through the API and the UI,
   pauses / hides / deletes it again; the deleted rows stay soft-deleted in the DB):
   ```powershell
   .venv\Scripts\python qa\run_qa.py post --api ... --web ... --allow-writes
   ```
5. **Optional real-order check — a person runs this, never the agent.** Opens and closes a real
   0.01 lot XAUUSDc and asks you to type a confirmation. Check MT5 afterwards that nothing is left open:
   ```powershell
   .venv\Scripts\python qa\run_qa.py post --api ... --web ... --live-orders
   ```
6. **Read** `qa/reports/latest/report.md`. Verdict must be **PASS**. If not: roll back or hot-fix,
   then run step 3 again.

## What it covers

| Area | Checks |
|---|---|
| Deployed backend | up, trace-id header, all core routes present, CORS for the frontend, login, admin routes protected |
| Data | algorithm library complete and pointing at existing files, portfolio list shape, trade / futures trade history, engine logs, market prices (Binance reachable from the server) |
| MT5 / VPS | deployed backend → VPS bridge → MT5 connected, **balance** > 0; (direct) terminal connected, bridge refuses requests without token, trading allowed, **open orders readable**, XAUUSDc symbol + ≥130 daily candles, every DB real-forex position still exists on MT5 |
| UI | dashboard renders the same portfolios as the API, ticker live, no console errors, login guard, login / logout, library visible, history page |
| `--allow-writes` | create paper portfolio + select algorithm via API and UI, pause/resume, hide/show, delete, validation |
| `--live-orders` | real open → visible in positions → close → nothing left open |
