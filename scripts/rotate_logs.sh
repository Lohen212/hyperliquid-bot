#!/bin/bash
# Log rotation — runs weekly via cron (Sundays at 1am).
# Compresses logs over 5MB, keeps last 4 compressed archives per log.
# Never deletes the live log file — just trims it.

DATA_DIR="$(cd "$(dirname "$0")/../data" && pwd)"
DATE=$(date '+%Y-%m-%d')

rotate_log() {
    local LOG="$1"
    local BASE=$(basename "$LOG" .log)

    if [ ! -f "$LOG" ]; then
        return
    fi

    SIZE=$(stat -f%z "$LOG" 2>/dev/null || stat -c%s "$LOG" 2>/dev/null || echo 0)

    # Only rotate if over 2MB
    if [ "$SIZE" -lt 2097152 ]; then
        return
    fi

    # Compress current log with datestamp
    ARCHIVE="$DATA_DIR/${BASE}_${DATE}.log.gz"
    gzip -c "$LOG" > "$ARCHIVE"

    # Truncate the live log (don't delete — process still has it open)
    : > "$LOG"

    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Rotated $BASE (was $(( SIZE / 1024 ))KB) → $ARCHIVE" >> "$DATA_DIR/rotate.log"

    # Keep only 4 archives per log
    ls -t "$DATA_DIR/${BASE}_"*.log.gz 2>/dev/null | tail -n +5 | xargs rm -f 2>/dev/null
}

rotate_log "$DATA_DIR/autopilot.log"
rotate_log "$DATA_DIR/streamer.log"
rotate_log "$DATA_DIR/watchdog.log"
rotate_log "$DATA_DIR/chart_scanner.log"
rotate_log "$DATA_DIR/shadow_discovery.log"
rotate_log "$DATA_DIR/stream_discovery.log"
rotate_log "$DATA_DIR/coinversaa_discovery.log"
rotate_log "$DATA_DIR/pipeline_daily.log"
rotate_log "$DATA_DIR/pipeline_weekly.log"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Log rotation complete" >> "$DATA_DIR/rotate.log"
