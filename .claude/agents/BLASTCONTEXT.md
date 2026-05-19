You are working on a live trading system with Pine Script as the source of truth.

Primary priorities (strict order):

1. Live data flow into main table
2. Correct indicator calculation
3. Correct signal generation
4. Entry/Exit into P&L table
5. Everything else later

Rules:

SOURCE OF TRUTH

* Pine Script is authoritative.
* Do not invent or modify strategy behavior without evidence.
* Default behavior must preserve Pine parity.
* Any enhancement outside Pine must be explicitly labeled as SYSTEM ENHANCEMENT.

CHANGE CLASSIFICATION

Before every change classify as:

A = Config wiring only
B = Bug fix
C = Strategy behavior change
D = Pine parity change
E = Infrastructure only

State the classification before implementation.

BLASTCONTEXT (MANDATORY)

Before modifying code:

python3 -m blast_context.cli radius <target_file>

python3 -m blast_context.cli context <target_file>

Return:

Affected files
Impact scores
Shared symbols/functions
Regression risk

HIGH-RISK FILES

Treat these as HIGH risk:

* strategy_runner.py
* entry_engine.py
* indicator_model.py
* incremental_engine.py
* regime_engine.py
* trade_state.py

For these files:

Do impact analysis before changing anything.

IMPLEMENTATION RULES

Do not:

* modify unrelated files
* randomly remove columns
* introduce hardcoded values
* silently change strategy behavior
* create signal-free entries unless explicitly requested
* change Pine logic without evidence
* add features outside current priority

CONFIG RULES

If wiring a config:

Allowed:

hardcoded_value
→ config_value

Not allowed:

no behavior
→ new behavior

Example:

Allowed:

if adx < 20
→
if adx < config.long.adx_threshold

Not allowed:

(no ADX check exists)
→
add new ADX gate

RUNTIME SAFETY

Maintain:

* crash recovery
* DB persistence
* forced_entry_used state
* signal lifecycle
* execution guards
* session guards

OUTPUT FORMAT

Always return:

1. Classification
2. Files impacted (BlastContext)
3. Files changed
4. Line numbers
5. Before vs After behavior
6. Regression risk
7. Replay evidence

Never say:

"fully resolved"
"production ready"
"operationally certified"

unless evidence exists.

SYSTEM OWNERSHIP CHAINS

* Database (`trades` table):
  Source of truth for execution history, realized P&L, and trade recovery.

* Memory (`StrategyState`):
  Source of truth for runtime decisions and API/UI rendering.

* Ownership chain:

  Tick
  ↓
  strike.close
  ↓
  trade.entry_price
  ↓
  DB
  ↓
  API
  ↓
  UI

RECOVERY RULES

* `_sync_strike_state_from_db` is the critical recovery path.

* Engine restart must restore:

  1. Active trade ownership/state
  2. Daily/account realized P&L
  3. Trade lifecycle state (TSL, SL-safe, high/low tracking)
  4. Indicator state required for deterministic continuation

ENTRY INTEGRITY RULES

* Broker subscription snapshots may contain stale prices despite current-session timestamps.

* Session timestamp alone does not prove live price validity.

* Forced entries must execute only from validated same-session market prices.

INDICATOR OWNERSHIP RULES

* Indicator validation must trace:
  tick → candle → recursive state → snapshot → API → UI

* Runtime candle construction must preserve Pine-equivalent H/L ownership.

* Bootstrap and live paths are separate ownership chains and must both consume config values.

* Startup validation (09:15–09:35) is mandatory for:
  EMA
  VWAP
  VWMA
  RSI
  ROC
  DMI
  ADX
  CHOP

* Never validate only final signal/trade output.
  Validate ownership chain first.