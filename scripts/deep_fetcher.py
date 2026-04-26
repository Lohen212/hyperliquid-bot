"""
Deep historical fetcher — gets EVERY fill for EVERY trader back to Hyperliquid's
launch (November 2022), paginating 2000 fills at a time.

- Resumes where it left off if interrupted (tracks per-trader progress)
- 20 concurrent traders, pages fetched sequentially per trader
- Saves all new fills to DB; skips duplicates automatically
- Re-runs scorer automatically when done

Run: python3 deep_fetcher.py

Estimated time: 20-60 minutes depending on how many active traders exist.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import sqlite3
import time
from datetime import datetime, timezone

from db import get_connection, init_db

HL_INFO_API  = "https://api.hyperliquid.xyz/info"
HL_LAUNCH_MS = 1667260800000   # Nov 1, 2022 00:00 UTC
CONCURRENCY  = 20
PAGE_LIMIT   = 2000


# ── Fetch all fills for one address, paginating from start_ms forward ────────

async def fetch_all_fills(session, address, start_ms, semaphore):
    """
    Fetch every fill for `address` starting at `start_ms`.
    Returns list of all fills across all pages.
    """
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


# ── Parse raw fills into DB rows ─────────────────────────────────────────────

def parse_fills(address, fills):
    rows = []
    for f in fills:
        try:
            ts = datetime.fromtimestamp(f["time"] / 1000, tz=timezone.utc).isoformat()
            rows.append({
                "address":     address,
                "coin":        f.get("coin", ""),
                "side":        f.get("side", ""),
                "size":        float(f.get("sz", 0)),
                "entry_price": float(f.get("px", 0)),
                "exit_price":  float(f.get("px", 0)),
                "pnl":         float(f.get("closedPnl", 0)),
                "open_time":   ts,
                "close_time":  ts,
                "hold_seconds": 0.0,
            })
        except (KeyError, ValueError, TypeError):
            continue
    return rows


def save_fills(conn, address, rows):
    c = conn.cursor()
    new = 0
    for r in rows:
        try:
            c.execute("""
                INSERT OR IGNORE INTO trades
                (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
                VALUES (:address, :coin, :side, :size, :entry_price, :exit_price, :pnl, :open_time, :close_time, :hold_seconds)
            """, r)
            new += c.rowcount
        except Exception:
            continue

    now = datetime.now(timezone.utc).isoformat()
    c.execute("UPDATE traders SET deep_fetched_at=? WHERE address=?", (now, address))
    conn.commit()
    return new


# ── Figure out where to start fetching for each trader ───────────────────────

def get_fetch_start(conn, address):
    """
    If already deep-fetched, return None (skip).
    If we have some data, start from just before the earliest fill we have.
    Otherwise start from Hyperliquid launch.
    """
    c = conn.cursor()
    c.execute("SELECT deep_fetched_at FROM traders WHERE address=?", (address,))
    row = c.fetchone()
    if row and row[0]:
        return None  # already done

    # Find our earliest stored fill
    c.execute("SELECT MIN(open_time) FROM trades WHERE address=?", (address,))
    row = c.fetchone()
    if row and row[0]:
        try:
            earliest = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
            # Start 24h before our earliest to catch anything missed
            start_ms = int(earliest.timestamp() * 1000) - 86_400_000
            # But never go earlier than launch
            return max(start_ms, HL_LAUNCH_MS)
        except Exception:
            pass
    return HL_LAUNCH_MS


# ── Process one trader ────────────────────────────────────────────────────────

async def process_trader(session, conn_path, address, semaphore, stats):
    conn = sqlite3.connect(conn_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")

    start_ms = get_fetch_start(conn, address)
    if start_ms is None:
        stats["skipped"] += 1
        conn.close()
        return

    fills = await fetch_all_fills(session, address, start_ms, semaphore)
    rows = parse_fills(address, fills)
    new = save_fills(conn, address, rows)

    stats["done"] += 1
    stats["new_fills"] += new
    if new > 0:
        stats["traders_with_new"] += 1

    conn.close()


# ── Main ──────────────────────────────────────────────────────────────────────

async def run_deep_fetch():
    init_db()
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT address FROM traders ORDER BY address")
    all_addresses = [row[0] for row in c.fetchall()]
    conn.close()

    total = len(all_addresses)
    print(f"Deep fetching {total:,} traders from Nov 2022 to today...")
    print(f"Concurrency: {CONCURRENCY} | Resumable: yes\n")

    stats = {"done": 0, "skipped": 0, "new_fills": 0, "traders_with_new": 0}
    db_path = os.path.join(os.path.dirname(__file__), "..", "data", "trades.db")

    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ttl_dns_cache=300)

    start_time = time.time()
    batch_size = 500

    async with aiohttp.ClientSession(connector=connector) as session:
        for i in range(0, total, batch_size):
            batch = all_addresses[i:i + batch_size]
            tasks = [process_trader(session, db_path, addr, semaphore, stats) for addr in batch]
            await asyncio.gather(*tasks)

            elapsed = time.time() - start_time
            done_total = stats["done"] + stats["skipped"]
            rate = done_total / elapsed if elapsed > 0 else 1
            eta_s = (total - done_total) / rate if rate > 0 else 0

            print(
                f"  {done_total:>6,}/{total:,} | "
                f"New fills: {stats['new_fills']:,} | "
                f"Traders with new data: {stats['traders_with_new']:,} | "
                f"ETA: {eta_s/60:.1f}m",
                flush=True,
            )

    elapsed = time.time() - start_time
    print(f"\n{'='*70}")
    print(f"Deep fetch complete in {elapsed/60:.1f} minutes.")
    print(f"  Total traders processed : {stats['done']:,}")
    print(f"  Traders already done    : {stats['skipped']:,}")
    print(f"  Traders with new data   : {stats['traders_with_new']:,}")
    print(f"  New fills added         : {stats['new_fills']:,}")
    print(f"{'='*70}")

    # Auto re-run scorer with all the new data
    if stats["new_fills"] > 0:
        print("\nRe-scoring all traders with new data...")
        from scorer import run_scorer
        run_scorer()


def main():
    asyncio.run(run_deep_fetch())


if __name__ == "__main__":
    main()
