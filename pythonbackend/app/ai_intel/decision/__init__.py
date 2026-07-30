"""AI Decision Engine — the ONLY component allowed to produce the final
trading recommendation (docs/IMPL_PLAN_AI_DECISION_ENGINE.md v1.1).

Fully deterministic: compute_decision_score() is a pure function of
(MarketAnalysisResult, PremiumForecastResult, context, params) and returns a
DecisionScore; AIRecommendationResult.from_decision_score() presents it.
No LLM. No I/O. Advisory-only boundary rules of app/ai_intel/__init__.py apply.
"""
