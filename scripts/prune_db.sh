#!/bin/bash
# DB pruning — runs monthly via cron.
# Removes stream-only wallets (pnl=0 everywhere) that haven't been seen in 60 days.
# These are wallets seen by the streamer but never fetched and never worth fetching.
# Also runs VACUUM to reclaim disk space after deletion.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="$SCRIPT_DIR/../data"
DB="$DATA_DIR/trades.db"
LOG="$DATA_DIR/prune.log"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] DB prune starting..." >> "$LOG"

BEFORE=$(du -sh "$DB" | cut -f1)

# Remove traders that:
#   - Have ONLY pnl=0 trades (never deep-fetched)
#   - Have not appeared in the last 60 days
#   - Are not on the watchlist
sqlite3 "$DB" "
    DELETE FROM trades
    WHERE address IN (
        SELECT address FROM trades
        GROUP BY address
        HAVING SUM(ABS(pnl)) = 0
           AND MAX(open_time) < datetime('now', '-60 days')
    )
    AND address NOT IN (SELECT address FROM watchlist);
"
TRADES_REMOVED=$?

sqlite3 "$DB" "
    DELETE FROM traders
    WHERE address NOT IN (SELECT DISTINCT address FROM trades)
      AND address NOT IN (SELECT address FROM watchlist);
"

# Reclaim space
sqlite3 "$DB" "VACUUM;"

AFTER=$(du -sh "$DB" | cut -f1)
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Prune complete — DB $BEFORE → $AFTER" >> "$LOG"
