"""
Coinversaa discovery — finds new Hyperliquid trader addresses from their 710K+ wallet database,
deep fetches full trade history for any we haven't seen before, then re-scores.

Run: python3 discover_coinversaa.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import itertools
import requests
import time
from datetime import datetime, timezone

from db import get_connection, init_db
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config import COINVERSAA_API_KEY, COINVERSAA_BASE_URL

COINVERSAA_BASE = COINVERSAA_BASE_URL
COINVERSAA_KEY  = COINVERSAA_API_KEY
HL_INFO_API     = "https://api.hyperliquid.xyz/info"
HL_LAUNCH_MS    = 1667260800000
CONCURRENCY     = 20
PAGE_LIMIT      = 2000


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def fetch_coinversaa_addresses():
    """Pull high-quality trader addresses from Coinversaa using a large filter grid."""
    headers = {"Accept": "application/json", "X-API-Key": COINVERSAA_KEY}
    all_addrs = set()

    # ── Hidden gems grid ──────────────────────────────────────────────────────
    # Key insight: maxTrades acts as a sliding window — capping at small values
    # forces low-volume traders to surface instead of the same high-volume ones
    # dominating every result. Each combo of (winRate, pnl, tradeBand) surfaces
    # a different slice of the 710K+ wallet database.
    win_rates   = ["55", "60", "65", "70", "75", "80", "85"]
    pnl_mins    = ["100", "500", "1000", "5000", "10000", "50000", "100000"]
    trade_bands = [
        ("1",    "10"),
        ("10",   "30"),
        ("30",   "100"),
        ("100",  "300"),
        ("300",  "1000"),
        ("1000", "5000"),
        ("5000", "100000"),
    ]

    gem_queries = [
        {"minWinRate": wr, "minPnl": pnl, "minTrades": lo, "maxTrades": hi, "limit": "100"}
        for wr, pnl, (lo, hi) in itertools.product(win_rates, pnl_mins, trade_bands)
    ]

    log(f"Running {len(gem_queries)} hidden gem queries across win-rate × PnL × trade-count grid...")
    rate_limit_hits = 0
    consecutive_429s = 0
    base_delay = 6.0  # seconds between queries — increases after rate limit hits

    for i, p in enumerate(gem_queries, 1):
        try:
            resp = requests.get(f"{COINVERSAA_BASE}/pulse/hidden-gems",
                headers=headers, params=p, timeout=30)

            if resp.status_code == 429:
                rate_limit_hits += 1
                consecutive_429s += 1
                # Adaptive backoff — wait longer and slow down base rate as hits accumulate
                wait = min(60 + consecutive_429s * 30, 180)
                base_delay = min(base_delay * 1.5, 20.0)
                log(f"  Rate limited at query {i}/{len(gem_queries)}, waiting {wait}s (base now {base_delay:.0f}s)...")
                time.sleep(wait)
                resp = requests.get(f"{COINVERSAA_BASE}/pulse/hidden-gems",
                    headers=headers, params=p, timeout=30)

            if resp.status_code == 200:
                consecutive_429s = 0  # reset on success
                traders = resp.json().get("traders", [])
                before = len(all_addrs)
                all_addrs |= {t["address"] for t in traders}
                new = len(all_addrs) - before
                if i % 50 == 0 or new > 0:
                    log(f"  [{i}/{len(gem_queries)}] unique so far: {len(all_addrs):,} (+{new} this query)")
        except Exception as e:
            log(f"  Query {i} failed: {e}")
        time.sleep(base_delay)

    log(f"Hidden gems done — {len(all_addrs):,} unique addresses ({rate_limit_hits} rate-limit hits)")

    # ── Leaderboard — multiple sorts × trade-count thresholds ────────────────
    leaderboard_queries = [
        {"sort": sort, "period": "allTime", "limit": "100", "minTrades": min_t}
        for sort    in ["winrate", "score", "risk-adjusted", "pnl"]
        for min_t   in ["1", "10", "30", "100", "300", "1000"]
    ]
    log(f"Running {len(leaderboard_queries)} leaderboard queries...")
    lb_consecutive_429s = 0
    lb_base_delay = 6.0
    for p in leaderboard_queries:
        try:
            resp = requests.get(f"{COINVERSAA_BASE}/pulse/leaderboard",
                headers=headers, params=p, timeout=30)
            if resp.status_code == 429:
                lb_consecutive_429s += 1
                wait = min(60 + lb_consecutive_429s * 30, 180)
                lb_base_delay = min(lb_base_delay * 1.5, 20.0)
                log(f"  Rate limited on leaderboard, waiting {wait}s...")
                time.sleep(wait)
                resp = requests.get(f"{COINVERSAA_BASE}/pulse/leaderboard",
                    headers=headers, params=p, timeout=30)
            if resp.status_code == 200:
                lb_consecutive_429s = 0
                traders = resp.json().get("traders", [])
                all_addrs |= {t["address"] for t in traders}
        except Exception as e:
            log(f"  Leaderboard query failed: {e}")
        time.sleep(lb_base_delay)

    log(f"Total unique addresses from Coinversaa: {len(all_addrs):,}")
    return all_addrs


def find_new_addresses(conn, all_addrs):
    c = conn.cursor()
    c.execute("SELECT address FROM traders")
    known = {row[0] for row in c.fetchall()}
    new = [a for a in all_addrs if a not in known]
    log(f"Already in DB: {len(known):,} | New to fetch: {len(new)}")
    return new


# ── Deep fetch ────────────────────────────────────────────────────────────────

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
                address, f.get("coin", ""), f.get("side", ""),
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


async def deep_fetch_all(addresses):
    if not addresses:
        return 0

    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2, ttl_dns_cache=300)
    total_new = 0
    batch_size = 50

    async with aiohttp.ClientSession(connector=connector) as session:
        for i in range(0, len(addresses), batch_size):
            batch = addresses[i:i + batch_size]
            tasks = [deep_fetch_address(session, addr, semaphore) for addr in batch]
            results = await asyncio.gather(*tasks)

            conn = get_connection()
            for address, fills in results:
                new = parse_and_save(conn, address, fills)
                total_new += new
            conn.close()

            done = min(i + batch_size, len(addresses))
            log(f"  {done}/{len(addresses)} fetched | {total_new:,} new fills")

    return total_new


def run_discovery():
    init_db()
    log("=" * 60)
    log("Coinversaa discovery started")

    log("Fetching addresses from Coinversaa...")
    all_addrs = fetch_coinversaa_addresses()

    conn = get_connection()
    new_addresses = find_new_addresses(conn, all_addrs)
    conn.close()

    if not new_addresses:
        log("No new addresses found — DB already up to date.")
    else:
        log(f"Deep fetching {len(new_addresses)} new wallets...")
        total_fills = asyncio.run(deep_fetch_all(new_addresses))
        log(f"Done — {total_fills:,} new fills added")

    log("Re-scoring all traders...")
    from scorer import run_scorer
    run_scorer()

    log("Discovery complete.")
    log("=" * 60)


if __name__ == "__main__":
    run_discovery()
