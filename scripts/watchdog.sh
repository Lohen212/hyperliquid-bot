#!/bin/bash
# Watchdog — keeps both autopilot and streamer running forever.
# If either crashes or exits for any reason, it restarts automatically.
#
# Run once: bash watchdog.sh
# Stop: Ctrl+C or kill the watchdog PID (kills children too)

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON=/usr/bin/python3

AUTOPILOT_LOG="$SCRIPT_DIR/../data/autopilot.log"
STREAMER_LOG="$SCRIPT_DIR/../data/streamer.log"
CHART_SCANNER_LOG="$SCRIPT_DIR/../data/chart_scanner.log"
WATCHDOG_LOG="$SCRIPT_DIR/../data/watchdog.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$WATCHDOG_LOG"
}

monitor_autopilot() {
    local restarts=0
    while true; do
        log "AUTOPILOT starting (restart #$restarts)..."
        "$PYTHON" "$SCRIPT_DIR/autopilot.py" >> "$AUTOPILOT_LOG" 2>&1
        local code=$?
        restarts=$((restarts + 1))
        log "AUTOPILOT exited (code $code) — restarting in 15s..."
        sleep 15
    done
}

monitor_streamer() {
    local restarts=0
    while true; do
        log "STREAMER starting (restart #$restarts)..."
        "$PYTHON" "$SCRIPT_DIR/streamer.py" >> "$STREAMER_LOG" 2>&1
        local code=$?
        restarts=$((restarts + 1))
        log "STREAMER exited (code $code) — restarting in 10s..."
        sleep 10
    done
}

monitor_chart_scanner() {
    local restarts=0
    while true; do
        log "CHART_SCANNER starting (restart #$restarts)..."
        "$PYTHON" "$SCRIPT_DIR/chart_scanner.py" >> "$CHART_SCANNER_LOG" 2>&1
        local code=$?
        restarts=$((restarts + 1))
        log "CHART_SCANNER exited (code $code) — restarting in 30s..."
        sleep 30
    done
}

log "========================================"
log "Watchdog started (PID $$)"
log "Monitoring: autopilot + streamer + chart_scanner"
log "========================================"

# Run all monitors in background subshells
monitor_autopilot &
AUTOPILOT_WATCHDOG_PID=$!

monitor_streamer &
STREAMER_WATCHDOG_PID=$!

monitor_chart_scanner &
CHART_SCANNER_WATCHDOG_PID=$!

log "Autopilot monitor PID:      $AUTOPILOT_WATCHDOG_PID"
log "Streamer monitor PID:       $STREAMER_WATCHDOG_PID"
log "Chart scanner monitor PID:  $CHART_SCANNER_WATCHDOG_PID"

# If this script is killed, kill all children too
trap "log 'Watchdog stopping...'; kill $AUTOPILOT_WATCHDOG_PID $STREAMER_WATCHDOG_PID $CHART_SCANNER_WATCHDOG_PID 2>/dev/null; exit 0" SIGTERM SIGINT

# Keep parent alive
wait
