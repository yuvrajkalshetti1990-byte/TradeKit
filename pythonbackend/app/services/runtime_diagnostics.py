"""Single authority for runtime diagnostic snapshots.

SCOPE 3 — Startup validation snapshot: git SHA, config hash, strategy hash, broker
account, selected mode, runtime version. Captured once at process start; exposed via
GET /api/v1/live/diagnostics so operators can verify config parity before market open.

SCOPE 5 — Per-blocker production diagnostics: every LIVE readiness blocker maps to
exactly one (failing_layer, evidence, owner, remediation) entry. No generic warnings.

Read-only. No state mutation. No broker calls.
"""
from __future__ import annotations

import hashlib
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BACKEND = Path(__file__).resolve().parents[2]

# ── Startup snapshot ──────────────────────────────────────────────────────────

_startup_snapshot: dict[str, Any] | None = None


def _git_sha() -> str:
    try:
        import subprocess
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(_BACKEND),
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        return "UNKNOWN"


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except Exception:
        return "MISSING"


def capture_startup_snapshot() -> dict[str, Any]:
    """Capture and cache a startup diagnostic snapshot. Safe to call at any time."""
    global _startup_snapshot
    try:
        from app.services.execution_orchestrator import get_selected_mode
        selected_mode = get_selected_mode()
    except Exception:
        selected_mode = "UNKNOWN"

    try:
        from app.services.broker_registry import get_strategy_execution_zerodha_account
        acct = get_strategy_execution_zerodha_account()
        broker_account = (acct.get("clientId") or acct.get("id") or acct.get("account_id")) if acct else "NOT_CONFIGURED"
    except Exception:
        broker_account = "UNKNOWN"

    config_path = _BACKEND / "data" / "strategy_config_nifty.json"
    strategy_files = [
        _BACKEND / "app" / "strategy" / "strategy_runner.py",
        _BACKEND / "app" / "strategy" / "incremental_engine.py",
        _BACKEND / "app" / "strategy" / "entry_engine.py",
        _BACKEND / "app" / "strategy" / "signal_engine.py",
        _BACKEND / "app" / "strategy" / "regime_engine.py",
    ]
    strategy_hash_input = "".join(_file_sha256(f) for f in strategy_files)
    strategy_hash = hashlib.sha256(strategy_hash_input.encode()).hexdigest()[:12]

    try:
        import fastapi
        fastapi_version = fastapi.__version__
    except Exception:
        fastapi_version = "UNKNOWN"

    _startup_snapshot = {
        "gitSha": _git_sha(),
        "configHash": _file_sha256(config_path),
        "strategyHash": strategy_hash,
        "brokerAccount": broker_account,
        "selectedMode": selected_mode,
        "runtimeVersion": {
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "fastapi": fastapi_version,
        },
    }
    return _startup_snapshot


def get_startup_snapshot() -> dict[str, Any]:
    """Return cached snapshot (captures if not yet captured)."""
    if _startup_snapshot is None:
        return capture_startup_snapshot()
    return _startup_snapshot


def log_startup_diagnostics() -> None:
    """Emit a structured startup log with config parity facts. Call from main.py lifespan."""
    snap = capture_startup_snapshot()
    rv = snap.get("runtimeVersion") or {}
    logger.warning(
        "RUNTIME_STARTUP_DIAGNOSTICS | gitSha=%s | configHash=%s | strategyHash=%s"
        " | broker=%s | mode=%s | python=%s | fastapi=%s",
        snap.get("gitSha"),
        snap.get("configHash"),
        snap.get("strategyHash"),
        snap.get("brokerAccount"),
        snap.get("selectedMode"),
        rv.get("python"),
        rv.get("fastapi"),
    )


# ── Per-blocker diagnostic explanations (SCOPE 5) ────────────────────────────

