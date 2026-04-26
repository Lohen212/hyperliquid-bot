"""
Live open positions fetcher — gets current holdings and account balances
for all watchlist traders via Hyperliquid's clearinghouseState API.

Returns:
  - Open positions per trader (coin, size, entry price, unrealized PnL)
  - Account equity per trader
  - Consensus view: which coins multiple top traders are holding right now

Can be imported by the dashboard or run standalone.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import requests
import concurrent.futures
from datetime import datetime, timezone

HL_INFO_API = "https://api.hyperliquid.xyz/info"
FETCH_WORKERS = 20   # concurrent HTTP threads


def fetch_state(address):
    """Fetch clearinghouseState for one address. Returns (address, data) or (address, None)."""
    try:
        resp = requests.post(
            HL_INFO_API,
            json={"type": "clearinghouseState", "user": address},
            timeout=8,
        )
        if resp.status_code == 200:
            return address, resp.json()
    except Exception:
        pass
    return address, None


def parse_state(address, rank, data):
    """
    Pull positions and account summary out of a clearinghouseState response.
    Returns (positions_list, account_dict).
    """
    if not data:
        return [], {}

    positions = []
    for entry in data.get("assetPositions", []):
        pos = entry.get("position", {})
        try:
            size = float(pos.get("szi", 0))
            if size == 0:
                continue
            entry_px    = float(pos.get("entryPx") or 0)
            unreal_pnl  = float(pos.get("unrealizedPnl") or 0)
            pos_value   = float(pos.get("positionValue") or 0)
            liq_px      = pos.get("liquidationPx")
            liq_px      = float(liq_px) if liq_px else None
            direction   = "LONG" if size > 0 else "SHORT"

            lev = pos.get("leverage", {})
            positions.append({
                "address":      address,
                "rank":         rank,
                "coin":         pos.get("coin", ""),
                "direction":    direction,
                "size":         abs(size),
                "entry_px":     entry_px,
                "pos_value":    pos_value,
                "unreal_pnl":   unreal_pnl,
                "liq_px":       liq_px,
                "leverage":     int(lev.get("value", 1)),
                "lev_type":     lev.get("type", "cross"),
                "roe":          float(pos.get("returnOnEquity") or 0),
            })
        except (ValueError, TypeError):
            continue

    margin = data.get("marginSummary", {})
    account = {
        "address":        address,
        "rank":           rank,
        "account_value":  float(margin.get("accountValue") or 0),
        "margin_used":    float(margin.get("totalMarginUsed") or 0),
        "total_position": float(margin.get("totalNtlPos") or 0),
        "withdrawable":   float(data.get("withdrawable") or 0),
        "open_positions": 0,  # filled in below
    }
    account["open_positions"] = len(positions)
    return positions, account


def fetch_all_positions(watchlist):
    """
    Fetch positions for all traders in watchlist dict {address: rank}.
    Returns (all_positions, all_accounts, fetched_at).
    """
    all_positions = []
    all_accounts  = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        futures = {pool.submit(fetch_state, addr): (addr, rank) for addr, rank in watchlist.items()}
        for future in concurrent.futures.as_completed(futures):
            addr, rank = futures[future]
            _, data = future.result()
            positions, account = parse_state(addr, rank, data)
            all_positions.extend(positions)
            if account:
                all_accounts.append(account)

    fetched_at = datetime.now(timezone.utc).isoformat()
    return all_positions, all_accounts, fetched_at


def position_consensus(positions):
    """
    Group open positions by (coin, direction).
    Returns list of dicts sorted by number of traders holding, then avg rank.
    """
    groups = {}
    for p in positions:
        key = (p["coin"], p["direction"])
        if key not in groups:
            groups[key] = []
        groups[key].append(p)

    result = []
    for (coin, direction), entries in groups.items():
        result.append({
            "coin":         coin,
            "direction":    direction,
            "traders":      len(entries),
            "avg_rank":     sum(e["rank"] for e in entries) / len(entries),
            "total_value":  sum(e["pos_value"] for e in entries),
            "total_unreal": sum(e["unreal_pnl"] for e in entries),
            "top_rank":     min(e["rank"] for e in entries),
            "wallets":      [e["address"] for e in sorted(entries, key=lambda x: x["rank"])],
        })

    result.sort(key=lambda x: (-x["traders"], x["avg_rank"]))
    return result


if __name__ == "__main__":
    from db import get_connection, init_db
    init_db()
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT address, rank FROM watchlist ORDER BY rank")
    watchlist = {row[0]: row[1] for row in c.fetchall()}
    conn.close()

    if not watchlist:
        print("Watchlist is empty. Run scorer.py first.")
    else:
        print(f"Fetching positions for {len(watchlist)} traders...")
        positions, accounts, ts = fetch_all_positions(watchlist)

        consensus = position_consensus(positions)
        print(f"\n{'='*60}")
        print(f"POSITION CONSENSUS  ({len(positions)} open positions across {len(watchlist)} traders)")
        print(f"{'='*60}")
        print(f"{'Coin':<10} {'Dir':<6} {'Traders':<8} {'Avg Rank':<10} {'Total Value'}")
        print("-" * 60)
        for c in consensus[:20]:
            print(f"{c['coin']:<10} {c['direction']:<6} {c['traders']:<8} #{c['avg_rank']:<9.0f} ${c['total_value']:,.0f}")

        total_equity = sum(a["account_value"] for a in accounts)
        print(f"\nTotal equity across all watchlist traders: ${total_equity:,.0f}")
