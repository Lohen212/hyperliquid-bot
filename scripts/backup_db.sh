#!/bin/bash
# DB backup — runs nightly via cron.
# Copies trades.db to data/backups/ with a datestamp.
# Keeps the last 7 daily backups, deletes older ones.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="$SCRIPT_DIR/../data"
BACKUP_DIR="$DATA_DIR/backups"
DB="$DATA_DIR/trades.db"
DATE=$(date '+%Y-%m-%d')
DEST="$BACKUP_DIR/trades_$DATE.db"

mkdir -p "$BACKUP_DIR"

# Use SQLite's online backup to get a clean consistent copy
# even if the DB is being written to at the time
sqlite3 "$DB" ".backup '$DEST'" 2>/dev/null || cp "$DB" "$DEST"

SIZE=$(du -sh "$DEST" 2>/dev/null | cut -f1)
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Backup created: $DEST ($SIZE)" >> "$DATA_DIR/backup.log"

# Keep only the last 7 backups
cd "$BACKUP_DIR" && ls -t trades_*.db 2>/dev/null | tail -n +8 | xargs rm -f 2>/dev/null

KEPT=$(ls "$BACKUP_DIR"/trades_*.db 2>/dev/null | wc -l | tr -d ' ')
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Backups retained: $KEPT" >> "$DATA_DIR/backup.log"
