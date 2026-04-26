"""
Signal detector — multi-layer system that catches entries early and confirms with conviction.

Layer 1 — Hot coins: fetch live open positions for all watchlist wallets.
           Coins already held by 2+ Elite wallets are flagged as hot.

Layer 2 — Watch alerts: a single top-10 Elite wallet opening a new position (or any
           wallet entering a hot coin) fires a WATCH alert immediately.

Layer 3 — Confirmation: a WATCH alert upgrades to a full STRONG signal the moment a
           second wallet enters within 4 hours of the first.

Layer 4 — Multi-wallet clustering: the original 36-hour window logic for MEDIUM/WEAK.

All signals store first_entry_price and first_entry_time for future entry-lag filtering.

Run standalone: python3 signals.py
Or import:       from signals import detect_signals
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import json
import requests
from datetime import datetime, timezone, timedelta
from db import get_connection, init_db
from chart import quick_tf_check

HL_INFO_API = "https://api.hyperliquid.xyz/info"

LOOKBACK_MINUTES  = 60 * 8    # 8h window — strict start, paper trading will guide future adjustment
WATCH_LOOKBACK_M  = 60 * 2    # 2h window for single-Elite watch alerts
CONFIRM_WINDOW_M  = 60 * 4    # 4h — WATCH upgrades to STRONG if 2nd wallet enters within this
WATCH_MAX_RANK    = 10         # only top-10 Elite wallets trigger solo WATCH alerts
HOT_COIN_MIN      = 2          # coins held by this many+ Elite wallets are "hot"

TIER1_MIN_WALLETS = 2
TIER1_MAX_RANK    = 20
TIER1_ANY_MIN     = 10
TIER2_MIN_WALLETS = 3
TIER2_MAX_RANK    = 50
TIER3_MIN_WALLETS = 5
MIN_WALLETS       = 2

# Cooldown — how long to wait after a signal expires before the same coin/direction can re-fire.
# Read from learned_thresholds at runtime so the learner can self-tune it.
SIGNAL_COOLDOWN_HOURS = 4.0

# Timing filter — reactive vs deliberate entry detection
REACTIVE_WINDOW_SECS  = 300   # 5 min — entries this close together after a move = reactive
DELIBERATE_WINDOW_SECS = 1800  # 30 min spread = deliberate/coordinated
MAJOR_MOVE_PCT        = 0.03   # 3% price move in last 15 min = "major move"
REACTIVE_STRENGTH_MAP = {"STRONG": "MEDIUM", "MEDIUM": "WEAK", "WEAK": None}


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_cooldown_hours(conn):
    """
    Read adaptive cooldown from learned_thresholds (pattern='cooldown:global').
    Falls back to SIGNAL_COOLDOWN_HOURS if the learner hasn't run yet.
    """
    try:
        c = conn.cursor()
        c.execute("SELECT rsi_long_max FROM learned_thresholds WHERE pattern='cooldown:global'")
        row = c.fetchone()
        if row and row[0] and row[0] > 0:
            return float(row[0])
    except Exception:
        pass
    return SIGNAL_COOLDOWN_HOURS


def fetch_recent_fills(address, since_ts_ms):
    try:
        resp = requests.post(HL_INFO_API, json={
            "type": "userFillsByTime",
            "user": address,
            "startTime": since_ts_ms,
        }, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def signal_strength(entries):
    top20 = sum(1 for e in entries if e["rank"] <= TIER1_MAX_RANK)
    top50 = sum(1 for e in entries if e["rank"] <= TIER2_MAX_RANK)
    total = len(entries)
    if top20 >= TIER1_MIN_WALLETS or total >= TIER1_ANY_MIN:
        return "STRONG"
    if top50 >= TIER2_MIN_WALLETS:
        return "MEDIUM"
    if total >= TIER3_MIN_WALLETS:
        return "WEAK"
    return None


# ── Market context: detect major recent moves ────────────────────────────────

def get_recent_price_change(coin, minutes=15):
    """Returns % price change over the last N minutes. 0.0 if unavailable."""
    try:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        since_ms = now_ms - minutes * 60 * 1000
        resp = requests.post(HL_INFO_API, json={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "5m", "startTime": since_ms, "endTime": now_ms}
        }, timeout=8)
        candles = resp.json() if resp.status_code == 200 else []
        if candles and len(candles) >= 2:
            open_px = float(candles[0]["o"])
            close_px = float(candles[-1]["c"])
            return (close_px - open_px) / open_px if open_px > 0 else 0.0
    except Exception:
        pass
    return 0.0


def classify_entry_timing(entries):
    """
    Classify whether a group of entries is reactive or deliberate.
    Returns ('deliberate', multiplier=1.0) or ('reactive', multiplier=0.5) or ('neutral', 1.0)
    """
    if len(entries) < 2:
        return "neutral", 1.0

    times = []
    for e in entries:
        try:
            times.append(datetime.fromisoformat(e["time"]))
        except Exception:
            pass
    if len(times) < 2:
        return "neutral", 1.0

    times.sort()
    spread_secs = (times[-1] - times[0]).total_seconds()

    if spread_secs <= REACTIVE_WINDOW_SECS:
        return "reactive", 0.5    # all entered within 5 min — possibly chasing
    if spread_secs >= DELIBERATE_WINDOW_SECS:
        return "deliberate", 1.2  # spread over 30+ min — coordinated conviction
    return "neutral", 1.0


# ── Layer 1: hot coins from live open positions ───────────────────────────────

def get_hot_coins(watchlist):
    """
    Fetch live open positions for all watchlist wallets.
    Returns:
      hot_coins  — set of (coin, direction) held by 2+ Elite wallets right now
      positions  — full list of position dicts for consensus display
    """
    from positions import fetch_all_positions
    try:
        all_positions, _, _ = fetch_all_positions(watchlist)
    except Exception as e:
        print(f"  [warn] Could not fetch open positions: {e}")
        return set(), []

    coin_holders = {}
    for p in all_positions:
        key = (p["coin"], p["direction"])
        coin_holders.setdefault(key, []).append(p["rank"])

    hot = {key for key, ranks in coin_holders.items()
           if sum(1 for r in ranks if r <= TIER1_MAX_RANK) >= HOT_COIN_MIN}

    if hot:
        print(f"  Layer 1 — {len(hot)} hot coin(s) currently held by 2+ Elite wallets: "
              f"{', '.join(c for c, _ in hot)}")
    return hot, all_positions


# ── Signal quality scorer ─────────────────────────────────────────────────────

def score_signal(conn, coin, direction, wallet_addresses, first_entry_time,
                 total_watchlist_size, tf_alignment=-1):
    """
    Score a signal 0-100 using six independent dimensions:

      25% — Wallet rank quality     : how good are the triggering wallets overall
      22% — Wallet coin-specific WR : have THESE wallets been right on THIS coin before
                                      (boosted if a specialist on this coin is triggering)
      20% — Recent signal history   : how have the last 10 paper trades on this coin done
      15% — Consensus ratio         : what fraction of the full watchlist agrees
      10% — TF chart alignment      : do 1h + 4h charts agree with the direction?
       8% — Entry freshness         : how recently did they enter (older = staleness discount)

    tf_alignment: -1 = unknown (neutral 0.5), 0 = neither TF agrees, 1 = one agrees, 2 = both agree.

    Returns a float 0–100. 50 = no data / neutral. Above 65 = worth full size.
    Below 40 = reduce size significantly. Below 25 = effectively skip.
    """
    c = conn.cursor()
    n = len(wallet_addresses)
    if n == 0:
        return 50.0

    # Load specialist coins for triggering wallets — used to boost coin_wr component
    placeholders = ",".join("?" * n)
    c.execute(f"SELECT address, specialist_coin FROM watchlist WHERE address IN ({placeholders})",
              wallet_addresses)
    specialist_map = {r[0]: r[1] for r in c.fetchall() if r[1]}
    specialist_on_coin = any(specialist_map.get(a) == coin for a in wallet_addresses)

    # 1. Wallet rank quality (25%) — avg trader_scores.score of triggering wallets
    c.execute(f"SELECT score FROM trader_scores WHERE address IN ({placeholders})",
              wallet_addresses)
    scores = [r[0] for r in c.fetchall() if r[0] and r[0] > 0]
    rank_quality = (sum(scores) / len(scores) / 100.0) if scores else 0.5

    # 2. Wallet coin-specific WR (22%) — each wallet's historical WR on this exact coin
    # Specialist boost: if a wallet with specialist_coin == this coin is triggering,
    # their coin WR carries 1.5x weight in the average — they have proven deep edge here.
    coin_wrs = []
    for addr in wallet_addresses:
        c.execute("""
            SELECT COUNT(*) as t, SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as w
            FROM trades WHERE address=? AND coin=? AND pnl != 0
        """, (addr, coin))
        row = c.fetchone()
        if row and row[0] and row[0] >= 5:
            wr = row[1] / row[0]
            weight = 1.5 if specialist_map.get(addr) == coin else 1.0
            coin_wrs.extend([wr] * int(weight * 2))   # weighted by repeating
    coin_wr = (sum(coin_wrs) / len(coin_wrs)) if coin_wrs else 0.5

    # Apply specialist presence bonus — a specialist entering their coin is a strong signal
    if specialist_on_coin:
        coin_wr = min(1.0, coin_wr * 1.15)

    # 3. Recent signal history (20%) — last 10 closed paper trades on this coin+direction
    c.execute("""
        SELECT p.pnl FROM paper_trades p
        JOIN signals s ON p.signal_id = s.id
        WHERE p.coin=? AND s.direction=? AND p.status='closed'
        ORDER BY p.closed_at DESC LIMIT 10
    """, (coin, direction))
    recent = c.fetchall()
    recent_wr = (sum(1 for r in recent if r[0] > 0) / len(recent)) if len(recent) >= 3 else 0.5

    # 4. Consensus ratio (15%) — wallet_count / total watchlist size
    if total_watchlist_size > 0:
        ratio = n / total_watchlist_size
        consensus = min(1.0, max(0.0, (ratio - 0.04) / 0.26))
    else:
        consensus = 0.5

    # 5. TF chart alignment (10%) — do 1h + 4h charts agree with the direction?
    # tf_alignment: -1=unknown → 0.5, 0=neither agrees → 0.1, 1=one agrees → 0.5, 2=both agree → 0.9
    if tf_alignment < 0:
        tf_score = 0.5   # no data — neutral
    elif tf_alignment == 0:
        tf_score = 0.1   # both TFs disagree — bearish signal quality
    elif tf_alignment == 1:
        tf_score = 0.5   # mixed — neutral
    else:
        tf_score = 0.9   # both TFs agree — high confidence setup

    # 6. Entry freshness (8%) — age of oldest entry in hours
    try:
        entry_dt = datetime.fromisoformat(
            str(first_entry_time).replace("Z", "+00:00")
        )
        if entry_dt.tzinfo is None:
            entry_dt = entry_dt.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - entry_dt).total_seconds() / 3600
        freshness = max(0.0, 1.0 - (age_hours / 8.0))  # 8h = fully stale
    except Exception:
        freshness = 0.5

    # 7. OI signal — open interest rising = conviction, falling = warning
    try:
        from market_context import get_oi_signal
        oi_signal, oi_chg = get_oi_signal(coin, direction)
        oi_mult = {"confirming": 1.08, "neutral": 1.00,
                   "warning": 0.90, "liq_cascade": 0.70}.get(oi_signal, 1.0)
    except Exception:
        oi_mult = 1.0

    score = (
        rank_quality * 0.25 +
        coin_wr      * 0.22 +
        recent_wr    * 0.20 +
        consensus    * 0.15 +
        tf_score     * 0.10 +
        freshness    * 0.08
    ) * 100.0 * oi_mult

    return round(score, 1)


# ── Layer 2: WATCH alerts for solo Elite entries ──────────────────────────────

def fire_watch_alerts(conn, watchlist, hot_coins, existing_watch, cooldown_hours=SIGNAL_COOLDOWN_HOURS):
    """
    Scan last 2h of fills for top-10 Elite wallets.
    Fire a WATCH alert for:
      - Any solo entry by a rank ≤ 10 wallet (Layer 2)
      - Any entry on a hot coin by any Elite wallet (Layer 1 × Layer 2 combo)
    Skips coins already in existing_watch or within the cooldown window.
    Returns list of newly created WATCH signal dicts.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc)
    since_ms = int((now - timedelta(minutes=WATCH_LOOKBACK_M)).timestamp() * 1000)
    detected_at = now.isoformat()
    # Watch cooldown should also cover the lookback window to prevent re-fire loops
    effective_watch_cooldown = max(cooldown_hours, WATCH_LOOKBACK_M / 60.0)
    cooldown_since = (now - timedelta(hours=effective_watch_cooldown)).isoformat()
    day_since = (now - timedelta(hours=24)).isoformat()
    new_watches = []

    # Include all watchlist wallets — specialists can fire beyond the top-10 rank limit
    all_watchlist = dict(watchlist)

    # Load specialist coins for all watchlist wallets
    c.execute("SELECT address, specialist_coin FROM watchlist WHERE specialist_coin IS NOT NULL")
    specialist_coins = {r[0]: r[1] for r in c.fetchall()}

    for address, rank in all_watchlist.items():
        fills = fetch_recent_fills(address, since_ms)
        for fill in fills:
            try:
                coin  = fill.get("coin", "")
                side  = fill.get("side", "")
                price = float(fill.get("px", 0))
                ts    = datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat()
                if not coin or not side:
                    continue
                key = (coin, side)
                if key in existing_watch:
                    continue

                # Cooldown check — skip if same coin/direction fired recently
                c.execute("""
                    SELECT 1 FROM signals
                    WHERE coin=? AND direction=? AND detected_at >= ?
                    AND status IN ('active', 'expired', 'watch')
                    LIMIT 1
                """, (coin, side, cooldown_since))
                if c.fetchone():
                    continue

                # Daily cap — prevent flooding from hyperactive wallets
                c.execute("""
                    SELECT COUNT(*) FROM signals WHERE coin=? AND direction=? AND detected_at >= ?
                """, (coin, side, day_since))
                if (c.fetchone()[0] or 0) >= MAX_SIGNALS_PER_COIN_24H:
                    continue

                is_hot_coin    = key in hot_coins
                is_top10       = rank <= WATCH_MAX_RANK
                is_specialist  = specialist_coins.get(address) == coin  # specialist on THIS coin

                if not (is_top10 or is_hot_coin or is_specialist):
                    continue

                if is_specialist:
                    reason = f"specialist entry ({coin} specialist)"
                elif is_top10:
                    reason = "top-10 Elite entry"
                else:
                    reason = "hot coin entry"
                print(f"  Layer 2 WATCH — {coin} {side} by rank #{rank} ({reason})")

                c.execute("""
                    INSERT INTO signals
                    (coin, direction, wallet_count, avg_rank, total_size,
                     signal_strength, wallets, detected_at, status,
                     first_entry_price, first_entry_time, trigger_wallet)
                    VALUES (?, ?, 1, ?, 0, 'WATCH', ?, ?, 'watch', ?, ?, ?)
                """, (coin, side, rank,
                      json.dumps([address]), detected_at,
                      price, ts, address))

                new_watches.append({
                    "id": c.lastrowid, "coin": coin, "direction": side,
                    "rank": rank, "price": price, "time": ts,
                })
                existing_watch.add(key)
            except Exception:
                continue

    conn.commit()
    return new_watches


