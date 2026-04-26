"""
Priority fetcher — deep-fetches the highest-value unfetched wallets first.

Priority order:
  1. Watchlist wallets not yet deep-fetched (elite/rising/specialist)
  2. Recent leaderboard additions (last 24h, not yet fetched)
  3. High-frequency stream wallets (seen 50+ times, never fetched)

Capped at MAX_TARGETS per run to keep runtime under ~30 min.
Safe to run alongside autopilot — uses busy_timeout.

Run: python3 fetch_priority.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import time
from datetime import datetime, timezone

from db import get_connection, init_db

HL_INFO_API  = "https://api.hyperliquid.xyz/info"
HL_LAUNCH_MS = 1667260800000
CONCURRENCY  = 20
PAGE_LIMIT   = 2000
MAX_TARGETS  = 300   # cap per run — keeps runtime ~20-40 min

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "fetch_priority.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def get_priority_addresses(conn):
    c = conn.cursor()
    seen = set()
    priority = []

    # Tier 1 — watchlist wallets never deep-fetched (highest value)
    c.execute("""
        SELECT w.address, w.tier, w.score
        FROM watchlist w
        JOIN traders t ON w.address = t.address
        WHERE t.deep_fetched_at IS NULL
        ORDER BY w.score DESC
    """)
    for addr, tier, score in c.fetchall():
        if addr not in seen:
            priority.append((addr, f"watchlist:{tier}"))
            seen.add(addr)

    # Tier 2 — new leaderboard wallets added in last 24h, never deep-fetched
    c.execute("""
        SELECT address FROM traders
        WHERE deep_fetched_at IS NULL
          AND last_updated >= datetime('now', '-24 hours')
          AND address NOT IN (SELECT DISTINCT address FROM trades WHERE pnl != 0)
        ORDER BY last_updated DESC
        LIMIT 200
    """)
    for (addr,) in c.fetchall():
        if addr not in seen:
            priority.append((addr, "leaderboard:new"))
            seen.add(addr)

    # Tier 3 — high-frequency stream wallets (seen 50+ times, never fetched)
    c.execute("""
        SELECT address, COUNT(*) as sightings
        FROM trades
        WHERE pnl = 0
          AND address NOT IN (SELECT DISTINCT address FROM trades WHERE pnl != 0)
        GROUP BY address
        HAVING sightings >= 50
        ORDER BY sightings DESC
        LIMIT 100
    """)
    for addr, sightings in c.fetchall():
        if addr not in seen:
            priority.append((addr, f"stream:{sightings}x"))
            seen.add(addr)

    return priority[:MAX_TARGETS]


async def fetch_all_fills(session, address, start_ms, semaphore):
    all_fills = []
    cursor = start_ms
    async with semaphore:
        while True:
            try:
                async with session.post(
                    HL_INFO_API,
                    json={"type": "userFillsByTime", "user": address, "startTime": cursor},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        break
                    page = await resp.json()
                    if not isinstance(page, list) or len(page) == 0:
                        break
                    all_fills.extend(page)
                    if len(page) < PAGE_LIMIT:
                        break
                    cursor = page[-1]["time"] + 1
            except Exception:
                break
    return all_fills


async def process_trader(session, db_path, address, source, semaphore, stats):
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    c = conn.cursor()

    # Resume from last known fill
    c.execute("SELECT MIN(open_time) FROM trades WHERE address=?", (address,))
    row = c.fetchone()
    start_ms = HL_LAUNCH_MS
    if row and row[0]:
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
            start_ms = int(dt.timestamp() * 1000)
        except Exception:
            pass

    fills = await fetch_all_fills(session, address, start_ms, semaphore)

    new_count = 0
    for fill in fills:
        try:
            coin       = fill.get("coin", "")
            side       = fill.get("side", "")
            size       = float(fill.get("sz", 0))
            px         = float(fill.get("px", 0))
            pnl_val    = float(fill.get("closedPnl", 0))
            open_time  = datetime.fromtimestamp(
                fill["time"] / 1000, tz=timezone.utc
            ).isoformat()

            c.execute("""
                INSERT OR IGNORE INTO trades
                (address, coin, side, size, entry_price, pnl, open_time)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (address, coin, side, size, px, pnl_val, open_time))
            if c.rowcount:
                new_count += 1
        except Exception:
            continue

    now = datetime.now(timezone.utc).isoformat()
    c.execute("UPDATE traders SET deep_fetched_at=? WHERE address=?", (now, address))
    conn.commit()
    conn.close()

    stats["done"] += 1
    if new_count:
        stats["new_fills"] += new_count
        stats["traders_with_new"] += 1

    return new_count


async def run():
    init_db()
    conn = get_connection()
    targets = get_priority_addresses(conn)
    conn.close()

    if not targets:
        log("No unfetched priority wallets found.")
        return

    log(f"Priority fetch: {len(targets)} wallets")
    tier_counts = {}
    for _, source in targets:
        tier = source.split(":")[0]
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
    for tier, count in sorted(tier_counts.items()):
        log(f"  {tier}: {count}")

    db_path = os.path.join(os.path.dirname(__file__), "..", "data", "trades.db")
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ttl_dns_cache=300)
    stats = {"done": 0, "new_fills": 0, "traders_with_new": 0}
    start_time = time.time()

    async with aiohttp.ClientSession(connector=connector) as session:
        batch_size = 100
        for i in range(0, len(targets), batch_size):
            batch = targets[i:i + batch_size]
            tasks = [
                process_trader(session, db_path, addr, source, semaphore, stats)
                for addr, source in batch
            ]
            await asyncio.gather(*tasks)

            elapsed = time.time() - start_time
            done = stats["done"]
            rate = done / elapsed if elapsed > 0 else 1
            eta = (len(targets) - done) / rate if rate > 0 else 0
            log(f"  {done}/{len(targets)} | new fills: {stats['new_fills']:,} | "
                f"traders with data: {stats['traders_with_new']} | ETA {eta/60:.1f}m")

    elapsed = time.time() - start_time
    log("=" * 60)
    log(f"Done in {elapsed/60:.1f}m — {stats['new_fills']:,} new fills across "
        f"{stats['traders_with_new']} wallets")
    log("Run scorer.py to rank the new wallets.")
    log("=" * 60)


if __name__ == "__main__":
    asyncio.run(run())
