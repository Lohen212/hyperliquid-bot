"""
Stream-sourced discovery — passive talent scout from live streamer data.

Every day the streamer sees thousands of wallets trading. This script finds
wallets that appear frequently in streamer data but whose fill history has
never been fetched. It fetches them in batches and saves them for scoring.

Wallets seen by the streamer have all pnl=0 in the trades table (streamer
doesn't know PnL). Wallets that went through the fetcher have pnl != 0
records. This distinction lets us find unfetched wallets cheaply.

Run: python3 discover_from_stream.py
Called automatically by the daily pipeline.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import time
from datetime import datetime, timezone
from db import get_connection, init_db

HL_INFO_API = "https://api.hyperliquid.xyz/info"
BATCH_SIZE  = 200    # wallets to fetch per run
MIN_SIGHTINGS = 10   # must have been seen at least this many times by the streamer
CONCURRENCY = 10

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "stream_discovery.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def get_candidates(conn):
    """Find wallets seen frequently by the streamer but never had fills fetched."""
    c = conn.cursor()
    c.execute("""
        SELECT address, COUNT(*) as sightings
        FROM trades
        WHERE pnl = 0
          AND address NOT IN (
              SELECT DISTINCT address FROM trades WHERE pnl != 0
          )
          AND address NOT IN (SELECT address FROM watchlist)
        GROUP BY address
        HAVING sightings >= ?
        ORDER BY sightings DESC
        LIMIT ?
    """, (MIN_SIGHTINGS, BATCH_SIZE))
    return c.fetchall()


async def fetch_fills(session, address, semaphore):
    async with semaphore:
        try:
            async with session.post(
                HL_INFO_API,
                json={"type": "userFills", "user": address},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status == 200:
                    return address, await resp.json()
                return address, []
        except Exception:
            return address, []


def parse_and_save(conn, address, fills):
    if not fills:
        return 0, 0, 0.0

    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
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

    closed = [t for t in trades if t["pnl"] != 0]
    total = len(closed)
    wins = sum(1 for t in closed if t["pnl"] > 0)
    win_rate = wins / total if total else 0
    total_pnl = sum(t["pnl"] for t in closed)
    avg_hold = sum(t["hold_seconds"] for t in trades) / len(trades) if trades else 0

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
    """, (address, len(trades), wins, win_rate, avg_hold, total_pnl, now))

    for t in trades:
        c.execute("""
            INSERT OR IGNORE INTO trades
            (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
            VALUES (:address, :coin, :side, :size, :entry_price, :exit_price, :pnl, :open_time, :close_time, :hold_seconds)
        """, t)

    conn.commit()
    return total, wins, total_pnl


async def run_discovery():
    init_db()
    conn = get_connection()

    candidates = get_candidates(conn)
    if not candidates:
        log("No new stream candidates to process.")
        conn.close()
        return 0

    log(f"Found {len(candidates)} stream candidates (top sightings: {candidates[0][1]}, min: {candidates[-1][1]})")

    addresses = [row[0] for row in candidates]
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)

    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_fills(session, addr, semaphore) for addr in addresses]
        results = await asyncio.gather(*tasks)

    promising = 0
    for address, fills in results:
        total, wins, total_pnl = parse_and_save(conn, address, fills)
        if total >= 30 and total > 0:
            wr = wins / total * 100
            if wr >= 60:
                promising += 1
                log(f"  PROMISING: {address[:16]} | {total} trades | {wr:.1f}% WR | ${total_pnl:,.0f} PnL")

    conn.close()
    log(f"Done — {len(addresses)} wallets fetched, {promising} look promising for watchlist.")
    return len(addresses)


if __name__ == "__main__":
    asyncio.run(run_discovery())
