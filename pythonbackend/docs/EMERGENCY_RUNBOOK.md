# Emergency Runbook (Phase 4)

> Ordered fastest-first. Current system is PAPER + (future) one supervised
> CLI order — there is NO automated LIVE path to kill, but these steps assume
> the worst anyway.

## E1. Stop the strategy engine (PAPER)

1. UI: StartupOrchestrator → **Stop** button, or
2. API: `curl -sk -X POST https://<host>/api/v1/strategy/stop -H "X-API-Key: <key>" -u <user>:<pass>`
3. Verify: UI badge shows `■ STOPPED` (gray). `● HALTED` (red) means an
   invariant breach stopped it, not you — read the logs before restarting.

## E2. Kill the processes (engine unresponsive)

```bash
ssh root@72.60.202.180
pm2 stop trading-backend          # stops engine + API
pm2 stop trading-frontend         # optional — UI only
```
Nothing keeps trading after `pm2 stop trading-backend`. PAPER state is in
SQLite; restart rehydrates (Sessions 13–17 logic).

## E3. A REAL broker order is in flight (LIVE-6B supervised test)

1. **Kite app/web is the authority** — cancel the order there directly.
   (CLI alternative: `python scripts/live6b_manual_submit.py
   --cancel-live-order-id <id> --confirm "<phrase>"`.)
2. Unset `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED` in the shell.
3. Reconcile DB to broker truth:
   `python scripts/live_reconcile.py --restart-recovery` (report) then
   `--apply` (broker-confirmed resolution).
4. If anything is ambiguous: `live_orders` row goes UNKNOWN/RECONCILIATION_
   REQUIRED automatically and FUTURE submits are blocked — that is correct;
   do not force-edit the DB.
5. Check for an emergency file (DB-write-failure path):
   `ls pythonbackend/data/LIVE6B_EMERGENCY* /tmp/LIVE6B_EMERGENCY* 2>/dev/null`
   — if present, follow its operator instruction (verify Kite manually).

## E4. Broker-side kill (positions exist at the broker)

TradeKit has no LIVE positions authority yet (by design). Square off in the
Kite app directly. Then run E3 step 3 so the DB knows.

## E5. Lock out the world (suspected intrusion)

```bash
ssh root@72.60.202.180
sudo ufw deny 80 && sudo ufw deny 443      # API+UI unreachable; ssh stays
pm2 stop trading-backend
```
Then: rotate `TRADEKIT_API_KEY`, basic-auth password, and ALL broker
credentials (SECRETS_RUNBOOK.md), inspect `pm2 logs` + `/var/log/nginx/access.log`.

## E6. Database corrupted

1. `pm2 stop trading-backend`
2. Restore per `scripts/backup_db.sh` header (steps 1–7, incl. WAL removal
   and `PRAGMA integrity_check`).
3. Restart; verify rehydration logs (`REHYDRATION PNL SEEDED`,
   `PER_STRIKE_BANKED_SEEDED`).
