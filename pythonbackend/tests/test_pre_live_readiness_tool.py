"""pre_live_readiness.py is a DEPLOYMENT CERTIFICATION tool, never runtime.

These tests lock the separation the operational gate depends on:
  * no app code (main.py above all) imports it — startup can never fail because of it;
  * the --ci KEY=VALUE contract consumed by deploy/deploy.sh stays stable;
  * exit code 0/1 stays the contract in every output mode.

Offline: no broker call, no HTTP, no DB mutation (the script opens SQLite mode=ro).
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

import pytest

_BACKEND = pathlib.Path(__file__).resolve().parents[1]          # pythonbackend/
_REPO_ROOT = _BACKEND.parent                                     # repo root
_SCRIPT = _BACKEND / "scripts" / "pre_live_readiness.py"

# Keys deploy/deploy.sh greps for. Order is part of the contract.
_CI_KEYS = ["PRE_LIVE_READINESS", "RUNTIME", "SCHEMA", "MIGRATION",
            "RECONCILIATION", "BROKER", "OVERALL"]


def test_script_exists_at_operational_location():
    """It ships with the repo, so deployment never needs a manual scp."""
    assert _SCRIPT.is_file(), f"missing operational script at {_SCRIPT}"


def test_no_app_code_imports_the_tool():
    """The trading application must not depend on the certification tool.

    Scans real app code (main.py + app/ + db/) — not tests, not scripts, not docs.
    """
    targets = [_BACKEND / "main.py", _BACKEND / "app", _BACKEND / "db"]
    pattern = re.compile(r"^\s*(?:from|import)\s+\S*pre_live_readiness", re.MULTILINE)
    offenders: list[str] = []
    for target in targets:
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for f in files:
            if pattern.search(f.read_text(encoding="utf-8", errors="ignore")):
                offenders.append(str(f.relative_to(_BACKEND)))
    assert not offenders, f"app code imports the certification tool: {offenders}"


def test_main_py_does_not_reference_the_tool_at_all():
    """Belt and braces for the single most important file: main.py."""
    assert "pre_live_readiness" not in (_BACKEND / "main.py").read_text(encoding="utf-8")


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    # --no-http keeps it fully offline: no probe against a running backend.
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--no-http", *args],
        cwd=str(_BACKEND), capture_output=True, text=True, timeout=120,
    )


def test_ci_mode_emits_stable_key_value_contract():
    r = _run("--ci")
    lines = [ln for ln in r.stdout.splitlines() if "=" in ln]
    emitted = [ln.split("=", 1)[0] for ln in lines if not ln.startswith("REASON=")]
    assert emitted == _CI_KEYS, f"--ci contract drifted: {emitted}\nstdout:\n{r.stdout}"
    for ln in lines:
        key, _, value = ln.partition("=")
        if key == "REASON":
            continue
        assert value in ("PASS", "FAIL", "UNKNOWN"), f"bad status {ln!r}"


def test_ci_exit_code_matches_overall_verdict():
    """Exit code is what deploy.sh gates on — it must track OVERALL exactly."""
    r = _run("--ci")
    overall = next(ln.split("=", 1)[1] for ln in r.stdout.splitlines()
                   if ln.startswith("OVERALL="))
    expected = 0 if overall == "PASS" else 1
    assert r.returncode == expected, f"OVERALL={overall} but exit={r.returncode}"


def test_ci_and_human_modes_agree_on_the_verdict():
    """--ci never re-derives a verdict; it renders the same run() result."""
    ci, human = _run("--ci"), _run()
    assert ci.returncode == human.returncode
    overall = next(ln.split("=", 1)[1] for ln in ci.stdout.splitlines()
                   if ln.startswith("OVERALL="))
    assert overall in human.stdout


def test_ci_and_json_are_mutually_exclusive():
    r = _run("--ci", "--json")
    assert r.returncode == 2, "argparse should reject --ci with --json"


def test_tool_never_writes_to_the_database():
    """Guard the read-only guarantee: no write SQL, and SQLite opened mode=ro."""
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "?mode=ro" in src, "SQLite must be opened read-only"
    body = src.split('"""', 2)[-1]  # skip the module docstring
    for verb in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "ALTER "):
        assert verb not in body.upper(), f"write verb {verb.strip()!r} in a read-only tool"


def test_deploy_pipeline_ships_and_invokes_the_tool():
    """The gate is only real if deploy.sh actually runs it and checks the exit code."""
    deploy_sh = _REPO_ROOT / "deploy" / "deploy.sh"
    if not deploy_sh.is_file():
        pytest.skip("deploy/deploy.sh not present in this checkout")
    text = deploy_sh.read_text(encoding="utf-8")
    assert "scripts/pre_live_readiness.py" in text
    assert "readiness_rc" in text, "deploy.sh must capture and gate on the exit code"
    assert "deployment_logs" in text or "LOG_DIR" in text
