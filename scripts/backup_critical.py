"""
Smart DB backup — exports only the irreplaceable tables to a small file.

The raw `trades` and `traders` tables (13M+ rows, 7+ GB) can be re-fetched
from Hyperliquid's API.  Everything else is unique and must be preserved:

  - watchlist           — your curated trader list
  - trader_scores       — scoring / ranking data
  - paper_trades        — full trading history
  - virtual_wallet      — balance & equity state
  - equity_curve        — balance over time
  - signals             — detected signals
  - pattern_stats       — pattern win rates
  - learned_thresholds  — bot's self-tuned filters
  - learned_combos      — indicator combo win rates
  - learner_log         — what changed and why
  - coin_profiles       — per-coin playbooks
  - chart_snapshots     — last 180 days (ML training data)
  - wallet_chart_snapshots — last 180 days

Result: ~30-80 MB backup vs 8 GB full copy.
Keeps last 14 daily backups (rolling window).

Run: python3 backup_critical.py
Scheduled: daily via cron (see cron_setup.sh)
"""

import os
import sys
import sqlite3
import shutil
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR    = os.path.join(SCRIPT_DIR, "..", "data")
BACKUP_DIR  = os.path.join(DATA_DIR, "backups")
DB_PATH     = os.path.join(DATA_DIR, "trades.db")
LOG_PATH    = os.path.join(DATA_DIR, "backup.log")
KEEP_DAYS   = 14

# Tables to copy in full
FULL_TABLES = [
    "watchlist",
    "trader_scores",
    "paper_trades",
    "virtual_wallet",
    "equity_curve",
    "signals",
    "pattern_stats",
    "learned_thresholds",
    "learned_combos",
    "learner_log",
    "coin_profiles",
    "shadow_candidates",
]

# Tables to copy only recent rows (180 days) to keep size manageable
WINDOWED_TABLES = {
    "chart_snapshots":         ("recorded_at", 180),
    "wallet_chart_snapshots":  ("recorded_at", 180),
    "chart_signals":           ("triggered_at", 90),
}


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def table_exists(conn, table):
    r = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return r[0] > 0


def backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)

    date_str  = datetime.now().strftime("%Y-%m-%d_%H%M")
    dest_path = os.path.join(BACKUP_DIR, f"critical_{date_str}.db")

    log("=" * 55)
    log(f"Smart backup starting → {os.path.basename(dest_path)}")

    src = sqlite3.connect(DB_PATH, timeout=30)
    src.execute("PRAGMA journal_mode=WAL")
    dst = sqlite3.connect(dest_path, timeout=30)
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA synchronous=NORMAL")

    cutoff_180 = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    cutoff_90  = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()

    total_rows = 0

    # --- Full tables ---
    for table in FULL_TABLES:
        if not table_exists(src, table):
            continue
        # Copy schema
        schema = src.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not schema or not schema[0]:
            continue
        try:
            dst.execute(schema[0])
        except Exception:
            pass  # table already exists in dst

        rows = src.execute(f"SELECT * FROM {table}").fetchall()
        if rows:
            cols = len(rows[0])
            placeholders = ",".join(["?"] * cols)
            dst.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({placeholders})", rows)
        total_rows += len(rows)
        log(f"  {table:30s} {len(rows):>7,} rows")

    # --- Windowed tables ---
    for table, (time_col, days) in WINDOWED_TABLES.items():
        if not table_exists(src, table):
            continue
        schema = src.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not schema or not schema[0]:
            continue
        try:
            dst.execute(schema[0])
        except Exception:
            pass

        cutoff = cutoff_180 if days == 180 else cutoff_90
        rows = src.execute(
            f"SELECT * FROM {table} WHERE {time_col} >= ?", (cutoff,)
        ).fetchall()
        if rows:
            cols = len(rows[0])
            placeholders = ",".join(["?"] * cols)
            dst.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({placeholders})", rows)
        total_rows += len(rows)
        log(f"  {table:30s} {len(rows):>7,} rows  (last {days}d)")

    dst.commit()
    src.close()
    dst.close()

    size_mb = os.path.getsize(dest_path) / 1024 / 1024
    log(f"Backup complete: {total_rows:,} total rows | {size_mb:.1f} MB")

    # --- Rotate: keep only last KEEP_DAYS backups ---
    backups = sorted(
        [f for f in os.listdir(BACKUP_DIR) if f.startswith("critical_") and f.endswith(".db")]
    )
    while len(backups) > KEEP_DAYS:
        old = os.path.join(BACKUP_DIR, backups.pop(0))
        os.remove(old)
        log(f"  Rotated out old backup: {os.path.basename(old)}")

    log(f"Backups on disk: {len(backups)}")
    log("=" * 55)


if __name__ == "__main__":
    backup()
