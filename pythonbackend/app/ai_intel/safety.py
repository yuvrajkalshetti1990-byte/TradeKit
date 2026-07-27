"""AI engine safety primitives (PR-3 / M0): kill switch, LLM circuit breaker,
and the mechanically-enforced advisory-boundary import guard.

Baseline: docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md v1.2 §2.1, §10-R10,
§12 (safety invariants), §12.8 (circuit breaker).

This module is the ONLY place the isolation contract's rules live — the AST
test in tests/test_ai_import_boundary.py imports and reuses THESE lists and
functions rather than duplicating scanning logic, so there is a single source
of truth for "what may app.ai_intel import".
"""
from __future__ import annotations

import ast
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Advisory-boundary import guard (design §2.1, §12) ───────────────────────
#
# Nothing under app/ai_intel/ may import from these prefixes. A prefix match
# means the dotted import name equals the prefix OR starts with "<prefix>.".
FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = (
    # Every execution-orchestration service — the AI must never place, arm,
    # reconcile, or route an order.
    "app.services.execution_service",
    "app.services.execution_orchestrator",
    "app.services.execution_consistency_validator",
    "app.services.execution_state",
    "app.services.execution_truth_recovery",
    "app.services.live_",  # covers every app.services.live_* module (LIVE-*)
    # The entire broker-adapter surface — PAPER and LIVE adapters alike.
    "app.adapters",
    # The runner/execution mutation modules in app.strategy — NOT "pure
    # functions" (design §2.1's carve-out is indicators/regime classification
    # only). These are the modules that actually move state or call a broker.
    "app.strategy.strategy_runner",
    "app.strategy.entry_engine",
    "app.strategy.exit_engine",
    "app.strategy.entry_coordinator",
    "app.strategy.exit_coordinator",
    "app.strategy.tick_processor",
    "app.strategy.bar_processor",
    "app.strategy.market_open_entry_service",
    "app.strategy.mtm_supervisor",
    "app.strategy.live_shadow",
    "app.strategy.day_open_service",
    "app.strategy.recovery_service",
    "app.strategy.runner_policy",
    "app.strategy.directional_state",
    "app.strategy.broker_adapters",
    # NOTE: app.strategy.data_engine is intentionally NOT listed here — see the
    # function-level carve-out in ALLOWED_LOCAL_IMPORT_PREFIXES below.
    # fetch_strike_candles/fetch_all_strikes (the async I/O functions in that
    # module) are still blocked because bare `app.strategy.data_engine` and any
    # OTHER symbol from it fail NOT_ALLOWLISTED (deny-by-default) — only the
    # exact allowlisted name resolves.
)

# Local (app./db.) imports NOT on this list are refused by default (deny by
# default — design's stated mitigation for "boundary list too narrow"). Adding
# an entry here is a conscious, reviewable act, not an accident.
ALLOWED_LOCAL_IMPORT_PREFIXES: tuple[str, ...] = (
    "app.config",                         # pure static constants (DATA_DIR, CORS, keys)
    "db.ai_models",                       # own storage (PR-1)
    "db.models",                          # read-only trade/candle loaders
    "db.manual_models",                   # read-only manual-trade loaders
    "app.models.fyers_model",             # cached/serialized REST quotes+history
    "app.models.market_model",            # NSE fallback + cookie plumbing
    "app.models.market_session",          # compute_session_state (holiday/hours)
    "app.models.nse_holidays",
    "app.models.indicator_model",         # pure functions only (IV/Greeks)
    "app.strategy.regime_engine",         # pure classifiers
    "app.strategy.indicators",            # pure indicator math
    "app.strategy.types",                 # enums / dataclasses
    "app.strategy.constants",
    "app.strategy.config",                # StrategyConfig — read config only
    "app.routes.auto_strike_routes",      # ladder math helpers (read-only reuse)
    "app.services.strike_selection_master",  # get_current() — read only
    "app.services.ai_settings",           # own settings (PR-2)
    # Own credential store. Same class as ai_settings: a file-backed
    # settings/secret reader with no execution, broker, order or trading-state
    # surface whatsoever. The LLM provider layer needs it to resolve the
    # selected provider's API key at call time (so a key saved in the UI works
    # without a restart). Added deliberately — this list is deny-by-default and
    # every entry is a reviewable decision, per this module's docstring.
    "app.services.ai_credentials",
    "app.middleware.api_auth",            # mounted automatically; not a boundary risk
    # Function-level carve-out (PR-5): align_and_build_straddle is a pure,
    # side-effect-free function (list-in/list-out, no adapter/DB calls) that
    # implements the Pine-parity synthetic-straddle OHLC formula (CLAUDE.md
    # "Synthetic straddle OHLC formula" — the 4-candidate max/min rule).
    # Reimplementing that formula independently in the AI package would
    # violate Pine-parity rules ("do NOT simplify to max(open, close)").
    # The REST of app.strategy.data_engine (fetch_strike_candles,
    # fetch_all_strikes) calls broker adapters and writes the candles table —
    # those stay blocked: this is an exact-name allow, not a module allow, so
    # bare `import app.strategy.data_engine` or any other symbol from it still
    # resolves NOT_ALLOWLISTED.
    "app.strategy.data_engine.align_and_build_straddle",
    # Same carve-out class (PR-5): pure symbol-string construction, no I/O.
    # CLAUDE.md §5: "A valid expiry date does NOT guarantee a valid compact
    # weekly Fyers symbol" — reimplementing weekly-vs-monthly symbol logic
    # independently is exactly the parity-bug class that rule warns about.
    "app.strategy.data_engine.build_fyers_symbol",
)


