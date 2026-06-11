#!/usr/bin/env bash
# TradeKit SQLite backup (Phase 4). Safe on a LIVE database: uses sqlite3's
# online .backup API (consistent snapshot, WAL-aware) — never a raw file copy.
#
# Usage:
#   bash pythonbackend/scripts/backup_db.sh                # backup with retention
#   bash pythonbackend/scripts/backup_db.sh --dry-run      # verify only, no writes kept
#
# Cron (server, 16:00 IST after market close):
#   0 16 * * 1-5 /usr/bin/bash /root/TradeKit/pythonbackend/scripts/backup_db.sh >> /root/TradeKit/pythonbackend/logs/backup.log 2>&1
#
# RESTORE (engine MUST be stopped first — pm2 stop trading-backend):
#   1. pm2 stop trading-backend
#   2. cp strategy_data.db strategy_data.db.before_restore   # keep the broken one
#   3. gunzip -k backups/strategy_data_<STAMP>.db.gz
#   4. mv backups/strategy_data_<STAMP>.db strategy_data.db
#   5. rm -f strategy_data.db-wal strategy_data.db-shm       # stale WAL must go
#   6. sqlite3 strategy_data.db "PRAGMA integrity_check;"    # must say ok
#   7. pm2 start trading-backend
set -euo pipefail

# Project root = two levels up from this script (pythonbackend/scripts/).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DB="$ROOT/strategy_data.db"
BACKUP_DIR="$ROOT/backups"
RETENTION=14
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="$BACKUP_DIR/strategy_data_${STAMP}.db"

[ -f "$DB" ] || { echo "ERROR: DB not found at $DB"; exit 1; }
mkdir -p "$BACKUP_DIR"

# Online, WAL-consistent snapshot.
sqlite3 "$DB" ".backup '$OUT'"

# Verify the snapshot before trusting it.
CHECK="$(sqlite3 "$OUT" 'PRAGMA integrity_check;')"
if [ "$CHECK" != "ok" ]; then
    echo "ERROR: integrity_check failed on backup: $CHECK"
    rm -f "$OUT"
    exit 1
fi

if [ "${1:-}" = "--dry-run" ]; then
    echo "DRY-RUN OK: snapshot verified ($(du -h "$OUT" | cut -f1)) — removing it."
    rm -f "$OUT"
    exit 0
fi

gzip -f "$OUT"
echo "BACKUP OK: ${OUT}.gz ($(du -h "${OUT}.gz" | cut -f1))"

# Retention: keep newest $RETENTION, delete the rest.
ls -1t "$BACKUP_DIR"/strategy_data_*.db.gz 2>/dev/null | tail -n +$((RETENTION + 1)) | while read -r old; do
    echo "RETENTION: removing $old"
    rm -f "$old"
done
