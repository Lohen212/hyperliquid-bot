"""
Chart Scanner — autonomous multi-timeframe signal generator.

Runs three scan tiers continuously:
  Fast scan   every  5 min — 15m + 1h on all coins (catches breakouts early)
  Full scan   every 30 min — all 4 TFs, full conviction scoring
  Macro scan  every  4 h   — funding rates sweep, coin profile refresh

Signals above threshold are saved to chart_signals. The autopilot reads
these and can open trades purely from chart setups — no wallet signal needed.

When a wallet signal and chart signal agree within 30 minutes on the same
coin/direction, it's flagged as 'hybrid' — the highest conviction tier.

Also tracks outcomes: 1h/4h/24h price change after each signal fires,
building a historical dataset of which setups actually work.

Run: python3 chart_scanner.py
Managed by watchdog.sh
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import asyncio
import aiohttp
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from db import get_connection, init_db
from chart import (
    analyze_timeframe, fetch_funding_rate,
    calc_ema, calc_rsi, calc_adx, calc_bollinger_bands,
    calc_volume_ratio, calc_momentum, EMA_PERIOD
)
from learner import get_chart_threshold, run_chart_learner

HL_INFO_API = "https://api.hyperliquid.xyz/info"

# Scan intervals
FAST_SCAN_INTERVAL  = 5 * 60     # 5 minutes
FULL_SCAN_INTERVAL  = 30 * 60    # 30 minutes
MACRO_SCAN_INTERVAL = 4 * 60 * 60  # 4 hours

# Signal thresholds — chart-only bar is higher than wallet-confirmed
FAST_SCORE_MIN      = 75   # 15m+1h scan: need high score (only 2 TFs)
FULL_SCORE_MIN      = 70   # 4-TF scan: slightly lower since 4 TFs confirming
FULL_ALIGN_MIN      = 3    # at least 3/4 timeframes must agree
FAST_ALIGN_MIN      = 2    # both fast TFs must agree

# Concurrent API requests
CONCURRENCY = 20

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "chart_scanner.log")
PID_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "chart_scanner.pid")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def get_all_coins():
    try:
        resp = requests.post(HL_INFO_API, json={"type": "meta"}, timeout=10)
        return [m["name"] for m in resp.json().get("universe", [])]
    except Exception:
        return []


def get_current_prices():
    try:
        resp = requests.post(HL_INFO_API, json={"type": "allMids"}, timeout=8)
        return resp.json()
    except Exception:
        return {}


# ── Async candle fetching ─────────────────────────────────────────────────────

async def fetch_candles_async(session, coin, interval, count, semaphore):
    """Fetch candles for one coin/interval asynchronously."""
    from chart import INTERVAL_MS
    async with semaphore:
        try:
            end_ms   = int(time.time() * 1000)
            iv_ms    = INTERVAL_MS.get(interval, 3_600_000)
            start_ms = end_ms - int(count * iv_ms * 1.1)
            async with session.post(
                HL_INFO_API,
                json={"type": "candleSnapshot",
                      "req": {"coin": coin, "interval": interval,
                              "startTime": start_ms, "endTime": end_ms}},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, list) and len(data) >= 20:
                        return data
        except Exception:
            pass
        return []


async def fetch_all_candles(coins, interval, count):
    """Fetch candles for all coins in parallel. Returns {coin: candles}."""
    semaphore = asyncio.Semaphore(CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = {coin: fetch_candles_async(session, coin, interval, count, semaphore)
                 for coin in coins}
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    return {coin: (r if not isinstance(r, Exception) else [])
            for coin, r in zip(tasks.keys(), results)}


# ── Signal detection ──────────────────────────────────────────────────────────

def score_direction(coin, direction, tf_candles):
    """
    Score a coin+direction using pre-fetched candles for multiple timeframes.
    Returns (composite_score, tf_scores_dict, tf_alignment).
    """
    from chart import TIMEFRAMES
    tf_scores = {}
    aligned   = 0
    composite = 0.0
    weight_total = 0.0

    for tf_name, cfg in TIMEFRAMES.items():
        candles = tf_candles.get(tf_name, [])
        if not candles:
            continue
        tf = analyze_timeframe(coin, direction, cfg["interval"], cfg["candles"], candles=candles)
        if not tf.get("available", False):
            continue
        s = tf["score"]
        w = cfg["weight"]
        tf_scores[tf_name] = s
        composite    += s * w
        weight_total += w
        if s > 55:
            aligned += 1

    if weight_total == 0:
        return 50, {}, 0
    return round(composite / weight_total, 1), tf_scores, aligned


def save_chart_signal(conn, coin, direction, score, tf_alignment, tf_scores,
                      funding_rate, funding_signal, scan_type, entry_price):
    """Save a chart signal to DB. Deduplicates within 30 min."""
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()

    # Don't re-fire the same signal within 30 min
    c.execute("""
        SELECT id FROM chart_signals
        WHERE coin=? AND direction=? AND triggered_at > ? AND scan_type != 'macro'
    """, (coin, direction, cutoff))
    if c.fetchone():
        return False

    now = datetime.now(timezone.utc).isoformat()
    c.execute("""
        INSERT INTO chart_signals
        (coin, direction, score, tf_alignment, tf_scores, funding_rate, funding_signal,
         scan_type, entry_price, triggered_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
    """, (coin, direction, score, tf_alignment, json.dumps(tf_scores),
          funding_rate, funding_signal, scan_type, entry_price, now))
    conn.commit()
    return True


# ── Outcome tracking ──────────────────────────────────────────────────────────

def update_signal_outcomes(conn):
    """
    For signals older than 1h/4h/24h, fetch current price and record outcomes.
    This builds the historical dataset for learning which setups actually work.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc)

    # Find signals needing outcome updates
    c.execute("""
        SELECT id, coin, direction, entry_price, triggered_at,
               outcome_1h, outcome_4h, outcome_24h
        FROM chart_signals
        WHERE entry_price > 0 AND status != 'expired'
          AND triggered_at > datetime('now', '-48 hours')
    """)
    signals = c.fetchall()
    if not signals:
        return

    prices = get_current_prices()
    updated = 0

    for sig_id, coin, direction, entry_price, triggered_at, o1h, o4h, o24h in signals:
        try:
            current = float(prices.get(coin, 0))
            if current <= 0:
                continue

            fired = datetime.fromisoformat(triggered_at.replace("Z", "+00:00"))
            age_h = (now - fired).total_seconds() / 3600

            # Price move in signal direction
            if direction == "A":
                move = (current - entry_price) / entry_price * 100
            else:
                move = (entry_price - current) / entry_price * 100

            updates = {}
            if age_h >= 1  and o1h  is None: updates["outcome_1h"]  = round(move, 3)
            if age_h >= 4  and o4h  is None: updates["outcome_4h"]  = round(move, 4)
            if age_h >= 24 and o24h is None: updates["outcome_24h"] = round(move, 5)

            if updates:
                sets = ", ".join(f"{k}=?" for k in updates)
                vals = list(updates.values()) + [now.isoformat(), sig_id]
                c.execute(f"UPDATE chart_signals SET {sets}, outcome_checked_at=? WHERE id=?", vals)
                updated += 1

            # Expire signals older than 48h
            if age_h >= 48:
                c.execute("UPDATE chart_signals SET status='expired' WHERE id=?", (sig_id,))

        except Exception:
            continue

    if updated:
        conn.commit()


