"""
WAL Watchdog — prevents the SQLite WAL file from growing out of control.

Root cause of the disk crisis: the WAL file grew to 37 GB because
long-running readers blocked the automatic checkpoint.  This script
runs every 30 minutes via cron and forces a TRUNCATE checkpoint
whenever the WAL exceeds the warning threshold.

Thresholds:
  WARNING  > 200 MB  — log a warning, try soft checkpoint
  CRITICAL > 500 MB  — force TRUNCATE checkpoint (blocks briefly)
  DANGER   > 1 GB    — force TRUNCATE + alert loudly in log

Run: python3 wal_watchdog.py
Scheduled: every 30 min via cron (see cron_setup.sh)
"""

import os
import sys
import sqlite3
from datetime import datetime

sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR   = os.path.join(SCRIPT_DIR, "..", "data")
DB_PATH    = os.path.join(DATA_DIR, "trades.db")
WAL_PATH   = DB_PATH + "-wal"
LOG_PATH   = os.path.join(DATA_DIR, "wal_watchdog.log")

WARN_MB     = 200
CRITICAL_MB = 500
DANGER_MB   = 1024


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def wal_size_mb():
    try:
        return os.path.getsize(WAL_PATH) / 1024 / 1024
    except FileNotFoundError:
        return 0.0


def checkpoint(mode="PASSIVE"):
    """
    Run a WAL checkpoint.
    PASSIVE  — doesn't block writers, checkpoints what it can
    FULL     — waits for readers to finish, then checkpoints all
    TRUNCATE — like FULL but also truncates the WAL file to 0 bytes
    """
    try:
        conn = sqlite3.connect(DB_PATH, timeout=60)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        result = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        conn.close()
        # result = (busy, log_pages, checkpointed_pages)
        return result
    except Exception as e:
        log(f"Checkpoint error: {e}")
        return None


def run():
    size = wal_size_mb()

    if size == 0:
        # WAL is empty or doesn't exist — nothing to do, silent exit
        return

    if size < WARN_MB:
        # Healthy — silent exit (no log spam)
        return

    if size >= DANGER_MB:
        log(f"DANGER: WAL is {size:.0f} MB — forcing TRUNCATE checkpoint")
        result = checkpoint("TRUNCATE")
        log(f"DANGER checkpoint result: {result}")
        new_size = wal_size_mb()
        log(f"WAL after TRUNCATE: {new_size:.1f} MB")
        if new_size > WARN_MB:
            log("WARNING: WAL still large after TRUNCATE — readers may be holding a snapshot")

    elif size >= CRITICAL_MB:
        log(f"CRITICAL: WAL is {size:.0f} MB — forcing TRUNCATE checkpoint")
        result = checkpoint("TRUNCATE")
        new_size = wal_size_mb()
        log(f"WAL: {size:.0f} MB → {new_size:.1f} MB  (result: {result})")

    else:
        # Between WARN and CRITICAL — try a soft checkpoint first
        log(f"WARNING: WAL is {size:.0f} MB — running PASSIVE checkpoint")
        result = checkpoint("PASSIVE")
        new_size = wal_size_mb()
        log(f"WAL: {size:.0f} MB → {new_size:.1f} MB  (result: {result})")
        # If soft didn't help much, escalate
        if new_size > CRITICAL_MB:
            log("Soft checkpoint insufficient — escalating to TRUNCATE")
            result = checkpoint("TRUNCATE")
            new_size = wal_size_mb()
            log(f"WAL after TRUNCATE: {new_size:.1f} MB  (result: {result})")


if __name__ == "__main__":
    run()
