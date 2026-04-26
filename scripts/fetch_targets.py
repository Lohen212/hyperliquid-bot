"""
Targeted fetcher — fetch full trade history for specific wallet addresses.
Useful for wallets found in streamer data that weren't on the leaderboard.

Usage: python3 fetch_targets.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import time
from datetime import datetime, timezone
from db import get_connection, init_db

HL_INFO_API = "https://api.hyperliquid.xyz/info"
CONCURRENCY = 5

TARGETS = [
    # Unfetched leaderboard wallets
    "0x927a70991604549ae1bff3e144ff06385e501f25",
    "0x4b6456f8e35f2a130368f15d92a4752f58636f8a",
    "0x107a3e62969957f4c0be0340f457f1298acfe78e",
    "0x96cdef3ffe8bd12789e8cfe99c04e834fbb9b715",
    "0xb74b96894fe0ccf5a73cee2ed07d81b7d8fabaf9",
    "0x8799a6141acb30fa77349c881a47f30126d4044d",
    "0xf3d9025672b7b80b828e4cc21b4f3e02765c4325",
    "0xde1acc618afb4e7487e35cde920fc6d93807d902",
    "0xaf5971a903e30b666dc15ded4d6bded78ccc0271",
    "0x1aa5b4b70b215371899a7ffa4f16053d5e5f4207",
    "0x43f2dc9fd6ce4ee15ae5525a97211fe229d5d140",
    "0x1c84327d76daa194c6db599c00fca602486106ae",
    "0x314219271c12155d55f6137939219ca05e9417c0",
    "0x6977649ade0fa02314403f1d603508f8ffdb49d6",
    "0xe3b36c54a5667b36c46f316962ab19a1de0477cd",
    "0xa19685062f439f6882cf149cd76e33a2d9be0df6",
    "0x0b8ad91cb7fb0ae5c74661c926068a36f21f5192",
    "0x761587d7a409bb5f939a449f122f1a135b9b0448",
    "0x144313a16dc284187e963848cb494a8b544e7a58",
    "0xc960268269bf656f3b97162638e1a94638cf382c",
    "0x7f3d68b213b57c0ece919d61398ed16a30922714",
    "0x82c2157ab9fc98ff75e1daf6f4144bcea128d8cf",
    "0x39e5b19b6bc805ad995f868dfd8096f4073005ba",
    "0xa3186d96dc27a7c900915ce714bbd7c4b0436216",
    "0xb5caa1141547d2072f7ec117e5817dbac945a29f",
    "0x51fd5b1de802c4b9d2121a4df6171fc74ae5f0ab",
    "0x7061eced3b4b3667207442bcdb0a72fafbebc786",
    "0x07ae5db671225103f38575fc84e677df359d49a7",
    "0x8b35fd8a0259e1d93adacb066417087a07864ece",
    "0x24761589719dfd062ffdde6f046cbdd96ca1fd95",
    "0x8c1ba708c003f90fb21f36b9c069e15ff5b184ce",
    "0x867448e4f1329778ac70c953d226d42d5ad030ff",
    "0x72eee4e82acf7a675b8bf5c9a7b88a9dfa0d37ee",
    "0xa6f813b76c5cfa0b7144d19e1b0ba3b1f818ec8b",
    "0x782880ed751aec786eb67cabd56e0c6c9a6a88a2",
    "0x13f36a23404a8d2d509789e90198b4d92527e46a",
    "0x190a4a0f30bd06c13d6af4f0e0d256e409225722",
    "0x1c2a30c72c6b257a5333145df3f4a71571e34f70",
    "0x23590bfebbc80de3755707670683405654777199",
    "0x265ad5ef3783bbefb7ccb3d230002d1d89f98428",
    "0x2a618f4f3f089c873af8cb674db2e43ae123d1cc",
    "0x2fcb4201d7d5f038f2b9ebe3f20cfe76ee793f4c",
    "0x3ed9a222d09a3ca3db670c278e1b6ea7733b3115",
    "0x4918290b6fdf294ae50d6cd07be6a697d18b9045",
    "0x66273988a9fe63a8bee60aa5cac460a4b8f1a85d",
    "0x77d921f9b86ddd32e8b6096633f0da560f02d876",
    "0x916c4a962c9aaaf2b2237746ceacc17769342373",
    "0x92579f45ace5d35b6260b4dee6b2587cb1ed9b71",
    "0xa3afba160d0dea99965d637285d0b778cb95d42e",
    "0xa827aae7418e1ed0ebc55f4071ff24b1bbb9748b",
    "0xb22b5f3dfc3fedf4b1915bd9bbb91f9ce598232b",
    "0xb629547d064d898330721164bc83ff8d19d6526d",
    "0xbdfaf8dc1d386d710537c981030b25e28daaec5b",
    "0xc3d4e83a120d7a7bfd0989ea614d5d3df2969ea3",
    "0xce976db14b9f8547e40a2372390700f8494f76d4",
    "0xd15447dc1cdf8bb57fd818633ba916f2bd74f542",
    "0xdbacf9eb196bccff2769a441bec4b49a33d0828f",
    "0xe31501c472d557bfa145ce105d325fb2dd4cb867",
    "0xe4eaec20dae5f80376eae0d606f7c0d5bc4cf98b",
    "0xe5c441a6764536aa2fb02aabea4819b1e764b868",
    "0xe8fc1b98f4cc501f25fb9ff8377c8cf8f8d5409b",
    "0xf85abd664ec7f36e9b9f5b66c9e1768cbc251a0b",
    "0xf8936b10e73d5a8bbd36e6ffd820c7db2ab34a28",
]


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


async def fetch_fills(session, address, semaphore):
    async with semaphore:
        try:
            async with session.post(
                HL_INFO_API,
                json={"type": "userFills", "user": address},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    return address, await resp.json()
                log(f"  {address[:10]}: HTTP {resp.status}")
                return address, []
        except Exception as e:
            log(f"  {address[:10]}: error — {e}")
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


def save(conn, address, trades):
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    total = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    win_rate = wins / total if total else 0
    total_pnl = sum(t["pnl"] for t in trades)
    avg_hold = sum(t["hold_seconds"] for t in trades) / total if total else 0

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
    """, (address, total, wins, win_rate, avg_hold, total_pnl, now))

    for t in trades:
        c.execute("""
            INSERT OR IGNORE INTO trades
            (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
            VALUES (:address, :coin, :side, :size, :entry_price, :exit_price, :pnl, :open_time, :close_time, :hold_seconds)
        """, t)
    conn.commit()


async def main():
    init_db()
    conn = get_connection()
    log(f"Fetching full history for {len(TARGETS)} target wallets...")

    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_fills(session, addr, semaphore) for addr in TARGETS]
        results = await asyncio.gather(*tasks)

    for address, fills in results:
        trades = parse_fills(address, fills)
        save(conn, address, trades)
        closed = [t for t in trades if t["pnl"] != 0]
        wins = sum(1 for t in closed if t["pnl"] > 0)
        wr = wins / len(closed) * 100 if closed else 0
        total_pnl = sum(t["pnl"] for t in closed)
        log(f"  {address[:16]}: {len(closed)} closed trades | {wr:.1f}% WR | ${total_pnl:,.0f} PnL")

    conn.close()
    log("Done. Run scorer.py to re-score and update watchlist.")


if __name__ == "__main__":
    asyncio.run(main())