# ── Scan runners ──────────────────────────────────────────────────────────────

async def fast_scan(conn, coins, prices):
    """5-minute scan: 15m + 1h only. Catches early breakouts."""
    # Use learned threshold if available, fall back to hardcoded constant
    score_min = get_chart_threshold(conn, "fast", "min_chart_score", FAST_SCORE_MIN) or FAST_SCORE_MIN
    log(f"Fast scan starting ({len(coins)} coins, 15m+1h, score≥{score_min:.0f})...")
    start = time.time()

    # Fetch 15m and 1h candles in parallel
    candles_15m = await fetch_all_candles(coins, "15m", 100)
    candles_1h  = await fetch_all_candles(coins, "1h",  220)

    signals_found = 0
    for coin in coins:
        c15 = candles_15m.get(coin, [])
        c1h = candles_1h.get(coin, [])
        if not c15 or not c1h:
            continue

        entry_price = float(prices.get(coin, 0))
        if entry_price <= 0:
            continue

        for direction in ("A", "B"):
            tf_candles = {"15m": c15, "1h": c1h}
            tf_scores  = {}
            aligned    = 0
            composite  = 0.0

            for tf_name, candles in tf_candles.items():
                from chart import TIMEFRAMES
                cfg = TIMEFRAMES[tf_name]
                tf  = analyze_timeframe(coin, direction, cfg["interval"], cfg["candles"], candles=candles)
                if not tf.get("available", False):
                    continue
                s = tf["score"]
                tf_scores[tf_name] = s
                composite += s
                if s > 55:
                    aligned += 1

            if not tf_scores:
                continue
            score = round(composite / len(tf_scores), 1)

            if score >= score_min and aligned >= FAST_ALIGN_MIN:
                funding = fetch_funding_rate(coin)
                fsig    = "neutral"
                if funding is not None:
                    if direction == "A":
                        fsig = "headwind" if funding > 0.0005 else ("tailwind" if funding < -0.0005 else "neutral")
                    else:
                        fsig = "headwind" if funding < -0.0005 else ("tailwind" if funding > 0.0005 else "neutral")
                if fsig == "headwind":
                    continue  # never fight funding on chart-only signals

                saved = save_chart_signal(conn, coin, direction, score, aligned,
                                          tf_scores, funding, fsig, "fast", entry_price)
                if saved:
                    signals_found += 1
                    label = "LONG" if direction == "A" else "SHORT"
                    log(f"  [FAST] {coin} {label} score={score} align={aligned}/2 "
                        f"@ ${entry_price:,.4f} funding={fsig}")

    elapsed = round(time.time() - start, 1)
    log(f"Fast scan done in {elapsed}s — {signals_found} new signal(s)")
    return signals_found


