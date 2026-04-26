"""
Specialist wallet discovery — mines our existing trade data for per-coin experts.

A specialist is a wallet that is *exceptional* on 1-2 specific coins but may not
have enough overall volume to pass the general scorer's 30-trade minimum.

Criteria for a specialist entry in the watchlist:
  - NOT already in watchlist (elite or rising)
  - ≥15 closed trades on a primary coin
  - ≥70% win rate on that coin
  - Primary coin represents ≥50% of all their closed trades (concentration test)
  - Positive PnL on that coin
  - Has traded in the last 90 days (active)
  - Profit factor on that coin ≥ 1.5 (winners outweigh losers by 50%)

Also pulls the top-ROI wallets from the weekly Hyperliquid leaderboard and
cross-checks with our DB to find high-performers we haven't seen yet.

Run: python3 discover_specialists.py
Safe to run alongside autopilot.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import requests
import time
from datetime import datetime, timezone, timedelta
from db import get_connection, init_db

HL_STATS_API = "https://stats-data.hyperliquid.xyz/Mainnet"
LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "specialist_discovery.log")

# Thresholds
MIN_COIN_TRADES      = 15      # minimum trades on their specialist coin
MIN_COIN_WR          = 0.70    # 70% win rate on that coin
MIN_COIN_CONC        = 0.50    # at least 50% of their trades on this coin
MIN_COIN_PF          = 1.5     # profit factor: wins_$ / losses_$
MIN_DAYS_ACTIVE      = 90      # must have traded in last 90 days
LEADERBOARD_TOP_ROI  = 200     # top N wallets by weekly ROI to check
MIN_LEADERBOARD_ROI  = 0.15    # minimum 15% weekly ROI to be interesting


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def fetch_leaderboard_top_roi(window="week", top_n=LEADERBOARD_TOP_ROI, min_roi=MIN_LEADERBOARD_ROI):
    """
    Pull top-ROI wallets from the Hyperliquid leaderboard.
    Returns list of (address, roi, pnl, account_value) tuples, sorted by ROI desc.
    """
    try:
        resp = requests.get(
            f"{HL_STATS_API}/leaderboard",
            params={"window": window},
            timeout=20,
        )
        if resp.status_code != 200:
            log(f"Leaderboard API returned {resp.status_code}")
            return []
        rows = resp.json().get("leaderboardRows", [])
        log(f"Leaderboard ({window}): {len(rows)} total rows")

        # Extract ROI from windowPerformances
        results = []
        for row in rows:
            addr = row.get("ethAddress", "")
            if not addr or not addr.startswith("0x"):
                continue
            acc_val = float(row.get("accountValue", 0) or 0)
            # Find the matching window performance
            for window_name, perf in (row.get("windowPerformances") or []):
                if window_name == window:
                    roi = float(perf.get("roi", 0) or 0)
                    pnl = float(perf.get("pnl", 0) or 0)
                    if roi >= min_roi:
                        results.append((addr, roi, pnl, acc_val))
                    break

        results.sort(key=lambda x: x[1], reverse=True)
        log(f"Leaderboard wallets with ROI ≥ {min_roi*100:.0f}%: {len(results)}")
        return results[:top_n]
    except Exception as e:
        log(f"Leaderboard fetch error: {e}")
        return []


def get_existing_watchlist(conn):
    """Return set of addresses already in watchlist."""
    c = conn.cursor()
    c.execute("SELECT address FROM watchlist")
    return {r[0] for r in c.fetchall()}


def find_specialists_from_db(conn, existing_watchlist):
    """
    Mine our trade history for wallets that are coin specialists
    but aren't in the watchlist yet.
    """
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=MIN_DAYS_ACTIVE)).isoformat()

    log("Scanning trade history for coin specialists...")

    # Step 1: Find wallets with concentrated coin expertise
    # First get coin-level stats for every wallet
    # Exclude @-prefixed coins — these are Hyperliquid spot trading pairs (e.g. @107 = HYPE/USDC spot).
    # Spot arb/market-making shows inflated WR but can't be replicated via perp copy trading.
    c.execute("""
        SELECT
            address,
            coin,
            COUNT(*) as coin_trades,
            ROUND(100.0 * SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) / COUNT(*), 1) as coin_wr,
            SUM(pnl) as coin_pnl,
            SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) as gross_wins,
            SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END) as gross_losses,
            MAX(open_time) as last_trade
        FROM trades
        WHERE pnl != 0
          AND coin NOT LIKE '@%'
        GROUP BY address, coin
        HAVING coin_trades >= ?
           AND coin_wr >= ?
           AND coin_pnl > 0
           AND gross_losses > 0
        ORDER BY coin_pnl DESC
    """, (MIN_COIN_TRADES, MIN_COIN_WR * 100))

    candidates_raw = c.fetchall()
    log(f"Raw candidates (≥{MIN_COIN_TRADES} trades, ≥{MIN_COIN_WR*100:.0f}% WR, +PnL): {len(candidates_raw)}")

    # Step 2: For each candidate, check total trade count for concentration test
    specialists = []
    seen_addresses = set()

    for addr, coin, coin_trades, coin_wr, coin_pnl, gross_wins, gross_losses, last_trade in candidates_raw:
        # Skip already in watchlist
        if addr in existing_watchlist:
            continue

        # Skip if recently active requirement not met
        if last_trade < cutoff:
            continue

        # Skip if same wallet already found as specialist on another coin
        # (pick the best coin for each wallet)
        if addr in seen_addresses:
            continue

        # Profit factor check
        pf = gross_wins / gross_losses if gross_losses > 0 else float('inf')
        if pf < MIN_COIN_PF:
            continue

        # Get total trades for this wallet
        c.execute("SELECT COUNT(*) FROM trades WHERE address=? AND pnl!=0", (addr,))
        total_trades = c.fetchone()[0]

        # Concentration check
        conc = coin_trades / total_trades if total_trades > 0 else 0
        if conc < MIN_COIN_CONC:
            continue

        specialists.append({
            "address":    addr,
            "coin":       coin,
            "coin_trades": coin_trades,
            "coin_wr":    coin_wr,
            "coin_pnl":   round(coin_pnl, 2),
            "pf":         round(pf, 2),
            "conc_pct":   round(conc * 100, 1),
            "last_trade": last_trade,
        })
        seen_addresses.add(addr)

    # Sort by coin_pnl descending
    specialists.sort(key=lambda x: x["coin_pnl"], reverse=True)
    log(f"Specialists found (passing all filters): {len(specialists)}")
    return specialists


def add_specialists_to_watchlist(conn, specialists):
    """Insert specialists into watchlist with specialist tier and specialist_coin tagged."""
    c = conn.cursor()
    added = 0
    now = datetime.now(timezone.utc).isoformat()

    for s in specialists:
        # Compute a simple score: WR * PF * log(trades) — gives specialists a meaningful ranking
        import math
        score = round((s["coin_wr"] / 100.0) * min(s["pf"], 10.0) * math.log(s["coin_trades"] + 1) * 10, 1)

        try:
            c.execute("""
                INSERT OR IGNORE INTO watchlist
                    (address, rank, score, added_at, tier, specialist_coin)
                VALUES (?, ?, ?, ?, 'specialist', ?)
            """, (s["address"], 9999, score, now, s["coin"]))
            if c.rowcount:
                added += 1
                log(f"  + {s['coin']:8s} specialist | {s['coin_wr']:.0f}% WR | PF {s['pf']:.1f} | "
                    f"{s['coin_trades']} trades | {s['conc_pct']:.0f}% conc | "
                    f"${s['coin_pnl']:,.0f} PnL | {s['address'][:10]}...")
        except Exception as e:
            log(f"  Insert error for {s['address'][:10]}: {e}")

    conn.commit()
    log(f"Added {added} new specialists to watchlist")
    return added


def check_leaderboard_new_wallets(conn, existing_watchlist):
    """
    Pull top ROI wallets from weekly leaderboard.
    Flag any we don't have in our traders table at all — those are new discoveries.
    """
    top_roi = fetch_leaderboard_top_roi("week")
    if not top_roi:
        return 0

    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    new_count = 0

    for addr, roi, pnl, acc_val in top_roi:
        if addr in existing_watchlist:
            continue

        # Check if in traders table already
        c.execute("SELECT address, deep_fetched_at FROM traders WHERE address=?", (addr,))
        row = c.fetchone()

        if not row:
            # Brand new wallet — add to traders table so deep fetcher will pick it up
            c.execute("""
                INSERT OR IGNORE INTO traders (address, last_updated)
                VALUES (?, ?)
            """, (addr, now))
            if c.rowcount:
                new_count += 1
        # If they're in traders but not watchlist, priority fetcher will get them
        # (they'll show up in Tier 2: new leaderboard additions)

    conn.commit()
    log(f"Leaderboard: added {new_count} brand-new high-ROI wallets to traders table")
    log(f"  (these will be deep-fetched by priority fetcher on next run)")
    return new_count


def run():
    init_db()
    conn = get_connection()
    log("=" * 60)
    log("Specialist discovery starting")

    existing_watchlist = get_existing_watchlist(conn)
    log(f"Existing watchlist: {len(existing_watchlist)} wallets")

    # Phase 1: Mine our own trade data for specialists
    specialists = find_specialists_from_db(conn, existing_watchlist)

    if specialists:
        log(f"\nTop 10 specialists found:")
        for s in specialists[:10]:
            log(f"  {s['coin']:8s} | {s['coin_wr']:.0f}% WR | "
                f"PF {s['pf']:.1f} | {s['coin_trades']} trades | "
                f"{s['conc_pct']:.0f}% conc | ${s['coin_pnl']:,.0f} | "
                f"{s['address'][:12]}...")
        added = add_specialists_to_watchlist(conn, specialists)
    else:
        log("No new specialists found in existing trade data")
        added = 0

    # Phase 2: Check weekly leaderboard for brand-new high-ROI wallets
    new_discoveries = check_leaderboard_new_wallets(conn, existing_watchlist)

    conn.close()
    log("=" * 60)
    log(f"Done — {added} specialists added to watchlist, "
        f"{new_discoveries} new high-ROI wallets queued for deep-fetch")
    log("Run scorer.py after deep-fetching to rank the new wallets.")
    log("=" * 60)


if __name__ == "__main__":
    run()
