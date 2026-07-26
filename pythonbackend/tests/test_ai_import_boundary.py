"""PR-3 (M0) tests — the advisory-boundary import guard.

Proves (design §2.1, §10-R10, §12 safety invariants):
  - the REAL app/ai_intel/ package, as it exists in this repo, is currently
    clean (no forbidden or unlisted import);
  - every named forbidden prefix (execution services, live_* services, the
    entire adapters package, and the runner/execution mutation modules in
    app.strategy) is individually caught, however it is spelled
    (`import x.y.z`, `from x.y import z`, `from x.y.z import w`);
  - every named allowed prefix is NOT flagged;
  - stdlib and third-party imports are never flagged;
  - relative imports within the package are never flagged;
  - the literal AC: planting a forbidden import in a scratch file under the
    REAL app/ai_intel/ directory fails the check; removing it passes again.
"""
from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from app.ai_intel.safety import (
    AdvisoryBoundaryViolation,
    ALLOWED_LOCAL_IMPORT_PREFIXES,
    FORBIDDEN_IMPORT_PREFIXES,
    assert_advisory_boundary,
    classify_import,
    find_boundary_violations,
)


# ── Real package scan ────────────────────────────────────────────────────────

def test_real_ai_intel_package_is_currently_clean():
    """The actual checked-in app/ai_intel/ package must have zero violations
    right now — this is the AC 'zero imports from execution modules' from the
    execution plan, verified against the real source tree, not a fixture."""
    assert_advisory_boundary()  # no raise


def test_real_package_scan_returns_empty_violation_dict():
    import app.ai_intel as pkg
    assert find_boundary_violations(Path(pkg.__file__).parent) == {}


# ── classify_import: forbidden prefixes, every spelling ─────────────────────

@pytest.mark.parametrize("name", [
    "app.services.execution_service",
    "app.services.execution_service.submit_order",
    "app.services.execution_orchestrator",
    "app.services.execution_consistency_validator",
    "app.services.execution_state",
    "app.services.execution_truth_recovery",
    "app.services.live_order_poller",
    "app.services.live_lifecycle_runtime",
    "app.services.live_execution_service",
    "app.services.live_risk_enforcement",
    "app.adapters",
    "app.adapters.fyers_adapter",
    "app.adapters.paper_adapter",
    "app.adapters.zerodha_live_adapter",
    "app.adapters.contracts",
    "app.strategy.strategy_runner",
    "app.strategy.entry_engine",
    "app.strategy.exit_engine",
    "app.strategy.tick_processor",
    "app.strategy.market_open_entry_service",
    "app.strategy.mtm_supervisor",
])
def test_forbidden_prefixes_classified_forbidden(name):
    assert classify_import(name) == "FORBIDDEN"


def test_data_engine_fetch_functions_remain_blocked_but_pure_formula_is_allowed():
    """PR-5 correction: the whole data_engine module is NOT forbidden (that
    would have blocked the pure, Pine-parity-critical align_and_build_straddle
    formula, forcing a reimplementation this codebase's own rules prohibit).
    Only that one exact symbol is allowlisted — everything else in the module,
    including the async fetch functions that call broker adapters and write
    the candles table, stays default-denied."""
    assert classify_import("app.strategy.data_engine.align_and_build_straddle") == "ALLOWED"
    assert classify_import("app.strategy.data_engine.build_fyers_symbol") == "ALLOWED"
    assert classify_import("app.strategy.data_engine.fetch_strike_candles") == "NOT_ALLOWLISTED"
    assert classify_import("app.strategy.data_engine.fetch_all_strikes") == "NOT_ALLOWLISTED"
    assert classify_import("app.strategy.data_engine") == "NOT_ALLOWLISTED"


# ── classify_import: allowed prefixes ────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "db.ai_models",
    "db.models",
    "db.manual_models",
    "app.models.fyers_model",
    "app.models.market_model",
    "app.models.market_session",
    "app.models.indicator_model",
    "app.strategy.regime_engine",
    "app.strategy.indicators",
    "app.strategy.types",
    "app.strategy.constants",
    "app.strategy.config",
    "app.routes.auto_strike_routes",
    "app.services.strike_selection_master",
    "app.services.ai_settings",
])
def test_allowed_prefixes_classified_allowed(name):
    assert classify_import(name) == "ALLOWED"


def test_own_package_always_allowed():
    assert classify_import("app.ai_intel") == "OWN_PACKAGE"
    assert classify_import("app.ai_intel.safety") == "OWN_PACKAGE"
    assert classify_import("app.ai_intel.features.chain_features") == "OWN_PACKAGE"


# ── classify_import: default-deny for anything NOT explicitly allowed ────────

@pytest.mark.parametrize("name", [
    "app.strategy.strategy_runner_helpers",  # NOT the same as the forbidden name
    "app.services.some_future_service",
    "app.routes.strategy_routes",
    "db.live_models",
    "app.models.zerodha_model",
])
def test_unlisted_local_imports_default_deny(name):
    """Anything under app./db. that isn't explicitly allowlisted is refused —
    the risk mitigation this test encodes: 'boundary list too narrow -> test
    scans recursively and asserts against an allowlist'."""
    assert classify_import(name) == "NOT_ALLOWLISTED"


# ── classify_import: stdlib / third-party always pass ────────────────────────

