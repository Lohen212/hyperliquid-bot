"""
Shadow wallet discovery — finds wallets that co-trade with elite wallets.

When an elite wallet opens a position, other wallets opening the same coin
in the same direction within 5 minutes are "shadows". They may be in the
same trading group, following the same signal, or copying elite traders.

Wallets that consistently appear alongside multiple elite wallets across
multiple coins are the highest-signal candidates — they're almost certainly
operating from similar intelligence.

Run: python3 discover_shadows.py
Called automatically by the daily pipeline.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
from datetime import datetime, timezone, timedelta
from collections import defaultdict
from db import get_connection, init_db

HL_INFO_API  = "https://api.hyperliquid.xyz/info"
WINDOW_SECS  = 300    # ±5 minute co-trade window
LOOKBACK_DAYS = 30    # only look at elite trades from last 30 days
MIN_CO_OCC   = 3      # must co-trade with elites at least this many times to be fetched
FETCH_BATCH  = 50     # wallets to fetch fills for per run
CONCURRENCY  = 10

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "shadow_discovery.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def find_shadows(conn):
    """
    For each elite wallet trade in the lookback window, find other wallets
    that traded the same coin in the same direction within WINDOW_SECS.
    Returns dict: address -> {co_occurrences, unique_elites, unique_coins}
    """
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()

    # Get all elite wallet trades in the lookback window
    c.execute("""
        SELECT t.address, t.coin, t.side, t.open_time
        FROM trades t
        JOIN watchlist w ON w.address = t.address
        WHERE t.open_time > ?
          AND t.pnl != 0
          AND t.size > 0
    """, (cutoff,))
    elite_trades = c.fetchall()

    if not elite_trades:
        log("No elite trades found in lookback window.")
        return {}

    log(f"Scanning {len(elite_trades)} elite trades for shadows...")

    # Get all existing watchlist + already-fetched addresses to exclude
    c.execute("SELECT address FROM watchlist")
    exclude = {r[0] for r in c.fetchall()}
    c.execute("SELECT DISTINCT address FROM trades WHERE pnl != 0")
    exclude.update(r[0] for r in c.fetchall())

    shadows = defaultdict(lambda: {"co_occurrences": 0, "elites": set(), "coins": set()})

    for elite_addr, coin, side, open_time in elite_trades:
        # Find all wallets that traded same coin/direction within the window
        c.execute("""
            SELECT DISTINCT address FROM trades
            WHERE coin = ?
              AND side = ?
              AND open_time BETWEEN datetime(?, '-{} seconds') AND datetime(?, '+{} seconds')
              AND address != ?
              AND address NOT LIKE '0x0000000000000000000000000000000000000000'
        """.format(WINDOW_SECS, WINDOW_SECS), (coin, side, open_time, open_time, elite_addr))

        for (addr,) in c.fetchall():
            if addr in exclude:
                continue
            shadows[addr]["co_occurrences"] += 1
            shadows[addr]["elites"].add(elite_addr)
            shadows[addr]["coins"].add(coin)

    return shadows


def save_shadows(conn, shadows):
    """Upsert shadow candidates, update co-occurrence counts."""
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    for addr, data in shadows.items():
        c.execute("""
            INSERT INTO shadow_candidates
                (address, co_occurrences, unique_elites_matched, unique_coins_matched, first_seen, last_seen, fetched)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(address) DO UPDATE SET
                co_occurrences = co_occurrences + excluded.co_occurrences,
                unique_elites_matched = MAX(unique_elites_matched, excluded.unique_elites_matched),
                unique_coins_matched = MAX(unique_coins_matched, excluded.unique_coins_matched),
                last_seen = excluded.last_seen
        """, (
            addr,
            data["co_occurrences"],
            len(data["elites"]),
            len(data["coins"]),
            now, now
        ))
    conn.commit()
    log(f"Saved {len(shadows)} shadow candidates to DB.")


def get_fetch_queue(conn):
    """Get top unfetched shadows that meet the minimum co-occurrence threshold."""
    c = conn.cursor()
    c.execute("""
        SELECT address, co_occurrences, unique_elites_matched, unique_coins_matched
        FROM shadow_candidates
        WHERE fetched = 0 AND co_occurrences >= ?
        ORDER BY unique_elites_matched DESC, co_occurrences DESC
        LIMIT ?
    """, (MIN_CO_OCC, FETCH_BATCH))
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


def save_fills(conn, address, fills):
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
            total_trades=excluded.total_trades, winning_trades=excluded.winning_trades,
            win_rate=excluded.win_rate, avg_hold_seconds=excluded.avg_hold_seconds,
            total_pnl=excluded.total_pnl, last_updated=excluded.last_updated
    """, (address, len(trades), wins, win_rate, avg_hold, total_pnl, now))

    for t in trades:
        c.execute("""
            INSERT OR IGNORE INTO trades
            (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
            VALUES (:address, :coin, :side, :size, :entry_price, :exit_price, :pnl, :open_time, :close_time, :hold_seconds)
        """, t)

    c.execute("UPDATE shadow_candidates SET fetched=1 WHERE address=?", (address,))
    conn.commit()
    return total, wins, total_pnl


async def run_shadow_discovery():
    init_db()
    conn = get_connection()

    # Step 1 — scan elite trades and build shadow map
    shadows = find_shadows(conn)
    if not shadows:
        log("No shadows found.")
        conn.close()
        return

    save_shadows(conn, shadows)

    # Step 2 — fetch fills for top candidates crossing the threshold
    queue = get_fetch_queue(conn)
    if not queue:
        log(f"No shadow candidates with {MIN_CO_OCC}+ co-occurrences yet. Building data over time.")
        conn.close()
        return

    log(f"Fetching fills for {len(queue)} shadow candidates...")

    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    addresses = [r[0] for r in queue]

    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_fills(session, addr, semaphore) for addr in addresses]
        results = await asyncio.gather(*tasks)

    promising = 0
    for address, fills in results:
        total, wins, total_pnl = save_fills(conn, address, fills)
        if total >= 30:
            wr = wins / total * 100
            if wr >= 60:
                promising += 1
                # Find how many elites this shadow matched
                c = conn.cursor()
                c.execute("SELECT co_occurrences, unique_elites_matched FROM shadow_candidates WHERE address=?", (address,))
                row = c.fetchone()
                log(f"  PROMISING SHADOW: {address[:16]} | {total} trades | {wr:.1f}% WR | ${total_pnl:,.0f} PnL | {row[1]} elites matched")

    conn.close()
    log(f"Shadow discovery done — {len(addresses)} fetched, {promising} promising for watchlist.")


if __name__ == "__main__":
    asyncio.run(run_shadow_discovery())
