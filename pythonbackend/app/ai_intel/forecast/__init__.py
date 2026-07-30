"""Premium Forecast Builder — analytical model only.

Predicts expected spot open and ATM option premiums from the Context Pack.
NEVER produces a strategy or BUY/SELL recommendation (the result contract
cannot express one — see app/ai_intel/contracts.py::PremiumForecastResult).

Design: docs/IMPL_PLAN_AI_DECISION_ENGINE.md (v1.1, approved).
Advisory-only boundary rules of app/ai_intel/__init__.py apply.
"""
