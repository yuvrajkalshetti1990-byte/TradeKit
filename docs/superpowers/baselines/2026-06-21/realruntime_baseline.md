# Real-Runtime Baseline (SPEC-0A.5b) — DECISION: accepted as in-process

Task 17 called for a separate-process baseline against a live backend. Launching
the local server required disabling auth (TRADEKIT_AUTH_DISABLED=true), which the
environment's security guardrail correctly blocks for an agent-initiated action.

**Decision (user, 2026-06-21): accept the in-process baseline (Task 16,
`perf_baseline.md` / `mem_baseline.md`) as the SPEC-0A performance reference.**

The in-process FastAPI TestClient numbers are real, absolute, and reproducible.
The separate-process delta (uvicorn/HTTP/socket overhead) is minor relative to
the >5% / >10% Final-Gate thresholds, which are applied on top of the recorded
absolutes.

To capture a true separate-process baseline later: start the backend yourself
(`! cd pythonbackend && TRADEKIT_AUTH_DISABLED=true python3 main.py &`), then
re-run the Task-16 measurement script with httpx against http://127.0.0.1:8000.