@pytest.mark.parametrize("name", [
    "json", "asyncio", "datetime", "pathlib", "typing", "dataclasses",
    "sqlite3", "hashlib", "re", "logging",
])
def test_stdlib_always_allowed(name):
    assert classify_import(name) == "STDLIB"


@pytest.mark.parametrize("name", [
    "anthropic", "pydantic", "numpy", "pandas", "fastapi", "aiosqlite",
])
def test_third_party_always_allowed(name):
    assert classify_import(name) == "THIRDPARTY"


# ── find_boundary_violations: synthetic fixture package ──────────────────────

@pytest.fixture()
def scratch_package(tmp_path: Path) -> Path:
    pkg = tmp_path / "fake_ai_intel"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    return pkg


def test_clean_synthetic_package_has_no_violations(scratch_package):
    (scratch_package / "mod.py").write_text(dedent("""
        import json
        from app.models import fyers_model
        from db.ai_models import insert_prediction
        from . import __init__ as _self  # relative import, always fine
    """))
    assert find_boundary_violations(scratch_package) == {}


def test_forbidden_import_statement_is_caught(scratch_package):
    (scratch_package / "bad.py").write_text(
        "from app.services import execution_service\n"
    )
    violations = find_boundary_violations(scratch_package)
    assert "bad.py" in violations
    names = [n for n, _ in violations["bad.py"]]
    assert any("execution_service" in n for n in names)


def test_forbidden_dotted_import_is_caught(scratch_package):
    (scratch_package / "bad2.py").write_text(
        "import app.adapters.fyers_adapter\n"
    )
    violations = find_boundary_violations(scratch_package)
    assert "bad2.py" in violations


def test_forbidden_from_import_of_submodule_via_package_is_caught(scratch_package):
    """`from app.services import live_order_poller` — Y is a submodule of X,
    not a symbol inside X's __init__; must resolve to app.services.live_order_poller."""
    (scratch_package / "bad3.py").write_text(
        "from app.services import live_order_poller\n"
    )
    violations = find_boundary_violations(scratch_package)
    assert "bad3.py" in violations


def test_not_allowlisted_local_import_is_caught(scratch_package):
    (scratch_package / "bad4.py").write_text(
        "from app.strategy import strategy_runner_helpers\n"  # not real, not allowed
    )
    violations = find_boundary_violations(scratch_package)
    assert "bad4.py" in violations


def test_removing_the_forbidden_import_clears_the_violation(scratch_package):
    bad = scratch_package / "flip.py"
    bad.write_text("from app.services import execution_service\n")
    assert find_boundary_violations(scratch_package) != {}
    bad.write_text("import json\n")
    assert find_boundary_violations(scratch_package) == {}


def test_syntax_error_file_reported_not_silently_skipped(scratch_package):
    (scratch_package / "broken.py").write_text("def f(:\n")
    violations = find_boundary_violations(scratch_package)
    assert "broken.py" in violations


# ── The literal AC, against the REAL package directory ───────────────────────

@pytest.fixture()
def scratch_file_in_real_ai_intel():
    import app.ai_intel as pkg
    path = Path(pkg.__file__).parent / "_scratch_boundary_probe.py"
    assert not path.exists(), "stray scratch file from a prior failed run"
    yield path
    path.unlink(missing_ok=True)  # guaranteed cleanup even if an assertion fails


def test_ac_planting_forbidden_import_fails_removing_it_passes(scratch_file_in_real_ai_intel):
    path = scratch_file_in_real_ai_intel

    path.write_text("from app.services import execution_service\n")
    with pytest.raises(AdvisoryBoundaryViolation):
        assert_advisory_boundary()

    path.unlink()
    assert_advisory_boundary()  # no raise — clean again


def test_ac_variant_with_adapters_import(scratch_file_in_real_ai_intel):
    path = scratch_file_in_real_ai_intel

    path.write_text("import app.adapters.zerodha_live_adapter\n")
    with pytest.raises(AdvisoryBoundaryViolation):
        assert_advisory_boundary()

    path.unlink()
    assert_advisory_boundary()


def test_ac_variant_with_strategy_runner_import(scratch_file_in_real_ai_intel):
    path = scratch_file_in_real_ai_intel

    path.write_text("from app.strategy import strategy_runner\n")
    with pytest.raises(AdvisoryBoundaryViolation):
        assert_advisory_boundary()

    path.unlink()
    assert_advisory_boundary()


def test_allowed_import_in_real_package_does_not_raise(scratch_file_in_real_ai_intel):
    """A conscious, allowlisted addition must NOT trip the guard — proves the
    check isn't simply refusing everything."""
    path = scratch_file_in_real_ai_intel
    path.write_text("from app.models import fyers_model\nfrom db.ai_models import insert_prediction\n")
    assert_advisory_boundary()  # no raise


# ── Completeness sanity: no accidental overlap between the two lists ────────

def test_forbidden_and_allowed_prefixes_do_not_overlap():
    for f in FORBIDDEN_IMPORT_PREFIXES:
        for a in ALLOWED_LOCAL_IMPORT_PREFIXES:
            assert not (f == a or f.startswith(a + ".") or a.startswith(f + ".")), (
                f"forbidden prefix {f!r} overlaps allowed prefix {a!r}"
            )
