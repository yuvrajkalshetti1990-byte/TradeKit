#!/usr/bin/env python3
"""Architecture audit tool — dependency graph, cycles, layering, ownership.

Phase 0 of the architecture modernization program (see ARCHITECTURE.md Part II).
Run from ``pythonbackend/``:

    python3 tools/arch_audit.py                  # human-readable report
    python3 tools/arch_audit.py --check          # exit 1 on NEW violations vs baseline
    python3 tools/arch_audit.py --write-baseline # regenerate tools/arch_baseline.json

``--check`` is the regression gate every refactor phase must pass: it fails only
on violations NOT present in the grandfathered baseline, so existing debt does
not block CI while new debt cannot enter silently.

This tool is read-only and is NOT part of the runtime (never import it from app
code — see CLAUDE.md loose-script rule).
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
SCAN_PACKAGES = ("app", "db", "parity")
BASELINE_PATH = Path(__file__).resolve().parent / "arch_baseline.json"

# ── Layering contract (ARCHITECTURE.md §13 — Dependency Rules) ──────────────
# Key = source layer, value = layers it MAY import from. Layers are the
# second path segment for app.* (app.routes.x -> "routes"), else the top
# package (db, parity), plus "main".
ALLOWED: dict[str, set[str]] = {
    "main":        {"routes", "services", "models", "middleware", "config", "db", "adapters"},
    "routes":      {"services", "strategy", "models", "adapters", "db", "replay",
                    "config", "middleware", "ai_analysis", "runtime"},
    "services":    {"adapters", "strategy", "models", "db", "config", "runtime"},
    "adapters":    {"models", "db", "config", "runtime", "services", "strategy"},
    "strategy":    {"models", "db", "config", "adapters", "services", "runtime"},
    "replay":      {"strategy", "models", "adapters", "db", "config", "parity", "routes", "runtime"},
    "models":      {"config", "db", "services", "strategy", "adapters", "routes"},
    "middleware":  {"config"},
    "ai_analysis": {"models", "config", "db"},
    "runtime":     {"config", "db"},   # future RuntimeContext layer (Phase 3) — must stay a leaf
    "db":          set(),
    "parity":      {"strategy", "models", "config"},
    "config":      set(),
}
# NOTE: several ALLOWED entries above (services->strategy, adapters->services,
# strategy->services, models->services/strategy/adapters/routes) are
# GRANDFATHERED debt kept allowed so --check reflects only NEW regressions on
# top of them; the target-state matrix in ARCHITECTURE.md §13 is stricter.
# Edges outside ALLOWED are hard violations even if they existed before.


def module_layer(mod: str) -> str:
    parts = mod.split(".")
    if mod == "main":
        return "main"
    if parts[0] in ("db", "parity"):
        return parts[0]
    if parts[0] == "app":
        if len(parts) == 2 and parts[1] == "config":
            return "config"
        return parts[1] if len(parts) > 1 else "app"
    return parts[0]


def discover_modules() -> dict[str, Path]:
    mods: dict[str, Path] = {"main": BACKEND_ROOT / "main.py"}
    for pkg in SCAN_PACKAGES:
        base = BACKEND_ROOT / pkg
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(BACKEND_ROOT)
            mod = ".".join(rel.with_suffix("").parts)
            mod = mod.removesuffix(".__init__")
            mods[mod] = path
    return mods


def build_graph(mods: dict[str, Path]) -> dict[str, set[tuple[str, bool]]]:
    """module -> {(imported_module, is_deferred)}. Deferred = inside a function."""
    edges: dict[str, set[tuple[str, bool]]] = defaultdict(set)
    for mod, path in mods.items():
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                targets = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            for t in targets:
                cand = t
                while cand:
                    if cand in mods and cand != mod:
                        edges[mod].add((cand, node.col_offset > 0))
                        break
                    cand = cand.rpartition(".")[0]
    return edges


def find_sccs(edges: dict[str, set[tuple[str, bool]]], nodes: list[str]) -> list[list[str]]:
    """Tarjan SCC over ALL edges (deferred included — deferred imports hide
    cycles from the import system but not from the architecture)."""
    sys.setrecursionlimit(20000)
    adj = {n: [d for d, _ in edges.get(n, ())] for n in nodes}
    counter = [0]
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: dict[str, bool] = {}
    stack: list[str] = []
    out: list[list[str]] = []

    def strongconnect(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on[v] = True
        for w in adj.get(v, ()):
            if w not in index:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif on.get(w):
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on[w] = False
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                out.append(sorted(comp))
    for n in nodes:
        if n not in index:
            strongconnect(n)
    return sorted(out)


def layer_violations(edges: dict[str, set[tuple[str, bool]]]) -> list[str]:
    bad = []
    for src, dsts in edges.items():
        ls = module_layer(src)
        for dst, _deferred in dsts:
            ld = module_layer(dst)
            if ls == ld:
                continue
            if ld not in ALLOWED.get(ls, set()):
                bad.append(f"{src} -> {dst}  [{ls}->{ld}]")
    return sorted(bad)


def snapshot(edges: dict[str, set[tuple[str, bool]]], mods: dict[str, Path]) -> dict:
    sccs = find_sccs(edges, list(mods))
    return {
        "cycles": ["|".join(c) for c in sccs],
        "layer_violations": layer_violations(edges),
    }


def report(edges: dict[str, set[tuple[str, bool]]], mods: dict[str, Path]) -> None:
    matrix: dict[tuple[str, str], int] = defaultdict(int)
    fan_in: dict[str, int] = defaultdict(int)
    for src, dsts in edges.items():
        for dst, _ in dsts:
            fan_in[dst] += 1
            ls, ld = module_layer(src), module_layer(dst)
            if ls != ld:
                matrix[(ls, ld)] += 1

    print(f"modules scanned : {len(mods)}")
    print(f"import edges    : {sum(len(v) for v in edges.values())}")
    print("\n── Cross-layer edge matrix ──")
    for (s, d), c in sorted(matrix.items(), key=lambda x: -x[1]):
        print(f"  {s:12s} -> {d:12s} {c:4d}")
    print("\n── Cycles (SCCs, all edges incl. deferred) ──")
    sccs = find_sccs(edges, list(mods))
    if not sccs:
        print("  none")
    for c in sccs:
        print(f"  [{len(c)}] " + " <-> ".join(c))
    print("\n── Layering violations (outside ALLOWED matrix) ──")
    viols = layer_violations(edges)
    if not viols:
        print("  none")
    for v in viols:
        print(f"  {v}")
    print("\n── Top fan-in ──")
    for m, c in sorted(fan_in.items(), key=lambda x: -x[1])[:10]:
        print(f"  {c:4d}  {m}")
    print("\n── Top fan-out ──")
    for m in sorted(edges, key=lambda m: -len(edges[m]))[:10]:
        print(f"  {len(edges[m]):4d}  {m}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true",
                    help="fail (exit 1) on violations not in the baseline")
    ap.add_argument("--write-baseline", action="store_true",
                    help="write current state to tools/arch_baseline.json")
    args = ap.parse_args()

    os.chdir(BACKEND_ROOT)
    mods = discover_modules()
    edges = build_graph(mods)

    if args.write_baseline:
        BASELINE_PATH.write_text(json.dumps(snapshot(edges, mods), indent=2) + "\n")
        print(f"baseline written: {BASELINE_PATH}")
        return 0

    if args.check:
        if not BASELINE_PATH.exists():
            print("ERROR: no baseline — run with --write-baseline first")
            return 2
        base = json.loads(BASELINE_PATH.read_text())
        cur = snapshot(edges, mods)
        base_cycle_members = {m for c in base["cycles"] for m in c.split("|")}
        failures: list[str] = []
        for c in cur["cycles"]:
            members = set(c.split("|"))
            if not members <= base_cycle_members:
                failures.append(f"NEW CYCLE: {' <-> '.join(sorted(members))}")
        for v in cur["layer_violations"]:
            if v not in base["layer_violations"]:
                failures.append(f"NEW LAYER VIOLATION: {v}")
        fixed_cycles = [c for c in base["cycles"]
                        if c not in cur["cycles"]]
        if fixed_cycles:
            print(f"note: {len(fixed_cycles)} baseline cycle(s) no longer present "
                  f"— consider --write-baseline to ratchet down")
        if failures:
            print("ARCH CHECK FAILED:")
            for f in failures:
                print(f"  {f}")
            return 1
        print("ARCH CHECK OK — no new cycles, no new layering violations")
        return 0

    report(edges, mods)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
