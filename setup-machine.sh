#!/bin/bash
# Machine bootstrap — run ONCE per machine (and after any requirements/package
# change). Rebuilds everything machine-specific that git deliberately does not
# carry: both Python venvs (native to THIS machine's CPU), node_modules, and
# the production frontend bundle.
#
#   git clone <repo> && cd "tradingUi-main 2" && bash setup-machine.sh
#   ...or after a pull that changed requirements.txt / package.json:
#   bash setup-machine.sh
#
# Why venvs are rebuilt, never reused: compiled wheels (pydantic_core, pandas,
# numpy) are CPU/OS-specific — an Intel-Mac venv crashes on Apple Silicon with
# "incompatible architecture". Venvs must NEVER be copied between machines.

set -e
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

echo "▶ [1/4] Root venv (used by start-all.sh) — rebuilding natively..."
rm -rf .venv
python3 -m venv .venv
.venv/bin/python3 -m pip install --quiet --upgrade pip
.venv/bin/python3 -m pip install --quiet -r pythonbackend/requirements.txt
echo "  ✓ $(.venv/bin/python3 --version) @ $(uname -m)"

echo "▶ [2/4] Test venv (pythonbackend/.venv, used by pytest) — rebuilding..."
rm -rf pythonbackend/.venv
python3 -m venv pythonbackend/.venv
pythonbackend/.venv/bin/python3 -m pip install --quiet --upgrade pip
pythonbackend/.venv/bin/python3 -m pip install --quiet -r pythonbackend/requirements.txt pytest pytest-asyncio
echo "  ✓ pytest ready"

echo "▶ [3/4] Frontend dependencies (node_modules)..."
cd trading-ui
npm install --silent
echo "  ✓ node_modules ready"

echo "▶ [4/4] Frontend production build (.next)..."
npm run build
cd "$ROOT"

echo ""
echo "════════════════════════════════════════════"
echo " Machine ready. Start with:  bash start-all.sh"
echo " Run tests with:"
echo "   cd pythonbackend && source .venv/bin/activate && python -m pytest tests/ -q"
echo "════════════════════════════════════════════"
echo ""
echo "NOTE (per-machine, NOT in git — set up once by hand):"
echo "  * pythonbackend/.env            — broker API keys (copy once, keep private)"
echo "  * pythonbackend/strategy_data.db — local trading state (fresh DB auto-creates)"
