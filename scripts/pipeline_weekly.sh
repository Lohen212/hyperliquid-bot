#!/bin/bash
# Weekly pipeline — runs every Sunday at 2am
# Discovers new wallet addresses from multiple sources, fetches history, re-scores
#
# Order: discover_coinversaa → fetch_vaults → fetcher → scorer
# discover_coinversaa  — manual import source
# fetch_vaults         — vault managers + 7d/30d leaderboard (highest signal-to-noise)
# fetcher              — full leaderboard refresh
# scorer               — promotes any new elite traders to watchlist

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON=/usr/bin/python3
LOG="$SCRIPT_DIR/../data/pipeline_weekly.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"
}

log "========================================"
log "Weekly pipeline started"
log "========================================"

# Step 0 — ensure all tables exist (safe to run with running processes)
log "Step 0/4: Running DB migrations..."
"$PYTHON" -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); from db import init_db; init_db()" >> "$LOG" 2>&1
DB_CODE=$?
log "DB migrations done (exit $DB_CODE)"

# Step 1 — discover new wallet addresses from Coinversaa
log "Step 1/4: Running Coinversaa discovery..."
"$PYTHON" "$SCRIPT_DIR/discover_coinversaa.py" >> "$LOG" 2>&1
DISC_CODE=$?
log "Coinversaa discovery done (exit $DISC_CODE)"

# Step 2 — vault managers + 7d/30d leaderboard (highest signal-to-noise new wallets)
log "Step 2/4: Running vault + recent leaderboard scraper..."
"$PYTHON" "$SCRIPT_DIR/fetch_vaults.py" >> "$LOG" 2>&1
VAULT_CODE=$?
log "Vault scraper done (exit $VAULT_CODE)"

# Step 3 — fetch trade history for all wallets (new + existing)
log "Step 3/4: Running fetcher..."
"$PYTHON" "$SCRIPT_DIR/fetcher.py" >> "$LOG" 2>&1
FETCH_CODE=$?
log "Fetcher done (exit $FETCH_CODE)"

# Step 4 — re-score everyone, update watchlist with any new elite traders
log "Step 4/4: Running scorer..."
"$PYTHON" "$SCRIPT_DIR/scorer.py" >> "$LOG" 2>&1
SCORE_CODE=$?
log "Scorer done (exit $SCORE_CODE)"

log "========================================"
log "Weekly pipeline complete"
log "========================================"
