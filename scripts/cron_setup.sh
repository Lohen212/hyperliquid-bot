#!/bin/bash
# Installs cron jobs for:
#   - WAL watchdog   — every 30 minutes
#   - Smart backup   — every day at 3 AM
#
# Safe to re-run — won't add duplicate entries.
# Run: bash scripts/cron_setup.sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON=/usr/bin/python3

WAL_JOB="*/30 * * * * $PYTHON $SCRIPT_DIR/wal_watchdog.py >> $SCRIPT_DIR/../data/wal_watchdog.log 2>&1"
BACKUP_JOB="0 3 * * * $PYTHON $SCRIPT_DIR/backup_critical.py >> $SCRIPT_DIR/../data/backup.log 2>&1"

# Read existing crontab (ignore error if empty)
EXISTING=$(crontab -l 2>/dev/null || true)

UPDATED="$EXISTING"
ADDED=0

if echo "$EXISTING" | grep -qF "wal_watchdog.py"; then
    echo "WAL watchdog cron already installed — skipping"
else
    UPDATED="$UPDATED
$WAL_JOB"
    ADDED=$((ADDED + 1))
    echo "Added: WAL watchdog (every 30 min)"
fi

if echo "$EXISTING" | grep -qF "backup_critical.py"; then
    echo "Backup cron already installed — skipping"
else
    UPDATED="$UPDATED
$BACKUP_JOB"
    ADDED=$((ADDED + 1))
    echo "Added: Smart backup (daily 3 AM)"
fi

if [ $ADDED -gt 0 ]; then
    echo "$UPDATED" | crontab -
    echo ""
    echo "Crontab updated. Current jobs:"
    crontab -l
else
    echo "Nothing to add — all jobs already installed."
fi
