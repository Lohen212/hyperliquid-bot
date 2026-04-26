"""
Chart Historian — retroactive chart snapshots for elite wallet trades.

For each close fill from a watchlist wallet, fetches what the chart looked like
at that exact moment and saves it to wallet_chart_snapshots. This gives the
coin-specific learner thousands of labeled training examples from proven traders
instead of waiting for our own trades to accumulate.

Run: python3 chart_historian.py
Called automatically by the daily pipeline.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import time
from datetime import datetime, timezone
from db import get_connection, init_db
from chart import analyze_at

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "historian.log")
BATCH_SIZE  = 100   # trades to process per run — keeps API calls manageable
MIN_FILLS   = 1     # process any watchlist wallet trade


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def run_historian(batch_size=BATCH_SIZE):
    init_db()
    conn = get_connection()
    c = conn.cursor()

    # Get watchlist wallets
    c.execute("SELECT address FROM watchlist")
    elite_addrs = [row[0] for row in c.fetchall()]
    if not elite_addrs:
        log("No watchlist wallets — skipping.")
        conn.close()
        return 0

    placeholders = ",".join("?" * len(elite_addrs))

    # Find close fills not yet in wallet_chart_snapshots
    c.execute(f"""
        SELECT t.address, t.coin, t.side, t.entry_price, t.pnl, t.size, t.open_time
        FROM trades t
        WHERE t.address IN ({placeholders})
          AND t.pnl != 0
          AND t.size > 0
          AND t.entry_price > 0
          AND NOT EXISTS (
              SELECT 1 FROM wallet_chart_snapshots w
              WHERE w.address = t.address AND w.coin = t.coin AND w.trade_time = t.open_time
          )
        ORDER BY t.open_time DESC
        LIMIT ?
    """, elite_addrs + [batch_size])
    pending = c.fetchall()

    if not pending:
        log("All wallet trades already have chart snapshots.")
        conn.close()
        return 0

    log(f"Processing {len(pending)} wallet trades...")
    saved = 0
    now = datetime.now(timezone.utc).isoformat()

    for address, coin, side, entry_price, pnl, size, open_time in pending:
        try:
            # Convert trade timestamp to milliseconds for historical candle fetch
            trade_dt = datetime.fromisoformat(open_time.replace("Z", "+00:00"))
            end_ms = int(trade_dt.timestamp() * 1000)

            chart = analyze_at(coin, side, end_ms)
            if not chart:
                continue

            outcome = "win" if pnl > 0 else "loss"
            pnl_pct = round(pnl / (size * entry_price) * 100, 2) if size and entry_price else 0

            c.execute("""
                INSERT OR IGNORE INTO wallet_chart_snapshots
                (address, coin, direction, entry_price, trade_time,
                 rsi, ema_signal, momentum, adx, adx_label, volume_ratio,
                 bb_pct_b, bb_squeeze, chart_score, outcome, pnl_pct, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                address, coin, side, entry_price, open_time,
                chart["rsi"], chart["ema_signal"], chart["momentum"],
                chart["adx"], chart["adx_label"], chart["volume_ratio"],
                chart["bb_pct_b"], int(chart.get("bb_squeeze", False)),
                chart["score"], outcome, pnl_pct, now
            ))
            if c.rowcount:
                saved += 1

            # Commit every 20 to avoid long lock periods
            if saved % 20 == 0:
                conn.commit()

            # Brief pause — avoid hammering the candle API
            time.sleep(0.3)

        except Exception as e:
            continue

    conn.commit()
    conn.close()
    log(f"Done — {saved} new wallet chart snapshots saved.")
    return saved


if __name__ == "__main__":
    run_historian()
