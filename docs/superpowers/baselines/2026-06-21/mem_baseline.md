# Memory Baseline (SPEC-0A.6)

Method: git-SHA 92620a4 | Python 3.12.1 | Darwin | in-process FastAPI TestClient | N=200/endpoint

- Process peak RSS: **158.7 MB** (ru_maxrss after warming + 800 in-process requests)
- Final-Gate criterion 7: no >10% regression vs this absolute.

NOTE: in-process measurement (test harness + app). Separate-process steady-state RSS under live poller load is the Task-17 deferred refinement.