async def full_scan(conn, coins, prices):
    """30-minute scan: all 4 timeframes. Full conviction scoring."""
    score_min = get_chart_threshold(conn, "full", "min_chart_score", FULL_SCORE_MIN) or FULL_SCORE_MIN
    log(f"Full scan starting ({len(coins)} coins, 4 TFs, score≥{score_min:.0f})...")
    start = time.time()

    candles_15m = await fetch_all_candles(coins, "15m", 100)
    candles_1h  = await fetch_all_candles(coins, "1h",  220)
    candles_4h  = await fetch_all_candles(coins, "4h",  100)
    candles_1d  = await fetch_all_candles(coins, "1d",   60)

    signals_found = 0
    for coin in coins:
        c15 = candles_15m.get(coin, [])
        c1h = candles_1h.get(coin, [])
        c4h = candles_4h.get(coin, [])
        c1d = candles_1d.get(coin, [])
        if not c1h:
            continue

        entry_price = float(prices.get(coin, 0))
        if entry_price <= 0:
            continue

        for direction in ("A", "B"):
            tf_candles = {"15m": c15, "1h": c1h, "4h": c4h, "1d": c1d}
            score, tf_scores, aligned = score_direction(coin, direction, tf_candles)

            if score >= score_min and aligned >= FULL_ALIGN_MIN:
                funding = fetch_funding_rate(coin)
                fsig    = "neutral"
                if funding is not None:
                    if direction == "A":
                        fsig = "headwind" if funding > 0.0005 else ("tailwind" if funding < -0.0005 else "neutral")
                    else:
                        fsig = "headwind" if funding < -0.0005 else ("tailwind" if funding > 0.0005 else "neutral")
                if fsig == "headwind":
                    continue

                saved = save_chart_signal(conn, coin, direction, score, aligned,
                                          tf_scores, funding, fsig, "full", entry_price)
                if saved:
                    signals_found += 1
                    label = "LONG" if direction == "A" else "SHORT"
                    log(f"  [FULL] {coin} {label} score={score} align={aligned}/4 "
                        f"TFs={tf_scores} @ ${entry_price:,.4f} funding={fsig}")

    elapsed = round(time.time() - start, 1)
    log(f"Full scan done in {elapsed}s — {signals_found} new signal(s)")
    return signals_found


