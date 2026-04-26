"""
Bulk historical fetcher for all Hyperliquid traders.
- Pulls all ~34K+ addresses from the leaderboard
- Fetches fills concurrently (20 workers) with resume support
- Run: python3 fetcher.py
"""

import sys
import os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import sqlite3
import time
import requests
from datetime import datetime, timezone
from db import get_connection, init_db

HL_INFO_API = "https://api.hyperliquid.xyz/info"
HL_STATS_API = "https://stats-data.hyperliquid.xyz/Mainnet"
CONCURRENCY = 20


def fetch_leaderboard_addresses():
    resp = requests.get(f"{HL_STATS_API}/leaderboard", timeout=15)
    resp.raise_for_status()
    rows = resp.json().get("leaderboardRows", [])
    addresses = [row["ethAddress"] for row in rows if "ethAddress" in row]
    print(f"Leaderboard: {len(addresses)} addresses found.")
    return addresses


def get_pending_addresses(conn, all_addresses):
    """Return addresses not yet fetched."""
    c = conn.cursor()
    c.execute("SELECT address FROM traders")
    done = {row[0] for row in c.fetchall()}
    pending = [a for a in all_addresses if a not in done]
    print(f"Pending: {len(pending)} | Already fetched: {len(done)}")
    return pending


async def fetch_fills_async(session, address, semaphore):
    async with semaphore:
        try:
            async with session.post(
                HL_INFO_API,
                json={"type": "userFills", "user": address},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    return address, await resp.json()
                return address, []
        except Exception:
            return address, []


def parse_fills(address, fills):
    trades = []
    for fill in fills:
        try:
            trades.append({
                "address": address,
                "coin": fill.get("coin", ""),
                "side": fill.get("side", ""),
                "size": float(fill.get("sz", 0)),
                "entry_price": float(fill.get("px", 0)),
                "exit_price": float(fill.get("px", 0)),
                "pnl": float(fill.get("closedPnl", 0)),
                "open_time": datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat(),
                "close_time": datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat(),
                "hold_seconds": 0.0,
            })
        except (KeyError, ValueError, TypeError):
            continue
    return trades


def calc_stats(trades):
    total = len(trades)
    if total == 0:
        return 0, 0.0, 0.0, 0.0
    wins = sum(1 for t in trades if t["pnl"] > 0)
    win_rate = wins / total
    avg_hold = sum(t["hold_seconds"] for t in trades) / total
    total_pnl = sum(t["pnl"] for t in trades)
    return total, win_rate, avg_hold, total_pnl


def save_batch(conn, results):
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    for address, trades in results:
        total, win_rate, avg_hold, total_pnl = calc_stats(trades)
        c.execute("""
            INSERT INTO traders (address, total_trades, winning_trades, win_rate, avg_hold_seconds, total_pnl, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(address) DO UPDATE SET
                total_trades=excluded.total_trades,
                winning_trades=excluded.winning_trades,
                win_rate=excluded.win_rate,
                avg_hold_seconds=excluded.avg_hold_seconds,
                total_pnl=excluded.total_pnl,
                last_updated=excluded.last_updated
        """, (address, total, int(total * win_rate), win_rate, avg_hold, total_pnl, now))
        for t in trades:
            c.execute("""
                INSERT OR IGNORE INTO trades
                (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
                VALUES (:address, :coin, :side, :size, :entry_price, :exit_price, :pnl, :open_time, :close_time, :hold_seconds)
            """, t)
    conn.commit()


async def run_batch(addresses):
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_fills_async(session, addr, semaphore) for addr in addresses]
        return await asyncio.gather(*tasks)


def run_fetch():
    init_db()
    conn = get_connection()

    all_addresses = fetch_leaderboard_addresses()
    pending = get_pending_addresses(conn, all_addresses)

    if not pending:
        print("All addresses already fetched.")
        conn.close()
        return

    batch_size = 200
    total_batches = (len(pending) + batch_size - 1) // batch_size
    start = time.time()

    for i in range(0, len(pending), batch_size):
        batch = pending[i:i + batch_size]
        batch_num = i // batch_size + 1
        print(f"Batch {batch_num}/{total_batches} ({len(batch)} addresses)...", end=" ", flush=True)

        raw_results = asyncio.run(run_batch(batch))

        parsed = [(addr, parse_fills(addr, fills)) for addr, fills in raw_results]
        save_batch(conn, parsed)

        elapsed = time.time() - start
        done = i + len(batch)
        rate = done / elapsed
        eta = (len(pending) - done) / rate if rate > 0 else 0
        print(f"done. {done}/{len(pending)} | ETA: {eta/60:.1f}m")

    conn.close()
    print(f"\nFetch complete. Total time: {(time.time()-start)/60:.1f}m")


if __name__ == "__main__":
    run_fetch()
