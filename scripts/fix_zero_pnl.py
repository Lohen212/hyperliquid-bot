"""
Fix traders showing $0 PnL — resets and re-fetches closing fills for them.

Some traders have only opening fills (pnl=0) in the DB, usually because:
  - They were added before deep_fetcher ran
  - Their 2000-fill page was all opens

This script:
  1. Finds watchlist traders with pnl_all = 0 but trades > 0
  2. Clears their deep_fetched_at so deep_fetcher will re-fetch from scratch
  3. Runs deep_fetcher on only those traders
  4. Re-runs scorer

Run: python3 fix_zero_pnl.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import sqlite3
import time
from datetime import datetime, timezone

from db import get_connection, init_db
from deep_fetcher import fetch_all_fills, parse_fills, save_fills

HL_LAUNCH_MS = 1667260800000
CONCURRENCY  = 20


async def process_one(session, db_path, address, semaphore, stats):
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")

    fills = await fetch_all_fills(session, address, HL_LAUNCH_MS, semaphore)
    rows = parse_fills(address, fills)
    new = save_fills(conn, address, rows)

    stats["done"] += 1
    stats["new_fills"] += new
    conn.close()


async def run_fix():
    init_db()
    conn = get_connection()
    c = conn.cursor()

    # Find watchlist traders where all recorded trades have pnl=0 (only opening fills)
    c.execute("""
        SELECT DISTINCT w.address
        FROM watchlist w
        JOIN trader_scores ts ON w.address = ts.address
        WHERE ts.pnl_all = 0 OR ts.pnl_all IS NULL
    """)
    targets = [row[0] for row in c.fetchall()]

    if not targets:
        print("No zero-PnL traders found on watchlist. Nothing to fix.")
        conn.close()
        return

    print(f"Found {len(targets)} watchlist traders with $0 PnL. Re-fetching from scratch...")

    # Clear deep_fetched_at so we start fresh (delete existing trades too for clean slate)
    for addr in targets:
        c.execute("UPDATE traders SET deep_fetched_at=NULL WHERE address=?", (addr,))
        c.execute("DELETE FROM trades WHERE address=?", (addr,))
    conn.commit()
    conn.close()

    db_path = os.path.join(os.path.dirname(__file__), "..", "data", "trades.db")
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ttl_dns_cache=300)
    stats = {"done": 0, "new_fills": 0}

    start = time.time()
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [process_one(session, db_path, addr, semaphore, stats) for addr in targets]
        await asyncio.gather(*tasks)

    elapsed = time.time() - start
    print(f"\nDone in {elapsed:.1f}s — {stats['new_fills']:,} fills added across {stats['done']} traders.")

    if stats["new_fills"] > 0:
        print("\nRe-scoring...")
        from scorer import run_scorer
        run_scorer()


if __name__ == "__main__":
    asyncio.run(run_fix())
