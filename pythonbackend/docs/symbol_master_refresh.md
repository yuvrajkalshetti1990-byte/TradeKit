# Symbol Master Refresh Runbook (FYERS)

The active Symbol Master is `pythonbackend/data/sm-extract/CompactScrip.csv`,
generated from the FYERS public NSE_FO + BSE_FO symbol masters. Its provenance is
recorded in the sidecar `CompactScrip.meta.json` (`source: FYERS`).

## 1. Why refresh exists
- The Symbol Master goes **stale**: weekly/monthly expiries roll off and new
  strikes are listed as the index moves.
- A stale file breaks expiry resolution and auto-strike symbol validation
  (e.g. "no current weekly", missing CE/PE for the ATM ladder).
- Check current freshness/coverage anytime:
  `GET /api/v1/broker/symbol-master/health?index=ALL`

## 2. Refresh frequency
- **Monthly**, after the monthly expiry (before the next session). NOT daily.
- **On-demand (manual)** if the health endpoint shows `INSUFFICIENT_COVERAGE`
  or auto-strike preview reports missing symbols for the current weekly.

## 3. Dry-run command (safe any time — never replaces)
```bash
cd pythonbackend
python3 scripts/monthly_refresh_symbol_master.py --dry-run
```
Generates + validates a candidate file under `data/sm-generated/` and writes a
report. Does not touch the active file. `backendRestartRequired=false`.

## 4. Active replacement command
```bash
cd pythonbackend
python3 scripts/monthly_refresh_symbol_master.py --replace-active
```
Replaces the active CSV only when **validation PASS** and **runtime-safety PASS**.
Performs a timestamped backup (`data/sm-backups/`) + atomic `os.replace`, writes
`CompactScrip.meta.json`, and prints the restart requirement.

Override the soft window/unknown-safety blocks (never the engine/trade blocks):
```bash
python3 scripts/monthly_refresh_symbol_master.py --replace-active --force-window
```

## 5. Safety rules
Replacement is **refused** when:
- `ENGINE_RUNNING` — any index engine is running (hard; not overridable).
- `ACTIVE_MANUAL_TRADE` — active manual/QTP trades exist (hard; not overridable).
- `TRADING_WINDOW_ACTIVE` — now is 09:00–15:45 IST on a weekday (soft; `--force-window`).
- `RUNTIME_SAFETY_UNKNOWN` — backend unreachable, can't confirm safety (soft; `--force-window`).
- `VALIDATION_FAILED` / `REPLACEMENT_GATE_FAILED` — generated file failed checks.

`ACTIVE_STRATEGY_TRADE` is covered by `ENGINE_RUNNING` (no live strategy trade can
exist while the engine is stopped; `/status` exposes no per-trade count).

## 6. Backend restart requirement
`symbol_master.py` caches the Symbol Master on first load, so a running backend
keeps serving the OLD file until restarted. After a successful replacement:
```bash
# restart ONLY when no active trading session is running
pm2 restart trading-backend      # production
```
The refresh scripts never restart the backend automatically.

## 7. Validation commands after restart
```bash
curl -s "http://127.0.0.1:8000/api/v1/broker/symbol-master/health?index=ALL" | python3 -m json.tool
curl -s "http://127.0.0.1:8000/api/v1/broker/expiries?index=NIFTY" | python3 -m json.tool
curl -s "http://127.0.0.1:8000/api/v1/strategy/auto-strikes/preview?index=NIFTY&expiryMode=CURRENT_WEEKLY&referenceMode=MANUAL&manualReferencePrice=23340" | python3 -m json.tool
```
Expect: `source: FYERS`, NIFTY/SENSEX current+next+monthly present, BANKNIFTY
monthly-only, and the auto-strike preview PASS (ATM 23350, S1–S5 23200/23300/23350/23400/23500).

## 8. What NOT to do
- Do **not** refresh during an active trading session.
- Do **not** delete backups in `data/sm-backups/`.
- Do **not** commit generated files, backups, or logs (they are gitignored).
- Do **not** run a daily cron — monthly only (see `deploy/cron/symbol_master_refresh.example`).
- Do **not** restart the backend while a session is live.

## Schedule template (not installed)
See `pythonbackend/deploy/cron/symbol_master_refresh.example` — a monthly cron
line (1st of month, 08:15 IST). Install manually only; nothing is auto-installed.