class AdvisoryBoundaryViolation(ImportError):
    """Raised by assert_advisory_boundary() when a forbidden or unlisted
    local import is found under the scanned package."""


def _stdlib_top_level_names() -> frozenset[str]:
    return frozenset(sys.stdlib_module_names)  # Python 3.10+


def _import_candidates(tree: ast.Module) -> set[str]:
    """Every dotted module name a file's import statements could resolve to.

    For `from X import Y`, only the combined X.Y form is collected — NOT bare
    X. Python's grammar can't tell "Y is a submodule of X" from "Y is a name
    defined inside X" without executing the import, so X.Y must be checked to
    catch `from app.services import execution_service`. But X alone is almost
    always just a namespace package (e.g. `app.models`, home to dozens of
    unrelated modules) and must NOT be required to be independently
    allowlisted — that would false-positive on legitimate submodule imports
    like `from app.models import fyers_model` (fyers_model is allowlisted;
    the bare `app.models` package is not, and should not need to be).
    Any forbidden PACKAGE (e.g. `app.adapters`) is still caught because the
    combined form `app.adapters.<anything>` matches its prefix.
    Relative imports (level > 0) are always in-package (app.ai_intel.*) and
    are skipped — they can never resolve outside this package's own tree.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # relative import — always in-package, safe
            if node.module:
                for alias in node.names:
                    names.add(f"{node.module}.{alias.name}")
    return names


def _matches_prefix(name: str, prefix: str) -> bool:
    """Dot-boundary prefix match, EXCEPT prefixes ending in "_" (e.g.
    "app.services.live_"), which are name-fragment wildcards matched by plain
    startswith — LIVE-* modules don't share a common dotted-path prefix, only
    a common filename prefix."""
    if prefix.endswith("_"):
        return name.startswith(prefix)
    return name == prefix or name.startswith(prefix + ".")


def classify_import(name: str) -> str:
    """One of OWN_PACKAGE / STDLIB / THIRDPARTY / FORBIDDEN / NOT_ALLOWLISTED."""
    if name == "app.ai_intel" or name.startswith("app.ai_intel."):
        return "OWN_PACKAGE"
    top_level = name.split(".", 1)[0]
    if top_level in _stdlib_top_level_names():
        return "STDLIB"
    if any(_matches_prefix(name, p) for p in FORBIDDEN_IMPORT_PREFIXES):
        return "FORBIDDEN"
    if name.startswith("app.") or name.startswith("db."):
        allowed = any(_matches_prefix(name, p) for p in ALLOWED_LOCAL_IMPORT_PREFIXES)
        return "ALLOWED" if allowed else "NOT_ALLOWLISTED"
    return "THIRDPARTY"  # e.g. anthropic, pydantic, numpy — vetted at requirements.txt


def find_boundary_violations(package_dir: str | Path) -> dict[str, list[tuple[str, str]]]:
    """Recursively scan every .py file under package_dir. Returns
    {relative_file_path: [(imported_name, reason), ...]} — empty dict if clean.
    """
    root = Path(package_dir)
    violations: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            violations.setdefault(str(path.relative_to(root)), []).append(
                (str(path), f"SYNTAX_ERROR: {exc}")
            )
            continue
        file_violations: list[tuple[str, str]] = []
        for name in sorted(_import_candidates(tree)):
            kind = classify_import(name)
            if kind == "FORBIDDEN":
                file_violations.append(
                    (name, "FORBIDDEN: execution/live-adapter/runner-mutation surface")
                )
            elif kind == "NOT_ALLOWLISTED":
                file_violations.append(
                    (name, "NOT_ALLOWLISTED: local import not in ALLOWED_LOCAL_IMPORT_PREFIXES")
                )
        if file_violations:
            violations[str(path.relative_to(root))] = file_violations
    return violations


def assert_advisory_boundary(package_dir: str | Path | None = None) -> None:
    """Raise AdvisoryBoundaryViolation if any file under package_dir (default:
    this package's own directory) imports outside the sanctioned surface.
    Callable at any time — not just from tests — as a runtime self-check."""
    if package_dir is None:
        package_dir = Path(__file__).resolve().parent
    violations = find_boundary_violations(package_dir)
    if violations:
        lines = [f"  {f}: {name} — {reason}"
                 for f, entries in violations.items() for name, reason in entries]
        raise AdvisoryBoundaryViolation(
            "Advisory-boundary violation(s) under "
            f"{package_dir}:\n" + "\n".join(lines)
        )


# ── Kill switch (design §12: halts all AI jobs within one scheduler tick) ───

def is_master_enabled() -> bool:
    """True iff the operator has switched the AI engine on. Checked at the
    top of every job/phase entry point; callers must not run when False."""
    from app.services.ai_settings import load_settings
    return bool(load_settings().get("masterEnabled", False))


# ── LLM circuit breaker (design §12.8: 3 consecutive failures → rules-only,
# manual re-enable) ──────────────────────────────────────────────────────────
#
# Persisted (not in-memory only): design states "manual re-enable" — an
# in-memory counter would silently self-heal on every process restart,
# which is not what "manual" means. Mirrors the atomic-write pattern in
# app/services/execution_orchestrator.py::_persist.

CIRCUIT_FAILURE_THRESHOLD = 3

_CIRCUIT_STORE_FILE = "ai_circuit_breaker.json"
_DEFAULT_CIRCUIT_STATE: dict[str, Any] = {
    "consecutiveFailures": 0,
    "open": False,
    "openedAt": None,
    "lastReason": None,
    "lastResultAt": None,
}
_circuit_lock = threading.RLock()


def _circuit_store_path() -> Path:
    from app.config import DATA_DIR
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / _CIRCUIT_STORE_FILE


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_circuit_state() -> dict[str, Any]:
    p = _circuit_store_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return dict(_DEFAULT_CIRCUIT_STATE)
    if not isinstance(raw, dict):
        return dict(_DEFAULT_CIRCUIT_STATE)
    state = dict(_DEFAULT_CIRCUIT_STATE)
    state.update({k: raw[k] for k in _DEFAULT_CIRCUIT_STATE if k in raw})
    return state


def _save_circuit_state(state: dict[str, Any]) -> None:
    p = _circuit_store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(p)  # atomic


def get_circuit_state() -> dict[str, Any]:
    """Current circuit-breaker state (for the /status endpoint, PR-9+)."""
    with _circuit_lock:
        return _load_circuit_state()


def is_circuit_open() -> bool:
    """True → rules-only mode; the LLM must not be called (design §12.8)."""
    return get_circuit_state()["open"]


def record_llm_result(success: bool, reason: str | None = None) -> dict[str, Any]:
    """Record one LLM call's outcome. A success resets the failure count. A
    failure increments it; on reaching CIRCUIT_FAILURE_THRESHOLD consecutive
    failures the circuit opens and stays open until reset_circuit_breaker()
    is called — no automatic re-close (design: 'manual re-enable')."""
    with _circuit_lock:
        state = _load_circuit_state()
        state["lastResultAt"] = _now_iso()
        if success:
            state["consecutiveFailures"] = 0
            state["lastReason"] = None
        else:
            state["consecutiveFailures"] = int(state["consecutiveFailures"]) + 1
            state["lastReason"] = reason
            if state["consecutiveFailures"] >= CIRCUIT_FAILURE_THRESHOLD and not state["open"]:
                state["open"] = True
                state["openedAt"] = _now_iso()
        _save_circuit_state(state)
        return dict(state)


def reset_circuit_breaker(actor: str = "OPERATOR") -> dict[str, Any]:
    """Manual re-enable (design §12.8). The only way to close an open circuit."""
    with _circuit_lock:
        state = dict(_DEFAULT_CIRCUIT_STATE)
        state["lastReason"] = f"RESET_BY:{actor}"
        _save_circuit_state(state)
        return dict(state)