# Exact-match blocker codes → diagnostic tuple.
_BLOCKER_EXACT: dict[str, dict[str, str]] = {
    "CAPABILITY_NOT_IMPLEMENTED": {
        "layer": "EXECUTION_ADAPTER",
        "evidence": "is_live_execution_available() returned False",
        "owner": "app/adapters/zerodha_live_adapter.py:evaluate_live_execution_capability()",
        "remediation": (
            "Configure ZERODHA in broker_registry.json with valid api_key and access_token. "
            "Verify kiteconnect is installed. Restart the backend."
        ),
    },
    "EXECUTION_NOT_ARMED": {
        "layer": "EXECUTION_ARM_STATE",
        "evidence": "is_execution_armed() returned False (data/live_execution_arm.json armed=false)",
        "owner": "app/services/live_execution_arm.py",
        "remediation": (
            "The orchestrator auto-arms when all technical prerequisites pass. "
            "Resolve brokerSession, instrumentMaster, riskConfig, staticIp, and reconciliation blockers first."
        ),
    },
    "OPERATOR_CAPABILITY_DISABLED": {
        "layer": "OPERATOR_AUTHORIZATION",
        "evidence": "is_capability_enabled() returned False (data/live_capability.json enabled=false)",
        "owner": "app/services/live_capability.py (submit boundary: live_execution_service.py:89)",
        "remediation": (
            "Operator capability is a hard gate at submit_live_order() gate 2a. "
            "The orchestrator enables it via _arm_live() when technical_ready=True. "
            "If manually disabled, the next orchestrator tick re-enables it. "
            "Do NOT enable manually — let the orchestrator manage it."
        ),
    },
    "MISSING_fillSourceOfTruth": {
        "layer": "FILL_PNL_MODULE",
        "evidence": "import app.services.live_fill_pnl failed",
        "owner": "app/services/live_fill_pnl.py",
        "remediation": "Module missing or has import error. Check pythonbackend/app/services/live_fill_pnl.py.",
    },
    "MISSING_brokerFillIngestion": {
        "layer": "ORDER_SYNC_MODULE",
        "evidence": "import app.services.live_order_sync failed",
        "owner": "app/services/live_order_sync.py",
        "remediation": "Module missing or has import error. Check pythonbackend/app/services/live_order_sync.py.",
    },
    "MISSING_duplicateGuard": {
        "layer": "DUPLICATE_GUARD",
        "evidence": "import app.adapters.live_duplicate_guard failed",
        "owner": "app/adapters/live_duplicate_guard.py",
        "remediation": "Module missing. Required for idempotent order submission.",
    },
    "MISSING_rateLimitGuard": {
        "layer": "RATE_LIMIT",
        "evidence": "import app.adapters.broker_rate_limit failed",
        "owner": "app/adapters/broker_rate_limit.py",
        "remediation": "Module missing. Required for per-broker rate limiting.",
    },
    "MISSING_riskEnforced": {
        "layer": "RISK_GATE",
        "evidence": "evaluate_runtime_risk not found in live_execution_service.py source",
        "owner": "app/services/live_execution_service.py + live_risk_enforcement.py",
        "remediation": (
            "Risk enforcement gate is not wired into the submit boundary. "
            "live_execution_service.py must call evaluate_runtime_risk at gate 4b."
        ),
    },
    "MISSING_exitPathImplemented": {
        "layer": "EXIT_PATH",
        "evidence": "ExecutionService._live_exit or execute_exit not found",
        "owner": "app/services/execution_service.py",
        "remediation": "LIVE exit path not implemented. LIVE exits cannot be submitted.",
    },
    "STRATEGY_RUNNER_DIRECT_BROKER_SEND": {
        "layer": "STRATEGY_ISOLATION",
        "evidence": "strategy_runner.py imports or calls a broker mutation path directly",
        "owner": "app/strategy/strategy_runner.py",
        "remediation": (
            "CRITICAL: StrategyRunner must not import broker mutation paths. "
            "Remove the direct call and route through ExecutionService only."
        ),
    },
    # Named-fact blockers (UNKNOWN_* / NOT_READY_* mapped to their fact keys)
    "UNKNOWN_marketDataFresh": {
        "layer": "MARKET_DATA",
        "evidence": "runner.tick_feed_status().usable is None — engine may not be running",
        "owner": "app/strategy/strategy_runner.py:tick_feed_status()",
        "remediation": "Start the engine. Verify Fyers WS connection and tick loop (FRESH < 360s in UI debug strip).",
    },
    "NOT_READY_marketDataFresh": {
        "layer": "MARKET_DATA",
        "evidence": "tick_feed_status().usable=False (FRESH > 360s or WS not connected)",
        "owner": "app/strategy/strategy_runner.py:tick_feed_status()",
        "remediation": "Market data is stale. Check Fyers WS. FRESH must be < 360s during market hours.",
    },
    "UNKNOWN_dayOpenOk": {
        "layer": "DAY_OPEN",
        "evidence": "day_open_confirmed unknown — engine may not have run since market open",
        "owner": "app/strategy/strategy_runner.py + strike_state.py",
        "remediation": "Start the engine before 09:15 IST. Day open confirms at ~09:18 via the 3-min candle.",
    },
    "NOT_READY_dayOpenOk": {
        "layer": "DAY_OPEN",
        "evidence": "Not all enabled strikes have day_open_confirmed=True",
        "owner": "app/strategy/strategy_runner.py:_update_strike_data()",
        "remediation": (
            "Wait for the 09:18 candle. If after 09:20, check CE/PE symbol validity "
            "and Fyers data availability."
        ),
    },
    "UNKNOWN_staticIpv4Ok": {
        "layer": "NETWORK_EGRESS",
        "evidence": "M2 proof missing or stale (m2_proof.load_proof() returned None)",
        "owner": "app/services/m2_proof.py",
        "remediation": (
            "Run m2_proof.ensure_fresh() or the pre-market readiness check. "
            "Egress IP proof must be refreshed before market open."
        ),
    },
    "NOT_READY_staticIpv4Ok": {
        "layer": "NETWORK_EGRESS",
        "evidence": "staticIpv4Ok=False (this server's egress IP not on Zerodha allowlist)",
        "owner": "app/services/m2_preflight.py + m2_proof.py",
        "remediation": "Update IP allowlist at kite.trade/connect/apps to include this server's egress IP.",
    },
    "UNKNOWN_tokenValid": {
        "layer": "BROKER_AUTH",
        "evidence": "tokenStatus unknown in broker registry",
        "owner": "app/services/broker_registry.py:get_strategy_execution_session_status()",
        "remediation": "Authenticate Zerodha. Complete OAuth at /auth/zerodha/auth-url.",
    },
    "NOT_READY_tokenValid": {
        "layer": "BROKER_AUTH",
        "evidence": "tokenStatus != VALID in broker registry",
        "owner": "app/services/broker_registry.py",
        "remediation": "Zerodha access token expired. Re-authenticate: GET /auth/zerodha/auth-url → complete OAuth.",
    },
    "UNKNOWN_brokerSessionReady": {
        "layer": "BROKER_SESSION",
        "evidence": "broker_capability_authority.is_broker_live_ready() returned unknown",
        "owner": "app/services/broker_capability_authority.py",
        "remediation": "Broker capability check failed. Run POST /api/v1/broker/accounts/zerodha/validate.",
    },
    "NOT_READY_brokerSessionReady": {
        "layer": "BROKER_SESSION",
        "evidence": "Kite trading APIs unauthorized (orderbook/positions returned 403)",
        "owner": "app/services/broker_capability_authority.py:evaluate_broker_capabilities()",
        "remediation": "Login OK but trading APIs are 403. Re-authenticate with a trading-capable Zerodha session.",
    },
    "UNKNOWN_riskLimitsConfigured": {
        "layer": "RISK_CONFIG",
        "evidence": "get_risk_config() errored or riskLimitsConfigured=None",
        "owner": "app/services/live_risk_config.py:get_risk_config()",
        "remediation": "Set all four risk limits via Settings → Risk Config or PUT /api/v1/live/risk-config.",
    },
    "NOT_READY_riskLimitsConfigured": {
        "layer": "RISK_CONFIG",
        "evidence": "riskLimitsConfigured=False — one or more limits are zero/missing",
        "owner": "app/services/live_risk_config.py",
        "remediation": (
            "Set all four values (dailyMtmLimit, dailyLossLimit, maxLotsPerOrder, maxOpenLiveOrders) "
            "to non-zero via PUT /api/v1/live/risk-config."
        ),
    },
}

