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


# ── kill-switch probe ────────────────────────────────────────────────────────
# The switch is app.adapters.live_kill_switch._engaged: a module-level, in-process,
# NEVER-persisted variable. Only the running backend can answer for it, so the probe
# is an HTTP read of /api/v1/live/readiness — whose flags sit inside the
# {"status": ..., "data": {...}} envelope, not at the top level.

def _load_tool_module():
    """Import the script by path (it lives outside any package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_plr_tool", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _FakeResp:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture()
def tool():
    return _load_tool_module()


def _probe_with(tool, payload: dict, monkeypatch) -> tuple[str, str | None]:
    import json as _json
    import urllib.request
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda *a, **k: _FakeResp(_json.dumps(payload).encode()),
    )
    return tool._probe_kill_switch("http://127.0.0.1:8000", 1.0)


def test_kill_switch_read_from_enveloped_response(tool, monkeypatch):
    """The real shape: flags inside data{}. This is what used to return UNKNOWN."""
    state, note = _probe_with(tool, {
        "status": "success",
        "data": {"killSwitchEngaged": False, "killSwitchReason": "ALLOWED"},
    }, monkeypatch)
    assert state == "DISENGAGED"
    assert note == "ALLOWED"


def test_kill_switch_engaged_is_reported(tool, monkeypatch):
    state, note = _probe_with(tool, {
        "status": "success",
        "data": {"killSwitchEngaged": True,
                 "killSwitchReason": "KILL_SWITCH_NOT_DISENGAGED"},
    }, monkeypatch)
    assert state == "ENGAGED"
    assert note == "KILL_SWITCH_NOT_DISENGAGED"


def test_kill_switch_falls_back_to_top_level(tool, monkeypatch):
    """Defensive: an un-enveloped response must still resolve."""
    state, _ = _probe_with(tool, {"killSwitchEngaged": False}, monkeypatch)
    assert state == "DISENGAGED"


def test_kill_switch_unknown_when_flag_genuinely_absent(tool, monkeypatch):
    state, note = _probe_with(tool, {"status": "success", "data": {"liveReady": True}},
                              monkeypatch)
    assert state == "UNKNOWN"
    assert "absent" in (note or "")


def test_kill_switch_unknown_when_backend_unreachable(tool, monkeypatch):
    """No offline substitute exists — it must stay UNKNOWN, never assume."""
    import urllib.request

    def _boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    state, note = tool._probe_kill_switch("http://127.0.0.1:9", 0.5)
    assert state == "UNKNOWN"
    assert "unreachable" in (note or "")


def test_kill_switch_never_imported_in_process(tool):
    """Importing live_kill_switch here would read a fresh default-safe True and
    misreport the running backend. The tool must not do it."""
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "import live_kill_switch" not in src
    assert "live_kill_switch import" not in src


def test_kill_switch_stays_non_gating(tool):
    """This fix must not change the readiness gate: kill switch is INFO only."""
    src = _SCRIPT.read_text(encoding="utf-8")
    # kill_switch must never feed `overall` / `reasons` in check_broker.
    broker_fn = src.split("def check_broker(", 1)[1].split("\ndef ", 1)[0]
    for line in broker_fn.splitlines():
        if "kill_switch" in line:
            assert "overall" not in line and "reasons.append" not in line, \
                f"kill switch became gating: {line.strip()!r}"


def test_deploy_pipeline_ships_and_invokes_the_tool():
    """The gate is only real if deploy.sh actually runs it and checks the exit code."""
    deploy_sh = _REPO_ROOT / "deploy" / "deploy.sh"
    if not deploy_sh.is_file():
        pytest.skip("deploy/deploy.sh not present in this checkout")
    text = deploy_sh.read_text(encoding="utf-8")
    assert "scripts/pre_live_readiness.py" in text
    assert "readiness_rc" in text, "deploy.sh must capture and gate on the exit code"
    assert "deployment_logs" in text or "LOG_DIR" in text
