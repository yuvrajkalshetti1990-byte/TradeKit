"""Phase 1E — token-source consistency source-level pins (audit P1-1).

(Phase 1D shipped this file as a divergence pin; Phase 1E implemented the
unification, so these now pin the UNIFIED state.)

Behavioral tests live in tests/test_live6b_manual_submit.py §15 (registry
match gate, mismatch fail-closed, tag presence). These are cheap source-level
pins that fail loudly if the unification regresses.

No broker calls. Source reads only.
"""

from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]


def test_cli_defaults_to_registry_creds():
    src = (_BACKEND / "scripts" / "live6b_manual_submit.py").read_text()
    assert "get_strategy_execution_zerodha_account" in src, (
        "CLI no longer loads creds from the registry strategyExecution "
        "account — Phase 1E unification regressed."
    )
    assert "use_env_creds" in src, (
        "Explicit --use-env-creds override path removed — env usage must "
        "stay explicit, never silent."
    )


def test_adapter_enforces_token_source_gate():
    src = (_BACKEND / "app" / "adapters" / "zerodha_live_adapter.py").read_text()
    assert "MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH" in src
    assert "MANUAL_SUBMIT_NO_REGISTRY_EXECUTION_ACCOUNT" in src
    assert "get_strategy_execution_zerodha_account" in src, (
        "Adapter-level registry match gate removed — CLI-side checks alone "
        "can be bypassed."
    )


def test_quote_fallback_still_uses_registry_creds_pin():
    # Pin: option_ltp quote fallback uses the registry-backed credential
    # helper (LIVE-6B-P1D fix) — not module-level token state.
    src = (_BACKEND / "app" / "services" / "option_ltp.py").read_text()
    assert "get_zerodha_instrument_refresh_creds" in src, (
        "Quote fallback no longer uses registry-backed creds — regression "
        "of the LIVE-6B-P1D fix."
    )


def test_real_submit_payload_carries_tag():
    src = (_BACKEND / "app" / "adapters" / "zerodha_live_adapter.py").read_text()
    assert 'kite_tag = f"LIVE6B{live_order_id[:8]}"' in src, (
        "Kite tag derivation changed/removed from the real submit path."
    )
