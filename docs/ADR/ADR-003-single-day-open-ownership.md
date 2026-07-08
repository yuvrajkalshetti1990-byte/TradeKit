# ADR-003 — Single DayOpen ownership (DayOpenService)

**Status**: Accepted (Phase 5, 2026-07-08). **Owner**: `app/strategy/day_open_service.py`.

## Context
`day_open` (the 09:15 straddle open) anchors regime classification and the
day's P&L display. It can arrive from four sources of differing trust:
provisional first session ticks (09:15:00±5s), broker option-open quote,
the finalized 09:18 REST candle (authoritative), and restart restoration.

## Problem
Acquisition/confirmation logic was spread through the runner; the Fyers WS
subscription snapshot bug (Session 13: stamps 09:15 time on yesterday's LTP)
and the 09:15-entry corruption incident showed how dangerous ambiguous
day-open ownership is. Worse: day-open confirmation at 09:18 must NEVER
mutate a trade opened at 09:15 (LIVE-21 immutability).

## Decision
One owner: `DayOpenService` — provisional tick anchor, broker option open,
finalized-candle confirmation/correction, session-open anchor, restart lookup.
State lives on `StrikeState` (`day_open`, `day_open_source`,
`day_open_confirmed`, `day_open_mismatch`), surfaced via `/table-snapshot`
(`openReliable`, `dayOpen*`) so the UI shows `—` rather than an unreliable
number. The immutability invariant is structurally enforced by a test that
forbids any trade-field assignment in the service source.

## Alternatives considered
- *Backfill-only day_open*: rejected — forced 09:15 entries legitimately need
  an anchor 3 minutes before the 09:18 candle exists (LIVE-21).
- *Trust the broker open quote*: rejected — proven erratic/non-deterministic.

## Consequences
- Every day-open question has one file to read and one test suite
  (`tests/test_day_open_acquisition.py`, `test_day_open_reliability.py`).
- `day_open_confirmed` may correct OHLC metadata at 09:18 but never a trade.

## Future considerations
BANKNIFTY/SENSEX inherit the service unchanged; only symbols differ.
