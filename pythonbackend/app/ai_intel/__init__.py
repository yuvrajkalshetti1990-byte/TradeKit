"""AI Market Intelligence Engine — advisory-only subsystem (M0+).

See docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md v1.2 for the full design.

Hard boundary rule, enforced mechanically by safety.assert_advisory_boundary()
and tests/test_ai_import_boundary.py: nothing under this package may import
app.services.execution_service, app.services.live_*, app.adapters.*, or the
runner/execution mutation modules in app.strategy (strategy_runner,
entry_engine, and their orchestration siblings). This package reads market
data, DB history, and pure strategy functions only — it never places,
modifies, or cancels an order, and it never mutates runner/trade state.

The only pathway from a recommendation to an action is a human clicking the
EXISTING manual strike-selection endpoint (POST
/api/v1/automation/strike-master/manual). This package never calls it.
"""
from __future__ import annotations
