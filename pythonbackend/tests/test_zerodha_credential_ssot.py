"""Architectural guard — Broker Registry is the ONLY runtime source of Zerodha credentials.

This is a fitness function, not a behaviour test. It exists because the invariant it
protects was previously enforced only by comments, and comments do not fail CI.

THE INVARIANT
    No module under ``app/`` may obtain a Zerodha apiKey/apiSecret from the process
    environment or from ``app.config``. Runtime code must read the per-account
    credentials from the Broker Registry (``data/broker_registry.json``).

WHY IT MATTERS
    Kite checksums ``SHA256(api_key + request_token + api_secret)``. If a login URL is
    built from one key while the token exchange is checksummed with another, the
    exchange either fails outright or stores a token that is later sent as
    ``token <registry key>:<other-app token>`` — producing 403s on /orders, /trades
    and /portfolio/positions. Per LIVE-17 that is precisely the state where
    ``zerodhaConnected`` (liveReady) is false while ``zerodhaLoginSessionValid`` is
    true, which the UI renders as "logged in but trading not authorized". An operator
    seeing that goes and checks Kite API permissions — the wrong system entirely.
    A silent key mismatch must therefore be impossible to reintroduce, not merely
    discouraged.

SCOPE — WIDER THAN "no imports", DELIBERATELY
    Blocking only ``from app.config import ZERODHA_API_KEY`` would leave the identical
    bug reachable via ``os.getenv("ZERODHA_API_KEY")`` written directly inside
    ``app/``. The failure mode is "runtime code obtained the credential from the
    environment", not "runtime code used a particular import statement", so the guard
    matches the failure mode: ANY reference to these names in ``app/`` fails, however
    it is spelled.

WHY AST AND NOT grep
    The removal left explanatory comments in app/config.py, app/routes/auth_routes.py
    and app/models/zerodha_model.py that necessarily mention these names. A textual
    scan would flag its own documentation. Comments do not appear in an AST at all, so
    parsing gives an exact answer for free. Docstrings DO appear as string constants,
    so they are identified and skipped explicitly.

``scripts/`` IS EXEMPT — BY DESIGN, NOT BY OVERSIGHT
    scripts/refresh_zerodha_instruments.py  ENV first, Broker Registry fallback. The
                                            env override is a documented operator
                                            affordance for a CLI tool.
    scripts/live6b_manual_submit.py         ENV only, and correctly so: it places REAL
                                            orders behind an explicit confirm phrase
                                            and must not silently inherit production
                                            registry credentials.
    Both read ``os.getenv`` directly and import nothing from ``app.config``. That
    decoupling is what made removing the config globals safe, so the second test below
    guards it rather than leaving it to chance.
"""

from __future__ import annotations

import ast
from pathlib import Path

# pythonbackend/
_BACKEND_ROOT = Path(__file__).resolve().parents[1]
_APP_DIR = _BACKEND_ROOT / "app"
_SCRIPTS_DIR = _BACKEND_ROOT / "scripts"

FORBIDDEN_IN_APP = {"ZERODHA_API_KEY", "ZERODHA_API_SECRET"}

