# RESOLVED 2026-07-13 — WS Tick-Delivery P0: expired Fyers token at market open

Two production forced-entry failures (2026-07-10 and 2026-07-13) had ONE root cause.

## Root cause (proven from broker SDK logs)

- `pythonbackend/data/fyersDataSocket.log` (2026-07-13): EVERY WS connect attempt from
  08:31 to 13:10 died inside the SDK at token exchange —
  `{"type":"cn","code":-99,"message":"Token is expired"}` at `access_token_to_hsmtoken`.
- `fyersApi.log`: REST equally dead all day (`-8 Your token has expired`,
  `-16 Could not authenticate`). 2,694 auth-error lines.
- `fyers-token.json` JWT: issued 2026-07-10 **09:59 IST**, expired 2026-07-11 06:00 IST.

Fyers tokens expire at **06:00 IST daily**. The login habit landed AFTER the 09:15 open:
on 07-10 the login happened at 09:59 (the open ran on the previous day's dead token — and
the UI LTP "came alive" mid-morning via REST after that login, explaining the confusing
07-10 observation); on 07-13 no login happened at all.

Why it was silent: the `-99` failure occurs inside the SDK's own thread and never reaches
the runner's `_on_ws_error` callback → `_ws_last_error` stayed `None` → the watchdog looped
`WS_RECONNECT_STALE_TICKS ... last_error=None` with no visible cause. The AUTH_FAILURE
audit events that should have fired during reconciliation ALSO died — their call sites
passed invalid kwargs (`severity=`/`metadata=`) and raised TypeError instead of persisting.
The 07-13 DB contains ZERO AUTH_FAILURE events despite auth being dead all day.

MarketOpenEntryService itself is correct: with no valid CE/PE session ticks it waited its
bounded 120s and expired loudly, exactly as designed. It was starved, not broken.

## Fix shipped 2026-07-13

| Layer | Change |
|---|---|
| `app/models/fyers_model.py` | `get_token_expiry()` / `is_token_expired()` — local JWT decode, no network; `None` = unknown (fail-safe). CLOUDFLARE_BLOCK audit kwargs fixed. |
| `app/strategy/strategy_runner.py` | `_start_ws()` pre-check: expired token → CRITICAL `WS_TOKEN_EXPIRED` log + `_ws_last_error="FYERS_TOKEN_EXPIRED exp=… — login required"` + one `TOKEN_EXPIRED` operational event per day. Subscribe flow UNCHANGED (watchdog cadence preserved). AUTH_FAILURE audit kwargs fixed (events persist now). Phase 0.5 WS counters re-applied: `framesReceived` / `framesFiltered` / `enqueueErrorCount` + rate-limited `WS_ENQUEUE_DROPPED` (replaces the silent `except: pass`). |
| `app/routes/auth_routes.py` | `_restart_ws_after_token_refresh()` — a successful login (`/fyers/set-token` or OAuth callback) restarts the WS immediately (`WS_RESTARTED_AFTER_TOKEN_REFRESH`) instead of waiting ≤15 min for the stale watchdog. Late login now heals the feed in seconds. |
| `app/routes/market_data_health_routes.py` | `tokenStatus: {present, expired, expiresAt}` + `FYERS_TOKEN_EXPIRED` warning + the WS counters in the `ws` block. One glance answers "will 09:15 work". |
| `scripts/check_fyers_token.py` | Pre-market guard: exit 1 + macOS notification when the token is missing/expired/expiring before close. Run ~08:30–09:00 IST. |
| Tests | `tests/test_ws_pipeline_counters.py` (8) + `tests/test_operational_event_call_contract.py` (5). |

## The one thing code cannot do

**Login to Fyers between 06:00 and ~09:05 IST every trading day.** The token physically
cannot outlive 06:00. Morning routine:

```bash
python3 pythonbackend/scripts/check_fyers_token.py   # ❌ → login; ✅ → trade
```

Optional cron (fires a desktop notification at 08:30 IST on weekdays):
```
30 8 * * 1-5 /usr/bin/python3 "/Users/mrunalinim/Downloads/tradingUi-main 2/pythonbackend/scripts/check_fyers_token.py"
```

**UPDATE 2026-07-13 (same day): refresh-token auto-renewal IS now implemented.**
The manual daily login stays required ONLY until the next login captures a
refresh token, and whenever refresh is unavailable:

- `handle_callback` now stores the `refresh_token` (valid 15 days) in
  `fyers-token.json`; `save_token` preserves it across manual-paste saves.
- `refresh_access_token()` mints a fresh access token via
  `POST /api/v3/validate-refresh-token` (appIdHash = sha256("client_id:secret"),
  same recipe as the SDK) — requires **`FYERS_PIN` in `pythonbackend/.env`**
  (the trading PIN). Cooldown-guarded (300s), fail-safe, never logs secrets.
- Auto-triggers: backend boot (`FYERS_TOKEN_AUTO_REFRESH` startup step, before
  reconciliation) AND `_start_ws`'s expired-token detection (self-heal task
  refreshes then restarts the WS: `TOKEN_AUTO_REFRESHED` →
  `TOKEN_AUTO_REFRESH_WS_RESTART`).
- Health `tokenStatus` now also reports `refreshTokenPresent`, `pinConfigured`,
  `lastAutoRefreshAt`, `lastAutoRefreshError`.
- Tests: `tests/test_token_auto_refresh.py` (9).

**One-time setup to arm it:** (1) add `FYERS_PIN=<your 4-digit PIN>` to
`pythonbackend/.env` (`chmod 600`), (2) complete ONE manual Fyers login so the
refresh token gets captured. From then on the 06:00 expiry self-heals for up
to 15 days per login.

## Verification checklist for tomorrow (2026-07-14)

- [ ] Tonight: add `FYERS_PIN` to `.env`; do one Fyers login; confirm
      `fyers-token.json` now contains `refresh_token`
- [ ] ~08:30: `check_fyers_token.py` (if ❌ and refresh armed, just start the
      backend — watch for `TOKEN_AUTO_REFRESHED`; otherwise login manually)
- [ ] After engine start: `curl -s localhost:8000/api/v1/market-data/health | jq '.data.tokenStatus, .data.ws.framesReceived'` → `expired: false`, frames climbing
- [ ] 09:15: `TICK_FIRST_QUOTE_RECEIVED` per strike; `MARKET_OPEN_ENTRY_DECISION` = ENTER (or an honest blocker)
- [ ] If login happens late while engine runs: `WS_RESTARTED_AFTER_TOKEN_REFRESH` in log, ticks within seconds
