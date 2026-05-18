# Option Straddle Trading Platform

NSE options straddle trading engine and frontend dashboard mapped strictly to authoritative Pine Script rules.

## Overview
Options straddle trading platform with Pine-aligned execution and recovery mechanisms designed for NSE indices (NIFTY, BANKNIFTY, SENSEX). 

* **Purpose**: Execute options straddle strategy rules with absolute mathematical parity against an authoritative TradingView Pine Script (`pinescript_row.pine`).
* **Trading Workflow**: Runs a synchronized 3-minute candle grid loop for indicator, signal, and regime tracking alongside a high-frequency 1-second tick loop for strict execution checks (Stop Loss, Targets, and Time Exits).
* **Strategy Flow**: Supports straddle buying (LONG) and straddle selling (SHORT) legs centered around the ATM strike slot (S3) with multi-strike structural filters.

---

## Architecture
The system enforces a strict one-directional data and execution flow:

```
Market Data (Fyers API)
    ↓ (History Quotes Semaphore / REST Live Quotes)
Strategy Engine (3-Min Candle Grid + 1s Tick Loop)
    ↓ (Indicator Parity / Execution Checks)
Execution Layer (Smart SL / Trailing Stop / Time Exit)
    ↓ (SQLite db / aiosqlite Session Tracing)
Persistence (strategy_data.db: Trades, States, Audits)
    ↓ (FastAPI REST JSON Status Output)
UI (Next.js dashboard and operational controls)
```

---

## Repository Structure
* **`pythonbackend/`**: Core FastAPI Python backend application.
  * **`app/`**: Contains app configuration, REST routes (`strategy_routes.py`, `auth_routes.py`), and the core trading strategy submodules.
    * **`strategy/`**: Houses the main runtime runner (`strategy_runner.py`), indicators (`indicators.py`), signal logic (`signal_engine.py`), and state models (`strike_state.py`).
  * **`db/`**: Handles SQLite database operations, schema definitions, and model persistence.
  * **`parity/`**: Local validation tools and parity comparison scripts used to compare engine calculations against the authoritative Pine Script reference math.
  * **`data/`**: Configuration storage and token files.
* **`trading-ui/`**: Next.js (App Router) user interface. Contains custom components (e.g. `StrikePricesTable.tsx` and `StartupOrchestrator.tsx`) to render real-time telemetry from `/api/v1/strategy/table-snapshot`.
* **`start-all.sh`**: Root bash script to automatically configure, verify, and execute both frontend and backend processes in a unified terminal session.

---

## Setup

### Prerequisites
* **Python**: Python 3.12+ (managed via a local virtual environment in `.venv/`).
* **Node.js**: Node.js 18+ (needed for building and running the TypeScript Next.js frontend).
* **Broker Account**: Active API credentials with Fyers.

### Install Steps
1. **Initialize Virtual Environment & Install Python Dependencies**:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r pythonbackend/requirements.txt
   ```
2. **Install Frontend Dependencies**:
   ```bash
   cd trading-ui
   npm install
   cd ..
   ```

### Environment Variables
Configure a `.env` file under the `pythonbackend/` directory with the following variables:
```ini
PORT=8000
FRONTEND_URL=http://localhost:3000
FYERS_CLIENT_ID=your_client_id
FYERS_SECRET_KEY=your_secret_key
FYERS_REDIRECT_URI=http://127.0.0.1:8000/auth/fyers/callback
```

---

## Run

### Option A: Full Startup Script (Recommended)
This script stops any existing processes on ports 8000/3000, fires up both components, and streams log output.
```bash
# Standard start (dev mode frontend unless already compiled)
bash start-all.sh

