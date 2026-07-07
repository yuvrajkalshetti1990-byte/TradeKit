"""Runtime layer — shared process-level runtime state (Phase 3).

LEAF LAYER: modules here must never import from app.routes, app.services,
app.adapters, app.strategy, or app.models (ARCHITECTURE.md §13.2). This is what
dissolves the strategy↔services import cycle — services reach runner state
through this layer instead of importing strategy_runner.
"""
