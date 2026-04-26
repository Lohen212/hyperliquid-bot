"""
Weekly refresh — keeps the tracker current without re-fetching everything.

What it does each run:
  1. Pulls the latest leaderboard from Hyperliquid
  2. Finds any NEW wallet addresses not yet in our database
  3. Fetches initial + deep history for those new wallets only
  4. Re-runs the scorer to update all rankings

This is designed to run once a week automatically (via launchd).
New traders qualify for the leaderboard constantly, so weekly runs
ensure we never miss a rising star.

Run manually: python3 refresh.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import requests
import time
from datetime import datetime, timezone

from db import get_connection, init_db

HL_STATS_API  = "https://stats-data.hyperliquid.xyz/Mainnet"
HL_INFO_API   = "https://api.hyperliquid.xyz/info"
HL_LAUNCH_MS  = 1667260800000
CONCURRENCY   = 20
PAGE_LIMIT    = 2000

LOG = os.path.join(os.path.dirname(__file__), "..", "data", "refresh.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def fetch_leaderboard():
    resp = requests.get(f"{HL_STATS_API}/leaderboard", timeout=15)
    resp.raise_for_status()
    rows = resp.json().get("leaderboardRows", [])
    return [r["ethAddress"] for r in rows if "ethAddress" in r]


def find_new_addresses(conn, all_addresses):
    c = conn.cursor()
    c.execute("SELECT address FROM traders")
    known = {row[0] for row in c.fetchall()}
    return [a for a in all_addresses if a not in known]


# ── Fetch initial fills (most recent 2000) ────────────────────────────────────

async def fetch_recent_fills(session, address, semaphore):
    async with semaphore:
        try:
            async with session.post(
                HL_INFO_API,
                json={"type": "userFills", "user": address},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return address, data if isinstance(data, list) else []
        except Exception:
            pass
    return address, []


# ── Deep fetch all history for an address ────────────────────────────────────

async def deep_fetch_address(session, address, semaphore):
    fills = []
    cursor = HL_LAUNCH_MS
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
                    fills.extend(page)
                    if len(page) < PAGE_LIMIT:
                        break
                    cursor = page[-1]["time"] + 1
            except Exception:
                break
    return address, fills


def parse_and_save(conn, address, fills):
    c = conn.cursor()
    new = 0
    now = datetime.now(timezone.utc).isoformat()

    # Upsert trader record
    c.execute("""
        INSERT INTO traders (address, total_trades, winning_trades, win_rate,
            avg_hold_seconds, total_pnl, last_updated)
        VALUES (?, 0, 0, 0.0, 0.0, 0.0, ?)
        ON CONFLICT(address) DO UPDATE SET last_updated=excluded.last_updated
    """, (address, now))

    for f in fills:
        try:
            ts = datetime.fromtimestamp(f["time"] / 1000, tz=timezone.utc).isoformat()
            c.execute("""
                INSERT OR IGNORE INTO trades
                (address, coin, side, size, entry_price, exit_price, pnl,
                 open_time, close_time, hold_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                address, f.get("coin",""), f.get("side",""),
                float(f.get("sz", 0)), float(f.get("px", 0)),
                float(f.get("px", 0)), float(f.get("closedPnl", 0)),
                ts, ts, 0.0,
            ))
            new += c.rowcount
        except Exception:
            continue

    c.execute("UPDATE traders SET deep_fetched_at=? WHERE address=?", (now, address))
    conn.commit()
    return new


async def process_new_addresses(new_addresses):
    if not new_addresses:
        return 0

    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ttl_dns_cache=300)
    total_new_fills = 0
    batch_size = 200

    async with aiohttp.ClientSession(connector=connector) as session:
        for i in range(0, len(new_addresses), batch_size):
            batch = new_addresses[i:i + batch_size]
            tasks = [deep_fetch_address(session, addr, semaphore) for addr in batch]
            results = await asyncio.gather(*tasks)

            conn = get_connection()
            for address, fills in results:
                new = parse_and_save(conn, address, fills)
                total_new_fills += new
            conn.close()

            done = min(i + batch_size, len(new_addresses))
            log(f"  Processed {done}/{len(new_addresses)} new traders | {total_new_fills:,} new fills so far")

    return total_new_fills


def find_undeep_fetched(conn):
    """Find wallets discovered by the streamer that haven't been deep fetched yet."""
    c = conn.cursor()
    c.execute("SELECT address FROM traders WHERE deep_fetched_at IS NULL")
    return [row[0] for row in c.fetchall()]


def run_refresh():
    init_db()
    start = time.time()
    log("=" * 60)
    log("Weekly refresh started")

    # Step 1: Pull latest leaderboard
    log("Fetching leaderboard...")
    all_addresses = fetch_leaderboard()
    log(f"  Leaderboard has {len(all_addresses):,} traders")

    # Step 2: Find new leaderboard addresses not yet in DB
    conn = get_connection()
    new_addresses = find_new_addresses(conn, all_addresses)

    # Step 3: Find streamer-discovered wallets never deep fetched
    undeep = find_undeep_fetched(conn)
    conn.close()

    log(f"  New leaderboard traders: {len(new_addresses):,}")
    log(f"  Streamer-discovered wallets not yet deep fetched: {len(undeep):,}")

    # Step 4: Fetch full history for all new/unfetched wallets
    all_to_fetch = list(set(new_addresses + undeep))
    if all_to_fetch:
        log(f"Deep fetching {len(all_to_fetch):,} wallets...")
        new_fills = asyncio.run(process_new_addresses(all_to_fetch))
        log(f"  Done — {new_fills:,} new fills added")
    else:
        log("  All wallets up to date — nothing to fetch.")

    # Step 5: Coinversaa discovery — pull addresses from their 710K+ wallet database
    log("Running Coinversaa discovery...")
    from discover_coinversaa import fetch_coinversaa_addresses, deep_fetch_all, find_new_addresses as cvsa_find_new
    cvsa_addrs = fetch_coinversaa_addresses()
    conn = get_connection()
    cvsa_new = cvsa_find_new(conn, cvsa_addrs)
    conn.close()
    if cvsa_new:
        log(f"  {len(cvsa_new)} new Coinversaa wallets — deep fetching...")
        cvsa_fills = asyncio.run(deep_fetch_all(cvsa_new))
        log(f"  Done — {cvsa_fills:,} new fills added")
    else:
        log("  No new Coinversaa addresses.")

    # Step 6: Re-score everything
    log("Re-scoring all traders...")
    from scorer import run_scorer
    run_scorer()

    elapsed = time.time() - start
    log(f"Refresh complete in {elapsed/60:.1f} minutes.")
    log("=" * 60)


if __name__ == "__main__":
    run_refresh()