# Recompile frontend and start (run after code changes)
bash start-all.sh --rebuild
```

### Option B: Backend Only
```bash
cd pythonbackend
source ../.venv/bin/activate
python main.py
```

### Option C: Frontend Only
```bash
cd trading-ui
npm run dev
```

---

## Configuration
All configuration parameters map directly to Pine Script strategy inputs and are stored in JSON under `pythonbackend/data/strategy_config_nifty.json`.

* **Strikes (S1..S5)**: Explicit strike select definitions. S3 acts as the hard anchor for ATM.
* **Short Strategy Config**:
  * `lots`: Quantity multiplier.
  * `ignore_logic`: Bypasses indicators to trigger forced entry on the start time window.
  * `fixed_sl` & `fixed_target`: Absolute point safeguards.
  * `smart_sl_disable`: Disables SL checking below dynamic point margins.
  * `time_exit_enabled` (defaults to 14:30 IST).
* **Long Strategy Config**:
  * `lots`: Quantity multiplier.
  * `adx_threshold`: Restricts entries when volatility is flat.
  * `strict_entry`: Hard indicator verification gates.
  * `time_exit_enabled` (defaults to 15:10 IST).
* **Logic Config**:
  * `chop_threshold` (default 61.8): Wired into regime categorization logic.
  * `calc_mode`: Auto vs manual pricing modes.

---

## Database
SQLite (`strategy_data.db`) acts as the absolute authority for session logs and persistence.
* **`trades`**: Execution rows with precise entry/exit timestamps, filled prices, slippage, trade ids, and exit triggers.
* **`strike_state`**: Buffer serialization (`roc_buffer`, `chop_buffer`), tracking states (TSL activation, SL status), and historical values used to maintain runtime consistency.
* **`audit_logs`**: Step-by-step indicator updates and execution decision dumps.
* **`operational_events`**: Telemetry log storage tracking restarts, crash events, and rehydration checks.

---

## Recovery Behavior
* **Rehydration Gate**: On startup, `_sync_strike_state_from_db` executes. It scans database logs for active trades matching `today`'s date.
* **State Recovery**: Restores `lSig`, `banked`, high/low tracking, and active trade positions to prevent duplicate entries or mismatched stops upon unexpected server restarts.
* **P&L Syncing**: Aggregates realized P&L from today's closed trades, ensuring the dashboard doesn't reset to 0 after server restarts.

---

## Known Limitations
* **Historical Daily P&L Rollups**: The `daily_pnl` database table exists in the schema but remains unpopulated. The global account `total_pnl` is calculated only from the active session's realized P&L and resets on rollover.
* **MTM Stop Loss/Target Controls**: Frontend MTM trailing input options are display-only and currently lack underlying execution hooks in the `StrategyState` backend logic.
* **Trade History Limit**: The `/trades` API endpoint filters returned elements to the current date (`entry_time.startswith(today_str)`). Older rows remain in the DB but are not rendered under the history panel.

---

## Troubleshooting

*   **WS Stale Data at Market Open (09:15)**
    *   **Check**: Entry price significantly differs from session open, or live prices are inconsistent across strikes.
    *   **Action**: Stop engine, verify websocket stream health, restart engine, and review backend logs.
*   **Unexpected candle timing or missing updates**
    *   **Check**: Backend logs, websocket activity, and candle timing alignment (dimmed dashboard view or Yellow/Red stale data alerts).
    *   **Action**: Restart the engine if stream desynchronization or a prolonged broker data gap (> 300 seconds) is detected.
*   **Indicators show '--' after startup**
    *   **Check**: Warmup completeness, historical backfill load progress, and startup initialization logs.
    *   **Action**: Restart the engine and verify that the startup routine successfully populates initial indicator state.
*   **Locked Databases (SQLite Error: database is locked)**
    *   **Check**: Active processes running concurrent backend threads or duplicate engines trying to bind to the same database file.
    *   **Action**: Identify and terminate dangling backend processes by running `lsof -ti:8000 | xargs kill -9` before restarting.

---

## Notes
* **authoritative Pine Script**: Any change in Python strategy math must strictly preserve parity with `pinescript_row.pine`. 
* **Parity Verification**: Always verify calculations by running `python -m parity.tv_parity_diff` against actual TradingView chart exports before deploying modifications.
