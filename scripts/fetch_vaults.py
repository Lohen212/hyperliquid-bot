"""
Vault scraper — discovers elite traders managing Hyperliquid vaults.

Vault managers are the highest signal-to-noise wallet source:
  - They manage real OPM (other people's money)
  - Their PnL is fully public — depositors have already vetted them
  - They don't appear on the regular leaderboard, so we're blind to them otherwise

Also scrapes the 7-day and 30-day leaderboards — surfaces recently hot wallets
that won't show up on the all-time list.

Run: python3 fetch_vaults.py
Safe to run alongside running processes — uses busy_timeout.
Add to weekly pipeline for ongoing discovery.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import requests
import time
from datetime import datetime, timezone
from db import get_connection, init_db

HL_INFO_API  = "https://api.hyperliquid.xyz/info"
HL_STATS_API = "https://stats-data.hyperliquid.xyz/Mainnet"
CONCURRENCY  = 15
LOG_PATH     = os.path.join(os.path.dirname(__file__), "..", "data", "vault_fetch.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


# ── Vault discovery ───────────────────────────────────────────────────────────

def fetch_vault_addresses():
    """Pull all vault addresses from the stats API."""
    addrs = []
    try:
        resp = requests.get(f"{HL_STATS_API}/vaults", timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            for item in data:
                if isinstance(item, dict):
                    addr = (item.get("address") or item.get("vaultAddress")
                            or item.get("vault"))
                    if addr and addr.startswith("0x"):
                        addrs.append(addr)
                elif isinstance(item, str) and item.startswith("0x"):
                    addrs.append(item)
            if addrs:
                log(f"Stats API: {len(addrs)} vault addresses found")
                return addrs
    except Exception as e:
        log(f"Stats API /vaults failed: {e}")

    # Fallback: try the info API directly
    try:
        resp = requests.post(HL_INFO_API, json={"type": "vaults"}, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                for item in data:
                    addr = item if isinstance(item, str) else item.get("address", "")
                    if addr.startswith("0x"):
                        addrs.append(addr)
                if addrs:
                    log(f"Info API fallback: {len(addrs)} vault addresses found")
                    return addrs
    except Exception as e:
        log(f"Info API /vaults fallback failed: {e}")

    return addrs


async def fetch_vault_detail_async(session, vault_addr, semaphore):
    """Get leader address, name, and equity for one vault."""
    async with semaphore:
        try:
            async with session.post(
                HL_INFO_API,
                json={"type": "vaultDetails", "vaultAddress": vault_addr},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    d = await resp.json()
                    leader = d.get("leader") or d.get("leaderAddress") or d.get("manager")
                    name   = d.get("name", "")
                    equity = float(d.get("vaultEquity", 0) or 0)
                    return vault_addr, leader, name, equity
        except Exception:
            pass
    return vault_addr, None, "", 0.0


# ── Short-window leaderboard ──────────────────────────────────────────────────

def fetch_window_leaderboard(window="week"):
    """
    Pull addresses from the 7-day or 30-day leaderboard.
    These surfaces wallets dominating *recent* market regimes.
    """
    addrs = []
    try:
        resp = requests.get(
            f"{HL_STATS_API}/leaderboard",
            params={"window": window},
            timeout=15,
        )
        if resp.status_code == 200:
            rows = resp.json().get("leaderboardRows", [])
            addrs = [r["ethAddress"] for r in rows if "ethAddress" in r]
            log(f"Leaderboard ({window}): {len(addrs)} addresses")
    except Exception as e:
        log(f"Leaderboard ({window}) failed: {e}")
    return addrs


# ── Fill fetching (reuses fetcher.py logic) ───────────────────────────────────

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
        except Exception:
            pass
    return address, []


def parse_fills(address, fills):
    trades = []
    for fill in fills:
        try:
            trades.append({
                "address":     address,
                "coin":        fill.get("coin", ""),
                "side":        fill.get("side", ""),
                "size":        float(fill.get("sz", 0)),
                "entry_price": float(fill.get("px", 0)),
                "exit_price":  float(fill.get("px", 0)),
                "pnl":         float(fill.get("closedPnl", 0)),
                "open_time":   datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat(),
                "close_time":  datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat(),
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
    return total, wins / total, sum(t["hold_seconds"] for t in trades) / total, sum(t["pnl"] for t in trades)


def save_trader(conn, address, trades, display_name=None):
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    total, win_rate, avg_hold, total_pnl = calc_stats(trades)
    c.execute("""
        INSERT INTO traders
            (address, display_name, total_trades, winning_trades, win_rate,
             avg_hold_seconds, total_pnl, last_updated, deep_fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(address) DO UPDATE SET
            display_name    = COALESCE(excluded.display_name, display_name),
            total_trades    = excluded.total_trades,
            winning_trades  = excluded.winning_trades,
            win_rate        = excluded.win_rate,
            avg_hold_seconds= excluded.avg_hold_seconds,
            total_pnl       = excluded.total_pnl,
            last_updated    = excluded.last_updated,
            deep_fetched_at = excluded.deep_fetched_at
    """, (address, display_name, total, int(total * win_rate),
          win_rate, avg_hold, total_pnl, now, now))
    for t in trades:
        c.execute("""
            INSERT OR IGNORE INTO trades
            (address, coin, side, size, entry_price, exit_price,
             pnl, open_time, close_time, hold_seconds)
            VALUES (:address, :coin, :side, :size, :entry_price, :exit_price,
                    :pnl, :open_time, :close_time, :hold_seconds)
        """, t)
    conn.commit()
    return total, win_rate


async def fetch_batch(addresses):
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_fills_async(session, addr, semaphore) for addr in addresses]
        return await asyncio.gather(*tasks)


async def fetch_vault_details_batch(vault_addrs):
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_vault_detail_async(session, v, semaphore) for v in vault_addrs]
        return await asyncio.gather(*tasks)


# ── Main ──────────────────────────────────────────────────────────────────────

def run():
    init_db()
    conn = get_connection()

    log("=" * 60)
    log("Vault + recent-leaderboard scraper starting")
    log("=" * 60)

    c = conn.cursor()
    c.execute("SELECT address FROM traders WHERE deep_fetched_at IS NOT NULL")
    already_fetched = {row[0] for row in c.fetchall()}
    log(f"Already have {len(already_fetched)} fetched addresses in DB")

    to_fetch = {}   # addr -> display_name label

    # ── Source 1: Vault managers ─────────────────────────────────────────────
    vault_addrs = fetch_vault_addresses()
    vault_leaders = []

    if vault_addrs:
        log(f"Resolving leaders for {len(vault_addrs)} vaults...")
        details = asyncio.run(fetch_vault_details_batch(vault_addrs))

        vaults = [(va, ldr, nm, eq) for va, ldr, nm, eq in details if ldr]
        vaults.sort(key=lambda x: x[3], reverse=True)  # largest vaults first

        log(f"Resolved {len(vaults)} vaults with known leaders")
        log("Top 15 vaults by equity:")
        for va, ldr, nm, eq in vaults[:15]:
            tag = " [NEW]" if ldr not in already_fetched else ""
            log(f"  {nm[:30]:<30}  ${eq:>12,.0f}  {ldr[:14]}...{tag}")

        for va, ldr, nm, eq in vaults:
            label = f"vault_mgr:{nm[:18]}"
            # fetch the vault's own trades too (vaults trade as a wallet)
            if va not in already_fetched:
                to_fetch[va] = f"vault:{nm[:20]}"
            if ldr not in already_fetched:
                to_fetch[ldr] = label
                vault_leaders.append(ldr)
    else:
        log("No vaults found — skipping vault source")

    # ── Source 2: 7-day leaderboard ──────────────────────────────────────────
    week_addrs = fetch_window_leaderboard("week")
    new_week = [a for a in week_addrs if a not in already_fetched and a not in to_fetch]
    for a in new_week:
        to_fetch[a] = "leaderboard:7d"
    log(f"7-day leaderboard: {len(new_week)} new addresses")

    # ── Source 3: 30-day leaderboard ─────────────────────────────────────────
    month_addrs = fetch_window_leaderboard("month")
    new_month = [a for a in month_addrs if a not in already_fetched and a not in to_fetch]
    for a in new_month:
        to_fetch[a] = "leaderboard:30d"
    log(f"30-day leaderboard: {len(new_month)} new addresses")

    if not to_fetch:
        log("Nothing new to fetch — all vault managers and recent leaders already in DB.")
        conn.close()
        return

    log(f"\nTotal to fetch: {len(to_fetch)} new addresses")
    log(f"  Vault managers/vaults: {len(vault_leaders)}")
    log(f"  7-day leaders:         {len(new_week)}")
    log(f"  30-day leaders:        {len(new_month)}")

    # ── Fetch fills in batches ────────────────────────────────────────────────
    addrs       = list(to_fetch.keys())
    batch_size  = 100
    total_batches = (len(addrs) + batch_size - 1) // batch_size
    total_saved = 0
    promising   = []
    start       = time.time()

    for i in range(0, len(addrs), batch_size):
        batch     = addrs[i:i + batch_size]
        batch_num = i // batch_size + 1
        log(f"Batch {batch_num}/{total_batches} ({len(batch)} addresses)...", )

        results = asyncio.run(fetch_batch(batch))
        for addr, fills in results:
            trades = parse_fills(addr, fills)
            name   = to_fetch.get(addr, "")
            total, wr = save_trader(conn, addr, trades, display_name=name)
            total_saved += 1
            if total >= 30 and wr >= 0.60:
                promising.append((addr, name, total, wr))

        elapsed = time.time() - start
        done    = i + len(batch)
        rate    = done / elapsed if elapsed > 0 else 1
        eta     = (len(addrs) - done) / rate
        log(f"  {done}/{len(addrs)} done | ETA {eta/60:.1f}m")

    # ── Summary ───────────────────────────────────────────────────────────────
    log("=" * 60)
    log(f"Done in {(time.time()-start)/60:.1f}m — {total_saved} addresses fetched")
    log(f"Promising (30+ trades, 60%+ WR): {len(promising)}")

    if promising:
        promising.sort(key=lambda x: x[3], reverse=True)
        log("\nTop promising wallets found:")
        log(f"  {'Source':<28} {'WR%':<7} {'Trades':<8} Address")
        log("  " + "-" * 65)
        for addr, name, total, wr in promising[:30]:
            log(f"  {name:<28} {wr*100:<7.0f} {total:<8} {addr}")

    log("\nNext step: run scorer.py to rank everyone including new wallets.")
    log("=" * 60)
    conn.close()


if __name__ == "__main__":
    run()
