#!/bin/bash
# Daily pipeline — runs at 3am every day
# Fetches new wallet history from Hyperliquid leaderboard, then re-scores everyone
#
# Order:
#   fetcher            → pull latest fills for known wallets
#   discover_from_stream → find new wallets from live trade stream
#   discover_shadows   → find co-traders with elite wallets
#   fetch_vaults       → vault managers + 7d/30d leaderboard (weekly only, Mon)
#   fetch_priority     → deep-fetch highest-value unfetched wallets
#   discover_specialists → mine trade data for per-coin experts
#   chart_historian    → retroactive chart snapshots for elite trades
#   scorer             → rank and update watchlist

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON=/usr/bin/python3
LOG="$SCRIPT_DIR/../data/pipeline_daily.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"
}

log "========================================"
log "Daily pipeline started"
log "========================================"

# Step 0 — ensure all tables exist (safe to run with running processes)
log "Step 0/5: Running DB migrations..."
"$PYTHON" -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); from db import init_db; init_db()" >> "$LOG" 2>&1
DB_CODE=$?
log "DB migrations done (exit $DB_CODE)"

# Step 1 — fetch latest trade history from Hyperliquid leaderboard
log "Step 1/4: Running fetcher..."
"$PYTHON" "$SCRIPT_DIR/fetcher.py" >> "$LOG" 2>&1
FETCH_CODE=$?
log "Fetcher done (exit $FETCH_CODE)"

# Step 2 — discover promising wallets from live streamer data
log "Step 2/5: Running stream discovery..."
"$PYTHON" "$SCRIPT_DIR/discover_from_stream.py" >> "$LOG" 2>&1
DISC_CODE=$?
log "Stream discovery done (exit $DISC_CODE)"

# Step 3 — discover shadow wallets co-trading with elite wallets
log "Step 3/7: Running shadow discovery..."
"$PYTHON" "$SCRIPT_DIR/discover_shadows.py" >> "$LOG" 2>&1
SHAD_CODE=$?
log "Shadow discovery done (exit $SHAD_CODE)"

# Step 3.5 — fetch vaults + recent leaderboards (only run on Mondays to avoid rate limits)
DOW=$(date +%u)  # 1=Mon, 7=Sun
if [ "$DOW" = "1" ]; then
    log "Step 3.5/7: Running vault + leaderboard fetch (Monday run)..."
    "$PYTHON" "$SCRIPT_DIR/fetch_vaults.py" >> "$LOG" 2>&1
    VAULT_CODE=$?
    log "Vault fetch done (exit $VAULT_CODE)"
else
    log "Step 3.5/7: Skipping vault fetch (not Monday, DOW=$DOW)"
fi

# Step 4 — deep-fetch highest-value unfetched wallets (up to 300 per run)
log "Step 4/7: Running priority deep-fetch..."
"$PYTHON" "$SCRIPT_DIR/fetch_priority.py" >> "$LOG" 2>&1
PRIO_CODE=$?
log "Priority fetch done (exit $PRIO_CODE)"

# Step 4.5 — mine trade data for per-coin specialists
log "Step 4.5/7: Running specialist discovery..."
"$PYTHON" "$SCRIPT_DIR/discover_specialists.py" >> "$LOG" 2>&1
SPEC_CODE=$?
log "Specialist discovery done (exit $SPEC_CODE)"

# Step 5 — build retroactive chart snapshots for elite wallet trades
log "Step 5/7: Running chart historian..."
"$PYTHON" "$SCRIPT_DIR/chart_historian.py" >> "$LOG" 2>&1
HIST_CODE=$?
log "Historian done (exit $HIST_CODE)"

# Step 6 — re-score all traders, update watchlist
log "Step 6/7: Running scorer..."
"$PYTHON" "$SCRIPT_DIR/scorer.py" >> "$LOG" 2>&1
SCORE_CODE=$?
log "Scorer done (exit $SCORE_CODE)"

log "========================================"
log "Daily pipeline complete"
log "========================================"
