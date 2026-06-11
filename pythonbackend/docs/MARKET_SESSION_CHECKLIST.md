# Market Open / Close Checklist (Phase 4)

## Pre-open (before 09:10 IST)

- [ ] Fyers daily login (token died ~06:00): dashboard → "Login with Fyers".
- [ ] Zerodha daily login if LIVE-6B work is planned today (registry token flow);
      `GET /api/v1/broker/accounts` → tokenStatus=VALID.
- [ ] Engine started (early warmup from ~07:00 is fine and intentional).
- [ ] P0 monitors running (one per terminal, per CLAUDE.md):
      `scratch/monitor_snapshot.py`, `monitor_signals.py`, `monitor_pnl.py`.
- [ ] UI debug strip healthy after first bars: `FRESH < 360s`, `BAR#` advancing.
- [ ] No `● HALTED` badge; no CRITICAL in `pm2 logs trading-backend --lines 100`.
- [ ] Session calendar agrees today is a trading day (holiday observability /
      market-session endpoint).

## During session

- [ ] `FRESH` stays < 120s (yellow >120s, red >300s banners are the alarm).
- [ ] If main-table CE/PE/LTP goes zero → P0 stop-work rule: fix the live-feed
      chain first (CLAUDE.md §1/§7), touch nothing else.

## Post-close (after 15:30 IST)

- [ ] Stop engine (or leave for post-session consolidation per current practice).
- [ ] Verify day P&L consistency: DB trades vs `/status` vs P&L table (same-minute).
- [ ] Backup ran (cron at 16:00) — check `logs/backup.log` says `BACKUP OK`.
- [ ] If any LIVE-6B order existed today: `live_reconcile.py --report` clean;
      Kite orderbook tag `LIVE6B…` accounted for.
- [ ] Zerodha session: SEBI daily-logout posture — token self-expires ~06:00;
      explicit `DELETE /session/token` optional if no further API use today.