# Prefix-matched blocker codes (checked if no exact match).
_BLOCKER_PREFIX: list[tuple[str, dict[str, str]]] = [
    ("KILL_SWITCH:", {
        "layer": "KILL_SWITCH",
        "evidence": "assert_broker_mutation_allowed() raised KillSwitchBlocked",
        "owner": "app/adapters/live_kill_switch.py",
        "remediation": (
            "Kill switch is engaged. The orchestrator auto-disengages when LIVE is selected "
            "and all technical prerequisites are healthy. Check orchestrator logs for stand-down reasons."
        ),
    }),
    # DB_ACTIVE_ORDERS is no longer emitted as a blocker: a clean-active order is known,
    # not ambiguous, exposure and does not gate a new submit. Kept as a mapping so any
    # historical blocker string still resolves to a readable diagnosis.
    ("DB_ACTIVE_ORDERS:", {
        "layer": "RECONCILIATION",
        "evidence": "scan_in_flight_live_orders() found active live_orders rows "
                    "(historical — no longer emitted as a blocker)",
        "owner": "app/services/live_lifecycle_runtime.py:scan_in_flight_live_orders()",
        "remediation": (
            "Unsettled LIVE orders exist in DB. These no longer block new entries — only "
            "UNKNOWN (DB_UNKNOWN_ORDERS) and reconciliation-required (DB_RECON_REQUIRED) do. "
            "If you are seeing this string, it came from a stored verdict predating that change."
        ),
    }),
    ("DB_UNKNOWN_ORDERS:", {
        "layer": "RECONCILIATION",
        "evidence": "scan_in_flight_live_orders() found UNKNOWN status live_orders rows",
        "owner": "app/services/live_lifecycle_runtime.py:scan_in_flight_live_orders()",
        "remediation": (
            "UNKNOWN orders need manual reconciliation. Check broker order history "
            "and run scripts/live_reconcile.py."
        ),
    }),
    ("DB_RECON_REQUIRED:", {
        "layer": "RECONCILIATION",
        "evidence": "scan_in_flight_live_orders() found RECONCILIATION_REQUIRED rows",
        "owner": "app/services/live_lifecycle_runtime.py + db/live_models.py",
        "remediation": "Resolve RECONCILIATION_REQUIRED orders via scripts/live_reconcile.py before re-enabling LIVE.",
    }),
    ("SUBMIT_GATE:", {
        "layer": "IN_FLIGHT_GATE",
        "evidence": "is_new_live_submit_blocked() returned blocked=True",
        "owner": "app/services/live_lifecycle_runtime.py:is_new_live_submit_blocked()",
        "remediation": "Another order is in-flight. Wait for current order to complete or reconcile.",
    }),
    ("DUPLICATE:", {
        "layer": "DUPLICATE_GUARD",
        "evidence": "assert_no_duplicate_live_order() raised DuplicateLiveOrder",
        "owner": "app/adapters/live_duplicate_guard.py",
        "remediation": "A duplicate order was detected for this correlation_id + symbol. Wait for the prior order to settle.",
    }),
]


def explain_blockers(blockers: list[str]) -> list[dict[str, str]]:
    """Map each blocker code to (layer, evidence, owner, remediation). No generic warnings."""
    explained: list[dict[str, str]] = []
    for b in blockers:
        entry = _BLOCKER_EXACT.get(b)
        if entry is None:
            for prefix, pfx_entry in _BLOCKER_PREFIX:
                if b.startswith(prefix):
                    entry = {**pfx_entry, "evidence": f"{pfx_entry['evidence']} (code={b})"}
                    break
        if entry is None:
            entry = {
                "layer": "UNKNOWN",
                "evidence": f"Blocker code: {b}",
                "owner": "app/services/live_readiness.py",
                "remediation": f"Investigate blocker '{b}' in the readiness evaluation chain.",
            }
        explained.append({"blocker": b, **entry})
    return explained
