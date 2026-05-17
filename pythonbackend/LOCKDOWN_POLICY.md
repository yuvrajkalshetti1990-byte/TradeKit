# STABILIZATION LOCKDOWN POLICY (v1.0)

## 1. Scope of Lockdown
The following components are now under **STRICT FREEZE**. No modifications are permitted without a formal parity re-certification.

- **Strategy Logic**: `SignalEngine`, `DirectionalState`, `TradeState` transitions.
- **Indicators**: `RMA`, `ATR`, `Supertrend`, `VWMA`, `EMA`, `ROC`, `CHOP`.
- **Replay Pipeline**: `StrategyRunner` unified evaluation path.
- **Lifecycle Contracts**: Reconciliation logic, status transitions, provenance fields.
- **Telemetry Schema**: API response structures for validation and dashboard.

## 2. Regression Policy
Every proposed change (e.g., bug fix or infrastructure update) MUST pass the following binary gates:

1.  **Replay Certification**: Must achieve identical SHA-256 hashes for all 4 Golden Scenarios in `data/golden_scenarios/`.
2.  **Lifecycle Audit**: Must pass `audit_session_transition.py` with zero orphan trades.
3.  **Parity Validation**: Must achieve $< 1e-6$ tolerance in `audit_indicator_parity_full.py`.
4.  **Telemetry Contract**: Must pass schema validation for all API endpoints.

## 3. Shadow Validation (30-Day Period)
The system is now in a 30-day "Shadow Mode" observation period.
- **Daily Audits**: Generated at 15:31 IST daily.
- **Observability**: Monitored via `reports/OBSERVABILITY_DASHBOARD.md`.
- **Termination Gate**: 30 consecutive days of zero signal divergence and zero unauthorized state transitions.

## 4. Emergency Procedures
In case of a critical broker API break or production crash:
1.  Apply minimal fix.
2.  Run `scripts/certify_parity.py`.
3.  If hashes change, a **New Certification Baseline** must be established and approved.

*Authorized by Certification Tag: shadow-certified-v1*
*Effective Date: 2026-05-10*
"""