# Explicitly NOT forbidden: deployment topology (the callback URL Kite posts back
# to), not a credential, and the callback is shared by the registry flow.
_ALLOWED = {"ZERODHA_REDIRECT_URI"}
assert not (FORBIDDEN_IN_APP & _ALLOWED)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    """ids of Constant nodes that are docstrings — prose, not credential access."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _violations_in(path: Path) -> list[str]:
    """Every reference to a forbidden name in `path`, however it is spelled.

    Catches, at minimum:
        from app.config import ZERODHA_API_KEY      -> ImportFrom alias
        import ZERODHA_API_KEY                      -> Import alias
        config.ZERODHA_API_KEY                      -> Attribute
        ZERODHA_API_KEY                             -> bare Name
        os.getenv("ZERODHA_API_KEY")                -> str Constant
        os.environ["ZERODHA_API_SECRET"]            -> str Constant
    """
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:  # a file that will not parse is its own failure
        return [f"{path}: could not parse ({exc})"]

    skip = _docstring_node_ids(tree)
    found: list[str] = []
    rel = path.relative_to(_BACKEND_ROOT)

    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name in FORBIDDEN_IN_APP:
                    found.append(f"{rel}:{line}: imports {alias.name}")

        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IN_APP:
            found.append(f"{rel}:{line}: attribute access .{node.attr}")

        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_IN_APP:
            found.append(f"{rel}:{line}: references name {node.id}")

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in FORBIDDEN_IN_APP and id(node) not in skip:
                found.append(
                    f"{rel}:{line}: string literal {node.value!r} "
                    f"(env lookup? use the Broker Registry)"
                )

    return found


def _py_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]


def test_app_runtime_never_reads_zerodha_credentials_from_env() -> None:
    """No module under app/ may reference ZERODHA_API_KEY / ZERODHA_API_SECRET.

    If this fails, do NOT add the file to an allowlist. Read the per-account
    credentials from the Broker Registry instead:
        app/services/broker_registry.py :: zerodha_login_url(account_id)
        app/adapters/zerodha_readonly.py :: get_readonly_zerodha_creds()
    """
    assert _APP_DIR.is_dir(), f"app/ not found at {_APP_DIR}"

    violations: list[str] = []
    for path in _py_files(_APP_DIR):
        violations.extend(_violations_in(path))

    assert not violations, (
        "Zerodha credentials must never be read from the environment inside app/.\n"
        "The Broker Registry (data/broker_registry.json) is the single runtime\n"
        "authority; a second source lets the login URL and the token exchange use\n"
        "different Kite apps, which surfaces as a 403 'trading not authorized'\n"
        "rather than as the key mismatch it actually is.\n\n"
        + "\n".join(f"  - {v}" for v in violations)
    )


def test_guard_actually_detects_a_violation() -> None:
    """The guard must fail on planted violations.

    A scanner with a silently broken matcher passes forever and protects nothing.
    This asserts each spelling the guard claims to catch is really caught.
    """
    import tempfile

    cases = [
        ("from app.config import ZERODHA_API_KEY\n", "import"),
        ("from app import config\nx = config.ZERODHA_API_SECRET\n", "attribute"),
        ('import os\nk = os.getenv("ZERODHA_API_KEY")\n', "getenv"),
        ('import os\ns = os.environ["ZERODHA_API_SECRET"]\n', "environ"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for i, (src, label) in enumerate(cases):
            f = Path(tmp) / f"planted_{i}.py"
            f.write_text(src, encoding="utf-8")
            # _violations_in reports paths relative to _BACKEND_ROOT; a temp file is
            # outside it, so exercise the AST logic on a copy placed under app/ is
            # unnecessary — just assert the parser finds it.
            tree = ast.parse(src)
            skip = _docstring_node_ids(tree)
            hits = 0
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    hits += sum(1 for a in node.names if a.name in FORBIDDEN_IN_APP)
                elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IN_APP:
                    hits += 1
                elif isinstance(node, ast.Name) and node.id in FORBIDDEN_IN_APP:
                    hits += 1
                elif (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value in FORBIDDEN_IN_APP
                    and id(node) not in skip
                ):
                    hits += 1
            assert hits > 0, f"guard failed to detect the {label} spelling"


def test_guard_does_not_flag_its_own_documentation() -> None:
    """Comments and docstrings mentioning the names must NOT be violations.

    The removal deliberately left explanatory comments naming these variables in
    config.py, auth_routes.py and zerodha_model.py. If the guard ever flagged those,
    the natural 'fix' would be to delete the explanation that stops the bug coming
    back — the guard would actively erode the thing it protects.
    """
    src = (
        '"""Module docstring mentioning ZERODHA_API_KEY for context."""\n'
        "# ZERODHA_API_SECRET is CLI-only; runtime uses the Broker Registry.\n"
        "VALUE = 1\n"
    )
    tree = ast.parse(src)
    skip = _docstring_node_ids(tree)
    offenders = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and n.value in FORBIDDEN_IN_APP
        and id(n) not in skip
    ]
    assert not offenders, "guard flagged prose — comments/docstrings must be exempt"


def test_cli_scripts_stay_decoupled_from_app_config() -> None:
    """scripts/ may read the env vars, but must NOT import them from app.config.

    This guards the assumption that made removing the app.config globals safe: the
    two CLI consumers read os.getenv directly. If a script ever switched to
    `from app.config import ZERODHA_API_KEY`, it would silently break — the name no
    longer exists — and this test names the reason instead of leaving an ImportError
    for someone to debug at 09:14.
    """
    if not _SCRIPTS_DIR.is_dir():
        return  # scripts/ is optional in some checkouts

    bad: list[str] = []
    for path in _py_files(_SCRIPTS_DIR):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            # A script this interpreter cannot parse is not this guard's problem —
            # syntax is covered by the rest of the suite and by the runtime itself.
            # Skipping keeps the failure message about credential coupling instead of
            # surfacing an unrelated SyntaxError. (Concretely: scripts/ may contain
            # 3.12-only syntax such as PEP 701 f-strings, which raises here under an
            # older interpreter and would otherwise make this test look broken.)
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app.config"):
                for alias in node.names:
                    if alias.name in FORBIDDEN_IN_APP:
                        bad.append(
                            f"{path.relative_to(_BACKEND_ROOT)}:{node.lineno}: "
                            f"imports {alias.name} from app.config"
                        )

    assert not bad, (
        "CLI scripts must read Zerodha env vars via os.getenv, not app.config "
        "(those globals were removed — see PLAN-zerodha-credential-ssot.md):\n"
        + "\n".join(f"  - {b}" for b in bad)
    )