def macro_scan(conn, coins):
    """4-hour sweep: funding rates across all coins, log extremes."""
    log(f"Macro scan — checking funding rates on {len(coins)} coins...")
    extremes = []
    try:
        resp = requests.post(HL_INFO_API, json={"type": "metaAndAssetCtxs"}, timeout=10)
        data = resp.json()
        if not isinstance(data, list) or len(data) < 2:
            return
        meta = data[0]; ctxs = data[1]
        universe = meta.get("universe", [])
        for i, asset in enumerate(universe):
            if i >= len(ctxs):
                break
            name = asset.get("name", "")
            funding = ctxs[i].get("funding")
            oi      = ctxs[i].get("openInterest")
            if funding is None:
                continue
            f = float(funding)
            if abs(f) >= 0.001:   # extreme funding >0.1% per 8h
                extremes.append((name, f, oi))
    except Exception as e:
        log(f"Macro scan error: {e}")
        return

    if extremes:
        extremes.sort(key=lambda x: abs(x[1]), reverse=True)
        log(f"Extreme funding rates ({len(extremes)} coins):")
        for name, f, oi in extremes[:10]:
            signal = "SHORT tailwind" if f > 0 else "LONG tailwind"
            log(f"  {name}: {f*100:.3f}%/8h — {signal} | OI={oi}")
    else:
        log("Macro scan — no extreme funding rates found")


# ── Main loop ─────────────────────────────────────────────────────────────────

async def run():
    init_db()
    conn = get_connection()

    # Write PID
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))

    log("=" * 60)
    log(f"Chart Scanner started (PID {os.getpid()})")
    log(f"Fast scan: every {FAST_SCAN_INTERVAL//60}min | "
        f"Full scan: every {FULL_SCAN_INTERVAL//60}min | "
        f"Macro scan: every {MACRO_SCAN_INTERVAL//3600}h")
    log("=" * 60)

    last_fast  = 0
    last_full  = 0
    last_macro = 0

    while True:
        try:
            now = time.time()
            coins  = get_all_coins()
            prices = get_current_prices()

            if not coins:
                log("Could not fetch coin list — retrying in 60s")
                await asyncio.sleep(60)
                continue

            # Outcome tracking — update old signals with price results
            update_signal_outcomes(conn)

            # Fast scan — 15m + 1h
            if now - last_fast >= FAST_SCAN_INTERVAL:
                await fast_scan(conn, coins, prices)
                last_fast = time.time()

            # Full scan — all 4 TFs
            if now - last_full >= FULL_SCAN_INTERVAL:
                await full_scan(conn, coins, prices)
                last_full = time.time()

            # Macro scan — funding rates + chart learner update
            if now - last_macro >= MACRO_SCAN_INTERVAL:
                macro_scan(conn, coins)
                cl_updated = run_chart_learner(conn)
                if cl_updated:
                    log(f"Chart learner updated {cl_updated} threshold(s)")
                last_macro = time.time()

            # Sleep until next fast scan window
            await asyncio.sleep(60)

        except Exception as e:
            log(f"Scanner error: {e}")
            await asyncio.sleep(30)

    conn.close()


if __name__ == "__main__":
    import atexit
    def cleanup():
        try:
            os.remove(PID_PATH)
        except Exception:
            pass
    atexit.register(cleanup)
    asyncio.run(run())
