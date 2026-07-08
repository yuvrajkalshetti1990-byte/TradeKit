# legacy/ — relocated non-runtime code (Phase 9, 2026-07-08)

Nothing here is imported by the application. Files were **moved, not deleted**
(program rule: no aggressive deletion). Each entry lists why it is unused, who
used it, and a removal recommendation. `git log --follow` preserves history.

## root_scripts/ — one-off audit/scratch scripts

Formerly at `pythonbackend/` root (16 files) and repo root (3 files). All were
declared non-runtime in CLAUDE.md ("Loose audit scripts at pythonbackend/ root
are not runtime — never import them from app code") and a full-repo reference
scan (app/, db/, tests/, scripts/, parity/, main.py, start scripts,
package.json) found zero imports or invocations.

| File | Why unused / prior use | Removal recommendation |
|---|---|---|
| `audit_rehydration.py`, `audit_scope.py`, `audit_system.py`, `audit_validation_api.py` | One-off session audits (Sessions 8–14 era) run manually during bug hunts; superseded by tests/characterization/ | Delete after 2 quiet months |
| `config_persistence_audit.py`, `duplicate_integrity_audit.py` | One-off DB/config integrity checks; superseded by tests + tools/arch_audit.py | Delete after 2 quiet months |
| `export_parity_logs.py` | Manual parity-log exporter used before parity/tv_parity_diff.py existed | Delete; tv_parity_diff covers the need |
| `test_0915.py`, `test_market_open.py`, `test_mcp.py`, `test_revision.py`, `test_risk.py`, `test_validation.py` | Root-level scratch "tests" never collected by `pytest tests/`; real coverage lives in tests/ | Delete after confirming no unique scenarios worth porting |
| `validate_engine.py`, `verify_lifecycle.py` | Manual engine/lifecycle verification predating the characterization suite | Delete; characterization suite supersedes |
| `append_models.py` | One-off codegen/append helper for db models | Delete |
| `testbfile.py` (was repo root) | Scratch file | Delete |
| `replace_market_strikes.py`, `rewrite_strike_table.py` (were repo root) | One-off migration scripts for the strike-table rework (ARCHITECTURE.md R5) | Delete; migrations long since applied |

## Evaluated and intentionally NOT moved

- **`fetch_option_ltp_dhan` (`app/services/option_ltp.py`)** — flagged by the
  Phase 0 audit as dead (HDFC/Dhan broker removed 2026-06-11), but it is in
  fact REACHABLE: `PROVIDER_PRIORITY = [FYERS, ZERODHA, DHAN]` still routes the
  LTP preflight fallback chain through it, and three test files pin that
  behavior. Removing it silently changes preflight attempt reports. Needs a
  product decision (drop DHAN from PROVIDER_PRIORITY first, in its own
  reviewed change), not a code-cleanup move.
- **`app/strategy/parity_diff.py` vs `parity/parity_diff.py` (R4)** — both
  referenced; ownership decision still open (ARCHITECTURE.md §15.6).
