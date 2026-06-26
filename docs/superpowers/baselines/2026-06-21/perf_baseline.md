# Performance Baseline (SPEC-0A.5) — explicit metrics

Method: git-SHA 92620a4 | Python 3.12.1 | Darwin | in-process FastAPI TestClient | N=200/endpoint

NOTE: in-process TestClient latency (no network/server). A true separate-process real-runtime baseline (Task 17/SPEC-0A.5b) is DEFERRED — run a live backend + load tool to capture it. These numbers are the initial absolute reference; the <=5% rule applies on top.

| Endpoint | p50 ms | p95 ms | p99 ms | mean ms |
|---|---|---|---|---|
| strategy_status | 0.94 | 1.407 | 6.433 | 1.215 |
| table_snapshot | 5.33 | 7.111 | 8.775 | 5.595 |
| manual_trades | 2.94 | 3.889 | 5.242 | 3.059 |
| mtm_summary | 5.184 | 6.569 | 8.931 | 5.364 |
