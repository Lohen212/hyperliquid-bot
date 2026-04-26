"""
Live WebSocket streamer — captures every trade across all Hyperliquid markets in real time.
- Subscribes to `trades` for all available coins
- Extracts wallet addresses from each trade
- Saves trades + queues new wallet addresses for fill history fetch
- Run: python3 streamer.py
"""

import sys
import os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import json
import sqlite3
import requests
import websockets
from datetime import datetime, timezone
from db import get_connection, init_db

HL_INFO_API = "https://api.hyperliquid.xyz/info"
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
RECONNECT_DELAY = 5


def get_all_coins():
    resp = requests.post(HL_INFO_API, json={"type": "meta"}, timeout=10)
    resp.raise_for_status()
    return [m["name"] for m in resp.json().get("universe", [])]


def save_live_trade(conn, trade, coin):
    for attempt in range(5):
        try:
            c = conn.cursor()
            ts = datetime.fromtimestamp(trade["time"] / 1000, tz=timezone.utc).isoformat()
            pnl = 0.0
            size = float(trade.get("sz", 0))
            price = float(trade.get("px", 0))
            side = trade.get("side", "")
            users = trade.get("users", [])

            for address in users:
                if not address or address == "0x0000000000000000000000000000000000000000":
                    continue

                c.execute("""
                    INSERT OR IGNORE INTO trades
                    (address, coin, side, size, entry_price, exit_price, pnl, open_time, close_time, hold_seconds)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (address, coin, side, size, price, price, pnl, ts, ts, 0.0))

                # Upsert trader record so new wallets appear in dashboard
                c.execute("""
                    INSERT INTO traders (address, total_trades, winning_trades, win_rate, avg_hold_seconds, total_pnl, last_updated)
                    VALUES (?, 1, 0, 0.0, 0.0, 0.0, ?)
                    ON CONFLICT(address) DO UPDATE SET
                        total_trades = total_trades + 1,
                        last_updated = excluded.last_updated
                """, (address, ts))

            conn.commit()
            return
        except sqlite3.OperationalError as e:
            if "locked" in str(e) and attempt < 4:
                import time as _time
                _time.sleep(0.5 * (attempt + 1))
                continue
            print(f"[save error] {e}")
            return
        except Exception as e:
            print(f"[save error] {e}")
            return


async def stream(coins):
    conn = get_connection()
    trade_count = 0

    while True:
        try:
            print(f"Connecting to WebSocket ({len(coins)} markets)...")
            async with websockets.connect(HL_WS_URL, ping_interval=30, ping_timeout=10) as ws:
                # Subscribe to all coins in one connection
                for coin in coins:
                    await ws.send(json.dumps({
                        "method": "subscribe",
                        "subscription": {"type": "trades", "coin": coin}
                    }))
                    await asyncio.sleep(0.02)

                print(f"Subscribed to {len(coins)} markets. Listening for live trades...")

                async for message in ws:
                    data = json.loads(message)
                    if data.get("channel") != "trades":
                        continue

                    coin = data.get("data", [{}])[0].get("coin", "")
                    for trade in data.get("data", []):
                        save_live_trade(conn, trade, coin or trade.get("coin", ""))
                        trade_count += 1

                    if trade_count % 500 == 0:
                        print(f"[live] {trade_count} trades captured | {datetime.now().strftime('%H:%M:%S')}")

        except (websockets.exceptions.ConnectionClosed, OSError) as e:
            print(f"WebSocket disconnected: {e}. Reconnecting in {RECONNECT_DELAY}s...")
            await asyncio.sleep(RECONNECT_DELAY)
        except Exception as e:
            print(f"Unexpected error: {e}. Reconnecting in {RECONNECT_DELAY}s...")
            await asyncio.sleep(RECONNECT_DELAY)

    conn.close()


def run_stream():
    init_db()
    coins = get_all_coins()
    print(f"Found {len(coins)} markets to stream.")
    asyncio.run(stream(coins))


if __name__ == "__main__":
    run_stream()