# ── Layer 3: upgrade WATCH → STRONG on confirmation ──────────────────────────

def upgrade_watch_signals(conn, watchlist, recent_trades):
    """
    Check all open WATCH alerts. If a second wallet has entered the same
    coin/direction within CONFIRM_WINDOW_M of the first entry, upgrade to STRONG.
    Returns list of upgraded signal ids.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc)
    upgraded = []

    c.execute("""
        SELECT id, coin, direction, first_entry_time, trigger_wallet, first_entry_price
        FROM signals WHERE status = 'watch'
    """)
    watches = c.fetchall()

    for sig_id, coin, direction, first_time_str, trigger_wallet, first_price in watches:
        try:
            first_time = datetime.fromisoformat(first_time_str)
        except Exception:
            continue

        if (now - first_time).total_seconds() > CONFIRM_WINDOW_M * 60:
            # Watch expired without confirmation — mark stale
            c.execute("UPDATE signals SET status='expired' WHERE id=?", (sig_id,))
            continue

        # Look for a second wallet entering this coin/direction
        confirm_since = first_time.isoformat()
        confirming = [
            row for row in recent_trades
            if row[1] == coin
            and row[2] == direction
            and row[0] != trigger_wallet
            and row[5] >= confirm_since
        ]

        if not confirming:
            continue

        confirm_addr, _, _, confirm_size, confirm_price, confirm_time = confirming[0]
        confirm_rank = watchlist.get(confirm_addr, 999)

        print(f"  Layer 3 UPGRADE — WATCH → STRONG: {coin} {direction} "
              f"confirmed by rank #{confirm_rank} within "
              f"{(datetime.fromisoformat(confirm_time) - first_time).seconds // 60} min")

        upgraded_wallets = [trigger_wallet, confirm_addr]
        tf_align, _ = quick_tf_check(coin, direction)
        qscore = score_signal(conn, coin, direction, upgraded_wallets,
                              first_time_str, len(watchlist), tf_alignment=tf_align)
        c.execute("""
            UPDATE signals
            SET status='active', signal_strength='STRONG',
                wallet_count=2, avg_rank=?,
                wallets=json_insert(COALESCE(wallets,'[]'), '$[#]', ?),
                quality_score=?, tf_alignment_at_signal=?
            WHERE id=?
        """, ((watchlist.get(trigger_wallet, 999) + confirm_rank) / 2,
              confirm_addr, qscore, tf_align, sig_id))

        upgraded.append(sig_id)

    conn.commit()
    return upgraded


# ── Layer 4: multi-wallet clustering (original logic) ────────────────────────

MAX_SIGNALS_PER_COIN_24H = 3   # hard cap: same coin+direction can't fire more than this per day


def cluster_signals(conn, watchlist, recent_trades, existing_active, now, cooldown_hours=SIGNAL_COOLDOWN_HOURS):
    """Group trades by (coin, direction), fire MEDIUM/WEAK/STRONG signals."""
    c = conn.cursor()
    detected_at = now.isoformat()
    # Effective cooldown must cover the full lookback window so that when a signal
    # expires (at t+8h), the same fills (still within the 8h lookback) can't immediately
    # re-trigger a new signal. Using max(cooldown, lookback) closes this loop.
    effective_cooldown = max(cooldown_hours, LOOKBACK_MINUTES / 60.0)
    cooldown_since = (now - timedelta(hours=effective_cooldown)).isoformat()
    day_since = (now - timedelta(hours=24)).isoformat()
    fired = []

    groups = {}
    for address, coin, side, size, price, open_time in recent_trades:
        if not coin or not side:
            continue
        groups.setdefault((coin, side), []).append({
            "address": address,
            "rank": watchlist.get(address, 999),
            "size": size,
            "price": price,
            "time": open_time,
        })

    for (coin, direction), entries in groups.items():
        unique = list({e["address"]: e for e in entries}.values())
        if len(unique) < MIN_WALLETS:
            continue
        if (coin, direction) in existing_active:
            continue

        # Cooldown check — don't re-fire if same coin/direction fired recently.
        # effective_cooldown >= LOOKBACK_MINUTES ensures expiring a signal can't
        # immediately re-trigger from the same fills still in the lookback window.
        c.execute("""
            SELECT 1 FROM signals
            WHERE coin=? AND direction=? AND detected_at >= ?
            AND status IN ('active', 'expired', 'watch')
            LIMIT 1
        """, (coin, direction, cooldown_since))
        if c.fetchone():
            continue

        # Daily cap — absolute ceiling so a hyperactive wallet can't flood the DB
        c.execute("""
            SELECT COUNT(*) FROM signals
            WHERE coin=? AND direction=? AND detected_at >= ?
        """, (coin, direction, day_since))
        day_count = c.fetchone()[0] or 0
        if day_count >= MAX_SIGNALS_PER_COIN_24H:
            print(f"  [FLOOD CAP] {coin} {direction} — {day_count} signals today, skipping")
            continue

        strength = signal_strength(unique)
        if strength is None:
            continue

        # ── Timing classification ─────────────────────────────────────────────
        timing, timing_mult = classify_entry_timing(unique)

        if timing == "reactive":
            # Check if a major move preceded these entries
            price_chg = get_recent_price_change(coin)
            if abs(price_chg) >= MAJOR_MOVE_PCT:
                # Downgrade strength — entries look like emotional chasing
                strength = REACTIVE_STRENGTH_MAP.get(strength)
                if strength is None:
                    print(f"  [SKIP] {coin} {direction} — reactive entries after "
                          f"{price_chg*100:.1f}% move, too weak to signal")
                    continue
                print(f"  [REACTIVE] {coin} {direction} — entries within 5min of "
                      f"{price_chg*100:.1f}% move — downgraded to {strength}")
            else:
                timing = "neutral"  # fast entries but no major move — fine

        timing_label = f"{timing} ({timing_mult:.1f}x)" if timing != "neutral" else timing

        avg_rank   = sum(e["rank"] for e in unique) / len(unique)
        total_size = sum(e["size"] for e in unique)
        wallet_list = json.dumps([e["address"] for e in unique[:20]])
        first       = min(unique, key=lambda e: e["time"])

        # Fast 2-TF chart check — adds chart context to quality score at signal fire time
        tf_align, _ = quick_tf_check(coin, direction)

        c.execute("""
            INSERT INTO signals
            (coin, direction, wallet_count, avg_rank, total_size,
             signal_strength, wallets, detected_at, status,
             first_entry_price, first_entry_time, trigger_wallet,
             tf_alignment_at_signal)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
        """, (coin, direction, len(unique), avg_rank, total_size,
              strength, wallet_list, detected_at,
              first["price"], first["time"], first["address"], tf_align))

        signal_id = c.lastrowid

        # Score this signal — stored immediately for paper_trader sizing
        wallet_list_addrs = [e["address"] for e in unique[:20]]
        qscore = score_signal(conn, coin, direction, wallet_list_addrs,
                              first["time"], len(watchlist), tf_alignment=tf_align)
        c.execute("UPDATE signals SET quality_score=? WHERE id=?", (qscore, signal_id))

        fired.append({
            "id": signal_id, "coin": coin, "direction": direction,
            "wallet_count": len(unique), "strength": strength,
            "avg_rank": avg_rank, "timing": timing_label, "quality_score": qscore,
        })
        print(f"  [{strength}] {coin} {direction} — {len(unique)} wallets, "
              f"avg rank #{avg_rank:.0f}, timing={timing_label}, quality={qscore:.0f}")

    conn.commit()
    return fired


# ── Main entry point ──────────────────────────────────────────────────────────

def detect_signals(conn=None):
    close_conn = False
    if conn is None:
        conn = get_connection()
        close_conn = True

    c = conn.cursor()
    now = datetime.now(timezone.utc)
    since     = now - timedelta(minutes=LOOKBACK_MINUTES)
    since_str = since.isoformat()
    since_ms  = int(since.timestamp() * 1000)

    c.execute("SELECT address, rank FROM watchlist ORDER BY rank")
    watchlist = {row[0]: row[1] for row in c.fetchall()}

    if not watchlist:
        print("Watchlist is empty. Run scorer.py first.")
        if close_conn:
            conn.close()
        return []

    print(f"Scanning {len(watchlist)} watchlist wallets (last {LOOKBACK_MINUTES} min)...")

    # Read adaptive cooldown (self-tunes via learner)
    cooldown_hours = get_cooldown_hours(conn)

    # Existing active signals (avoid duplicates) — check ALL active, not just lookback window
    c.execute("SELECT coin, direction FROM signals WHERE status='active'")
    existing_active = {(row[0], row[1]) for row in c.fetchall()}

    c.execute("SELECT coin, direction FROM signals WHERE status='watch'")
    existing_watch = {(row[0], row[1]) for row in c.fetchall()}

    # ── Layer 1: hot coins ────────────────────────────────────────────────────
    hot_coins, _ = get_hot_coins(watchlist)

    # ── Layer 2: WATCH alerts for solo Elite entries ──────────────────────────
    new_watches = fire_watch_alerts(conn, watchlist, hot_coins, existing_watch, cooldown_hours)
    if new_watches:
        print(f"  {len(new_watches)} new WATCH alert(s) fired")

    # ── Collect recent trades from DB + live API ──────────────────────────────
    c.execute("""
        SELECT t.address, t.coin, t.side, t.size, t.entry_price, t.open_time
        FROM trades t
        JOIN watchlist w ON t.address = w.address
        WHERE t.open_time >= ?
        ORDER BY t.open_time DESC
    """, (since_str,))
    recent_trades = list(c.fetchall())

    if len(recent_trades) < 10:
        print("  Supplementing with live API calls...")
        for address in list(watchlist.keys())[:50]:
            fills = fetch_recent_fills(address, since_ms)
            for fill in fills:
                try:
                    recent_trades.append((
                        address,
                        fill.get("coin", ""),
                        fill.get("side", ""),
                        float(fill.get("sz", 0)),
                        float(fill.get("px", 0)),
                        datetime.fromtimestamp(fill["time"] / 1000, tz=timezone.utc).isoformat(),
                    ))
                except Exception:
                    continue

    # ── Layer 3: upgrade WATCH → STRONG on confirmation ──────────────────────
    upgraded = upgrade_watch_signals(conn, watchlist, recent_trades)
    if upgraded:
        print(f"  {len(upgraded)} WATCH alert(s) upgraded to STRONG")

    # ── Layer 4: multi-wallet clustering ─────────────────────────────────────
    fired = cluster_signals(conn, watchlist, recent_trades, existing_active, now, cooldown_hours)

    total = len(new_watches) + len(upgraded) + len(fired)
    if total == 0:
        print("  No new signals or alerts.")
    else:
        print(f"\n{len(fired)} full signal(s), {len(new_watches)} WATCH alert(s), {len(upgraded)} upgraded.")

    if close_conn:
        conn.close()

    return fired


if __name__ == "__main__":
    init_db()
    signals = detect_signals()
    if signals:
        print("\nFull signals:")
        for s in signals:
            dir_label = "LONG 📈" if s["direction"] == "B" else "SHORT 📉"
            print(f"  [{s['strength']}] {s['coin']} {dir_label} | {s['wallet_count']} wallets | avg rank #{s['avg_rank']:.0f}")
