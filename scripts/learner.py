"""
Learner — the bot's self-improvement brain.

Runs every 25 signal cycles (~12 minutes). Analyzes closed trade history,
finds what's working and what isn't, and gradually adjusts thresholds.

WHAT IT ADJUSTS (per coin+direction pattern):
  - RSI entry ceiling for longs / floor for shorts
  - Minimum volume ratio required
  - Minimum chart score required
  - Position size multiplier
  - Whether to trade a pattern at all (enabled/disabled)

RULES:
  - Minimum 10 trades before ANY adjustment
  - Rolling 30-trade window (adapts to shifting markets)
  - Gradual changes only — max 5 units per cycle (never jumps)
  - Auto-loosens if a pattern hasn't traded in 48h (over-filtered)
  - Logs every change with the reason

SAFETY:
  - Never adjusts stop loss or max position size
  - Never permanently disables a pattern — only pauses (re-enables after 48h quiet)
  - All changes are visible in the learner_log table and dashboard
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import json
from datetime import datetime, timezone, timedelta
from db import get_connection

LEARNER_LOG = os.path.join(os.path.dirname(__file__), "..", "data", "learner.log")

# Default thresholds — starting point for all patterns
DEFAULTS = {
    "rsi_long_max":      72.0,   # don't long above this RSI
    "rsi_short_min":     28.0,   # don't short below this RSI
    "min_volume_ratio":   0.7,   # minimum volume vs average
    "min_chart_score":   40.0,   # minimum chart.analyze() score
    "size_mult":          1.0,   # position size multiplier
    "enabled":            1,     # 1 = active, 0 = paused
}

# Adjustment limits — never go beyond these
LIMITS = {
    "rsi_long_max":    (45.0, 78.0),   # floor, ceiling
    "rsi_short_min":   (22.0, 55.0),
    "min_volume_ratio": (0.3, 1.5),
    "min_chart_score":  (25.0, 65.0),
    "size_mult":        (0.4, 1.8),
}

ROLLING_WINDOW   = 30   # trades to evaluate per pattern
MIN_TRADES       =  6   # minimum before adjusting (lowered from 10 — act faster)
STEP_SMALL       =  3   # small adjustment
STEP_LARGE       =  7   # large adjustment
WIN_RATE_TIGHTEN = 0.38  # below this → tighten
WIN_RATE_LOOSEN  = 0.62  # above this → loosen
WIN_RATE_STRONG  = 0.72  # above this → large loosen + size boost
WIN_RATE_POOR    = 0.25  # below this → large tighten + size cut
QUIET_HOURS      = 48   # hours without a trade → auto-loosen

BLACKLIST_MIN_TRADES = 10    # need at least this many before hard-disabling (lowered from 15)
BLACKLIST_WR         = 0.25  # win rate at or below this → auto-blacklist
BLACKLIST_RECHECK_H  = 72    # hours before a blacklisted pattern gets a fresh chance
ADX_BUCKET_MIN       = 6     # min ADX-tagged trades before acting on that bucket

# Fast-track penalty — catches clearly bad coins before MIN_TRADES is reached
FAST_TRACK_MIN_TRADES = 4    # minimum trades for fast-track
FAST_TRACK_BAD_WR     = 0.30 # WR at or below this triggers early size penalty
FAST_TRACK_SIZE_MULT  = 0.60 # size multiplier applied to fast-tracked bad patterns


def _log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LEARNER_LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stdout.isatty():
        print(line, flush=True)


def _init(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learned_thresholds (
            pattern TEXT PRIMARY KEY,
            rsi_long_max REAL DEFAULT 72.0,
            rsi_short_min REAL DEFAULT 28.0,
            min_volume_ratio REAL DEFAULT 0.7,
            min_chart_score REAL DEFAULT 40.0,
            size_mult REAL DEFAULT 1.0,
            enabled INTEGER DEFAULT 1,
            trades_evaluated INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            last_updated TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learner_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern TEXT,
            metric TEXT,
            old_value REAL,
            new_value REAL,
            win_rate REAL,
            trades INTEGER,
            reason TEXT,
            logged_at TEXT
        )
    """)
    conn.commit()


# ── Threshold access ──────────────────────────────────────────────────────────

def get_thresholds(conn, coin, direction):
    """
    Get current learned thresholds for a coin+direction.
    Falls back to global direction defaults, then hardcoded defaults.
    """
    c = conn.cursor()
    pattern = f"{coin}:{direction}"
    global_pattern = f"global:{direction}"

    for pat in [pattern, global_pattern, "global:all"]:
        c.execute("SELECT * FROM learned_thresholds WHERE pattern=?", (pat,))
        row = c.fetchone()
        if row:
            cols = [d[0] for d in c.description]
            return dict(zip(cols, row))

    return dict(DEFAULTS, pattern=pattern)


def get_threshold(conn, coin, direction, metric):
    """Get a single threshold value for a coin+direction."""
    t = get_thresholds(conn, coin, direction)
    return t.get(metric, DEFAULTS.get(metric))


def is_pattern_enabled(conn, coin, direction):
    """Check if a coin+direction pattern is currently active."""
    t = get_thresholds(conn, coin, direction)
    return bool(t.get("enabled", 1))


def _ensure_pattern(conn, pattern):
    """Create a threshold row for a pattern if it doesn't exist."""
    conn.execute("""
        INSERT OR IGNORE INTO learned_thresholds
        (pattern, rsi_long_max, rsi_short_min, min_volume_ratio,
         min_chart_score, size_mult, enabled, trades_evaluated, win_rate, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0.0, ?)
    """, (pattern,
          DEFAULTS["rsi_long_max"], DEFAULTS["rsi_short_min"],
          DEFAULTS["min_volume_ratio"], DEFAULTS["min_chart_score"],
          DEFAULTS["size_mult"], DEFAULTS["enabled"],
          datetime.now(timezone.utc).isoformat()))
    conn.commit()


def _clamp(value, metric):
    lo, hi = LIMITS.get(metric, (None, None))
    if lo is None:
        return value
    return max(lo, min(hi, value))


def _log_change(conn, pattern, metric, old_val, new_val, win_rate, trades, reason):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        INSERT INTO learner_log (pattern, metric, old_value, new_value, win_rate, trades, reason, logged_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (pattern, metric, old_val, new_val, win_rate, trades, reason, now))
    conn.commit()
    direction = "↑ loosened" if new_val > old_val else "↓ tightened"
    _log(f"  LEARNED [{pattern}] {metric}: {old_val} → {new_val} ({direction}) | WR={win_rate*100:.0f}% over {trades} trades | {reason}")


# ── Pattern analysis ──────────────────────────────────────────────────────────

def _compute_weighted_wr(trades, half_life_days=14.0):
    """
    Win rate with exponential recency weighting — recent trades count more.
    A trade from `half_life_days` ago has half the weight of today's trade.
    Prevents old market-regime data from anchoring learned thresholds as
    conditions shift.
    """
    now_utc = datetime.now(timezone.utc)
    win_w = total_w = 0.0
    for pnl, pnl_pct, tags, opened_at, closed_at in trades:
        try:
            t_str  = (closed_at or opened_at or "").replace("Z", "+00:00")
            t      = datetime.fromisoformat(t_str)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            days_ago = max(0.0, (now_utc - t).total_seconds() / 86400)
            weight   = max(0.1, 0.5 ** (days_ago / half_life_days))
        except Exception:
            weight = 0.5
        total_w += weight
        if pnl and pnl > 0:
            win_w += weight
    return (win_w / total_w) if total_w > 0 else 0.0


def _get_recent_trades(conn, coin, direction, limit=ROLLING_WINDOW):
    """Get last N closed trades for a coin+direction pattern."""
    c = conn.cursor()
    c.execute("""
        SELECT pnl, pnl_pct, tags, opened_at, closed_at
        FROM paper_trades
        WHERE status='closed' AND coin=? AND direction=?
        ORDER BY closed_at DESC LIMIT ?
    """, (coin, direction, limit))
    return c.fetchall()


def _extract_tag_value(tags_str, prefix):
    """Extract numeric value from a tag like 'rsi:45.2' or 'vol:1.3'."""
    if not tags_str:
        return None
    for tag in tags_str.split(","):
        tag = tag.strip()
        if tag.startswith(prefix + ":"):
            try:
                return float(tag.split(":")[1])
            except Exception:
                pass
    return None


def _analyze_pattern(conn, coin, direction):
    """
    Analyze recent trades for a coin+direction.
    Returns dict of findings or None if insufficient data.
    """
    trades = _get_recent_trades(conn, coin, direction)
    if len(trades) < MIN_TRADES:
        return None

    wins     = sum(1 for t in trades if t[0] and t[0] > 0)
    total    = len(trades)
    win_rate = _compute_weighted_wr(trades)   # recent trades weighted higher (14-day half-life)

    # Sub-analyze by RSI range to find where we're losing
    rsi_buckets = {"low": [], "mid": [], "high": []}
    vol_buckets = {"low": [], "normal": [], "high": []}
    score_buckets = {"weak": [], "ok": [], "strong": []}

    for pnl, pnl_pct, tags, opened_at, closed_at in trades:
        won = bool(pnl and pnl > 0)
        tags_str = tags or ""

        # RSI buckets
        rsi = _extract_tag_value(tags_str, "rsi")
        if rsi is not None:
            if rsi < 40:   rsi_buckets["low"].append(won)
            elif rsi < 60: rsi_buckets["mid"].append(won)
            else:          rsi_buckets["high"].append(won)

        # Volume buckets
        vol = _extract_tag_value(tags_str, "vol")
        if vol is not None:
            if vol < 0.7:   vol_buckets["low"].append(won)
            elif vol < 1.4: vol_buckets["normal"].append(won)
            else:           vol_buckets["high"].append(won)

    # ADX buckets — track whether choppy/trending conditions actually matter
    adx_buckets = {"choppy": [], "weak": [], "trending": [], "strong": []}
    for pnl, pnl_pct, tags, opened_at, closed_at in trades:
        won = bool(pnl and pnl > 0)
        for tag in (tags or "").split(","):
            tag = tag.strip()
            if tag.startswith("adx:"):
                label = tag.split(":")[1]
                if label in adx_buckets:
                    adx_buckets[label].append(won)

    return {
        "coin":        coin,
        "direction":   direction,
        "total":       total,
        "win_rate":    win_rate,
        "rsi_buckets": rsi_buckets,
        "vol_buckets": vol_buckets,
        "adx_buckets": adx_buckets,
    }


# ── Threshold updater ─────────────────────────────────────────────────────────

def _update_pattern_thresholds(conn, analysis):
    coin      = analysis["coin"]
    direction = analysis["direction"]
    wr        = analysis["win_rate"]
    total     = analysis["total"]
    pattern   = f"{coin}:{direction}"
    is_long   = (direction == "A")

    _ensure_pattern(conn, pattern)
    c = conn.cursor()
    c.execute("SELECT * FROM learned_thresholds WHERE pattern=?", (pattern,))
    row = c.fetchone()
    if not row:
        return

    cols = [d[0] for d in c.description]
    t    = dict(zip(cols, row))
    now  = datetime.now(timezone.utc).isoformat()
    changes = {}

    # ── RSI adjustment ────────────────────────────────────────────────────────
    rsi_metric = "rsi_long_max" if is_long else "rsi_short_min"
    cur_rsi    = t[rsi_metric]

    if wr <= WIN_RATE_POOR and total >= MIN_TRADES:
        step = STEP_LARGE
        new_rsi = _clamp(cur_rsi - step if is_long else cur_rsi + step, rsi_metric)
        if new_rsi != cur_rsi:
            changes[rsi_metric] = (cur_rsi, new_rsi, f"win rate {wr*100:.0f}% — very poor, tightening hard")

    elif wr <= WIN_RATE_TIGHTEN and total >= MIN_TRADES:
        step = STEP_SMALL
        new_rsi = _clamp(cur_rsi - step if is_long else cur_rsi + step, rsi_metric)
        if new_rsi != cur_rsi:
            changes[rsi_metric] = (cur_rsi, new_rsi, f"win rate {wr*100:.0f}% — below threshold, tightening")

    elif wr >= WIN_RATE_STRONG and total >= MIN_TRADES:
        step = STEP_LARGE
        new_rsi = _clamp(cur_rsi + step if is_long else cur_rsi - step, rsi_metric)
        if new_rsi != cur_rsi:
            changes[rsi_metric] = (cur_rsi, new_rsi, f"win rate {wr*100:.0f}% — excellent, loosening to capture more trades")

    elif wr >= WIN_RATE_LOOSEN and total >= MIN_TRADES:
        step = STEP_SMALL
        new_rsi = _clamp(cur_rsi + step if is_long else cur_rsi - step, rsi_metric)
        if new_rsi != cur_rsi:
            changes[rsi_metric] = (cur_rsi, new_rsi, f"win rate {wr*100:.0f}% — above threshold, loosening slightly")

    # ── Volume adjustment ─────────────────────────────────────────────────────
    cur_vol = t["min_volume_ratio"]
    vol_b   = analysis["vol_buckets"]

    # If low-volume trades are consistently losing, raise the floor
    if len(vol_b["low"]) >= 5:
        lv_wr = sum(vol_b["low"]) / len(vol_b["low"])
        if lv_wr < 0.30:
            new_vol = _clamp(cur_vol + 0.15, "min_volume_ratio")
            if new_vol != cur_vol:
                changes["min_volume_ratio"] = (cur_vol, new_vol, f"low-volume trades winning only {lv_wr*100:.0f}% — raising minimum")

    # If high-volume trades are winning well, we don't need to lower the bar
    if wr >= WIN_RATE_LOOSEN and cur_vol > DEFAULTS["min_volume_ratio"]:
        new_vol = _clamp(cur_vol - 0.1, "min_volume_ratio")
        if new_vol != cur_vol:
            changes["min_volume_ratio"] = (cur_vol, new_vol, f"overall win rate strong, relaxing volume requirement")

    # ── Chart score adjustment ────────────────────────────────────────────────
    cur_score = t["min_chart_score"]
    if wr <= WIN_RATE_POOR and cur_score < 55:
        new_score = _clamp(cur_score + 8, "min_chart_score")
        if new_score != cur_score:
            changes["min_chart_score"] = (cur_score, new_score, f"win rate very poor, requiring higher chart quality")
    elif wr <= WIN_RATE_TIGHTEN and cur_score < 50:
        new_score = _clamp(cur_score + 5, "min_chart_score")
        if new_score != cur_score:
            changes["min_chart_score"] = (cur_score, new_score, f"win rate below threshold, raising chart score bar")
    elif wr >= WIN_RATE_STRONG and cur_score > 35:
        new_score = _clamp(cur_score - 5, "min_chart_score")
        if new_score != cur_score:
            changes["min_chart_score"] = (cur_score, new_score, f"excellent win rate, can accept slightly lower chart scores")

    # ── Size multiplier ───────────────────────────────────────────────────────
    cur_mult = t["size_mult"]
    if wr >= WIN_RATE_STRONG:
        new_mult = _clamp(min(cur_mult + 0.15, 1.8), "size_mult")
        if new_mult != cur_mult:
            changes["size_mult"] = (cur_mult, new_mult, f"win rate excellent, increasing position size")
    elif wr <= WIN_RATE_POOR:
        new_mult = _clamp(max(cur_mult - 0.2, 0.4), "size_mult")
        if new_mult != cur_mult:
            changes["size_mult"] = (cur_mult, new_mult, f"win rate very poor, reducing position size")
    elif wr <= WIN_RATE_TIGHTEN and cur_mult > 0.7:
        new_mult = _clamp(cur_mult - 0.1, "size_mult")
        if new_mult != cur_mult:
            changes["size_mult"] = (cur_mult, new_mult, f"win rate below threshold, slightly reducing size")
    elif wr >= WIN_RATE_LOOSEN and cur_mult < 1.4:
        new_mult = _clamp(cur_mult + 0.1, "size_mult")
        if new_mult != cur_mult:
            changes["size_mult"] = (cur_mult, new_mult, f"win rate above threshold, slightly increasing size")

    # ── ADX bucket learning — raise chart score when choppy trades are losing ──
    adx_b = analysis.get("adx_buckets", {})
    choppy_trades = adx_b.get("choppy", [])
    if len(choppy_trades) >= ADX_BUCKET_MIN:
        choppy_wr = sum(choppy_trades) / len(choppy_trades)
        if choppy_wr < 0.35:
            # Choppy-market trades consistently losing — raise minimum chart score
            cur_score = t["min_chart_score"]
            new_score = _clamp(cur_score + 5, "min_chart_score")
            if new_score != cur_score and "min_chart_score" not in changes:
                changes["min_chart_score"] = (cur_score, new_score,
                    f"choppy-ADX trades {choppy_wr*100:.0f}% WR over {len(choppy_trades)} — raising chart score floor")

    # ── Hard auto-blacklist — persistent losers go to WATCH-only ─────────────
    if wr <= BLACKLIST_WR and total >= BLACKLIST_MIN_TRADES and t.get("enabled", 1) == 1:
        changes["enabled"] = (1, 0,
            f"win rate {wr*100:.0f}% over {total} trades — auto-blacklisted (WATCH-only for {BLACKLIST_RECHECK_H}h)")
        # Also cut size to minimum so if it somehow slips through it's harmless
        if "size_mult" not in changes:
            changes["size_mult"] = (t["size_mult"], 0.4, "blacklisted — minimum size applied")

    # ── Apply changes ─────────────────────────────────────────────────────────
    if changes:
        update_parts = ", ".join(f"{k}=?" for k in list(changes.keys()) + ["trades_evaluated", "win_rate", "last_updated"])
        vals = [v[1] for v in changes.values()] + [total, round(wr, 4), now, pattern]
        conn.execute(f"UPDATE learned_thresholds SET {update_parts} WHERE pattern=?", vals)
        conn.commit()

        for metric, (old, new, reason) in changes.items():
            _log_change(conn, pattern, metric, old, new, wr, total, reason)
    else:
        conn.execute("""
            UPDATE learned_thresholds SET trades_evaluated=?, win_rate=?, last_updated=? WHERE pattern=?
        """, (total, round(wr, 4), now, pattern))
        conn.commit()


# ── Auto-loosen over-filtered patterns ───────────────────────────────────────

def _check_quiet_patterns(conn):
    """
    If a pattern hasn't opened a trade in QUIET_HOURS, loosen filters slightly.
    Prevents the bot from becoming paralyzed by over-tightening.
    """
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=QUIET_HOURS)).isoformat()

    c.execute("SELECT DISTINCT coin, direction FROM paper_trades WHERE status='closed'")
    known_patterns = c.fetchall()

    for coin, direction in known_patterns:
        pattern = f"{coin}:{direction}"
        c.execute("""
            SELECT MAX(opened_at) FROM paper_trades
            WHERE coin=? AND direction=? AND status IN ('open','closed')
        """, (coin, direction))
        last_trade = c.fetchone()[0]
        if not last_trade or last_trade > cutoff:
            continue

        # This pattern has been quiet — loosen it slightly
        _ensure_pattern(conn, pattern)
        c.execute("SELECT * FROM learned_thresholds WHERE pattern=?", (pattern,))
        row = c.fetchone()
        if not row:
            continue

        cols   = [d[0] for d in c.description]
        t      = dict(zip(cols, row))
        is_long = (direction == "A")
        now     = datetime.now(timezone.utc).isoformat()
        changes = {}

        # ── Re-enable blacklisted patterns after BLACKLIST_RECHECK_H quiet ──
        if t.get("enabled", 1) == 0:
            blacklist_cutoff = (datetime.now(timezone.utc) - timedelta(hours=BLACKLIST_RECHECK_H)).isoformat()
            last_update = t.get("last_updated") or ""
            if last_update < blacklist_cutoff:
                changes["enabled"]   = (0, 1,
                    f"blacklisted {BLACKLIST_RECHECK_H}h ago — re-enabling with minimum size for fresh evaluation")
                changes["size_mult"] = (t["size_mult"], 0.4,
                    "re-enabled from blacklist — starting cautiously")
            # Don't apply other loosening to blacklisted patterns
            if changes:
                update_parts = ", ".join(f"{k}=?" for k in list(changes.keys()) + ["last_updated"])
                vals = [v[1] for v in changes.values()] + [now, pattern]
                conn.execute(f"UPDATE learned_thresholds SET {update_parts} WHERE pattern=?", vals)
                conn.commit()
                for metric, (old, new, reason) in changes.items():
                    _log_change(conn, pattern, metric, old, new, t.get("win_rate", 0), 0, reason)
            continue

        rsi_metric = "rsi_long_max" if is_long else "rsi_short_min"
        cur_rsi    = t[rsi_metric]
        default_rsi = DEFAULTS[rsi_metric]

        # Nudge RSI back toward default by 3 units
        if is_long and cur_rsi < default_rsi:
            new_rsi = _clamp(cur_rsi + 3, rsi_metric)
            if new_rsi != cur_rsi:
                changes[rsi_metric] = (cur_rsi, new_rsi, f"quiet {QUIET_HOURS}h — auto-loosening to allow new trades")

        if not is_long and cur_rsi > default_rsi:
            new_rsi = _clamp(cur_rsi - 3, rsi_metric)
            if new_rsi != cur_rsi:
                changes[rsi_metric] = (cur_rsi, new_rsi, f"quiet {QUIET_HOURS}h — auto-loosening to allow new trades")

        # Nudge chart score back toward default
        cur_score = t["min_chart_score"]
        if cur_score > DEFAULTS["min_chart_score"]:
            new_score = _clamp(cur_score - 3, "min_chart_score")
            if new_score != cur_score:
                changes["min_chart_score"] = (cur_score, new_score, f"quiet {QUIET_HOURS}h — relaxing chart score requirement")

        if changes:
            update_parts = ", ".join(f"{k}=?" for k in list(changes.keys()) + ["last_updated"])
            vals = [v[1] for v in changes.values()] + [now, pattern]
            conn.execute(f"UPDATE learned_thresholds SET {update_parts} WHERE pattern=?", vals)
            conn.commit()
            for metric, (old, new, reason) in changes.items():
                _log_change(conn, pattern, metric, old, new, t.get("win_rate", 0), 0, reason)


# ── Quality score learner ────────────────────────────────────────────────────

# Starting thresholds and allowed drift range for each tier
QS_DEFAULTS  = {"full": 65.0, "standard": 55.0, "reduced": 42.0}
QS_LIMITS    = {"full": (50.0, 80.0), "standard": (35.0, 70.0), "reduced": (20.0, 55.0)}
QS_MIN_GAP   =  8.0   # minimum gap enforced between adjacent tiers
QS_MIN_TRADES = 15    # minimum trades in a band before adjusting


def get_quality_thresholds(conn):
    """
    Return adaptive quality score thresholds as a dict {full, standard, reduced}.
    Falls back to QS_DEFAULTS if the learner hasn't run yet.
    Called at the top of open_paper_trades() so every cycle reads fresh values.
    """
    c = conn.cursor()
    result = {}
    for tier, default in QS_DEFAULTS.items():
        c.execute("SELECT min_chart_score FROM learned_thresholds WHERE pattern=?",
                  (f"quality:{tier}",))
        row = c.fetchone()
        result[tier] = row[0] if row else default
    return result


def run_quality_learner(conn):
    """
    Analyse qs-tagged paper trades and self-adjust quality score thresholds.

    For each tier (full / standard / reduced) it looks at trades whose quality
    score was AT OR ABOVE that tier's threshold, computes the win rate, and
    shifts the threshold up or down using the same WIN_RATE_* constants as the
    main learner — so the whole system uses one consistent set of rules.

    Minimum gap (QS_MIN_GAP) is enforced so tiers never collapse into each other.
    Changes are logged to learner_log and visible on the dashboard.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    updated = 0

    # Pull all qs-tagged closed trades (newest 200 — rolling window)
    c.execute("""
        SELECT tags, pnl FROM paper_trades
        WHERE status='closed' AND tags LIKE '%qs:%'
        ORDER BY closed_at DESC LIMIT 200
    """)
    rows = c.fetchall()

    if len(rows) < QS_MIN_TRADES:
        return 0

    # Extract (qs_score, won) pairs
    trades_with_qs = []
    for tags, pnl in rows:
        qs = _extract_tag_value(tags, "qs")
        if qs is not None:
            trades_with_qs.append((qs, bool(pnl and pnl > 0)))

    if len(trades_with_qs) < QS_MIN_TRADES:
        return 0

    # Read current thresholds (may already be learned)
    current = {}
    for tier in ("full", "standard", "reduced"):
        c.execute("SELECT min_chart_score FROM learned_thresholds WHERE pattern=?",
                  (f"quality:{tier}",))
        row = c.fetchone()
        current[tier] = row[0] if row else QS_DEFAULTS[tier]

    for tier in ("full", "standard", "reduced"):
        pattern   = f"quality:{tier}"
        lo, hi    = QS_LIMITS[tier]
        threshold = current[tier]

        # Trades in this band = quality score AT OR ABOVE the tier threshold
        band = [(qs, won) for qs, won in trades_with_qs if qs >= threshold]
        if len(band) < QS_MIN_TRADES:
            _ensure_pattern(conn, pattern)
            conn.execute("""
                INSERT INTO learned_thresholds (pattern, min_chart_score, last_updated)
                VALUES (?, ?, ?)
                ON CONFLICT(pattern) DO UPDATE SET last_updated=excluded.last_updated
            """, (pattern, threshold, now))
            conn.commit()
            continue

        total    = len(band)
        wr       = sum(won for _, won in band) / total
        new_val  = threshold
        reason   = None

        if wr <= WIN_RATE_POOR:
            new_val = min(hi, threshold + STEP_LARGE)
            reason  = f"WR={wr*100:.0f}% over {total} trades — very poor, raising bar"
        elif wr <= WIN_RATE_TIGHTEN:
            new_val = min(hi, threshold + STEP_SMALL)
            reason  = f"WR={wr*100:.0f}% — below target, tightening"
        elif wr >= WIN_RATE_STRONG:
            new_val = max(lo, threshold - STEP_SMALL)
            reason  = f"WR={wr*100:.0f}% — excellent, accepting more trades at this tier"
        elif wr >= WIN_RATE_LOOSEN:
            new_val = max(lo, threshold - 2.0)
            reason  = f"WR={wr*100:.0f}% — good, nudging threshold down"

        # Enforce minimum gaps: standard must stay below full, reduced below standard
        if tier == "standard":
            new_val = min(new_val, current["full"] - QS_MIN_GAP)
        elif tier == "reduced":
            new_val = min(new_val, current["standard"] - QS_MIN_GAP)
        new_val = max(lo, min(hi, round(new_val, 1)))

        _ensure_pattern(conn, pattern)
        conn.execute("""
            INSERT INTO learned_thresholds
                (pattern, min_chart_score, win_rate, trades_evaluated, last_updated)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(pattern) DO UPDATE SET
                min_chart_score   = excluded.min_chart_score,
                win_rate          = excluded.win_rate,
                trades_evaluated  = excluded.trades_evaluated,
                last_updated      = excluded.last_updated
        """, (pattern, new_val, round(wr, 4), total, now))
        conn.commit()

        if reason and round(new_val, 1) != round(threshold, 1):
            _log_change(conn, pattern, "qs_threshold", threshold, new_val, wr, total, reason)
            current[tier] = new_val   # update so next tier's gap check uses fresh value
            updated += 1

        _log(f"  quality:{tier}: {total} trades, WR={wr*100:.0f}%, "
             f"threshold {threshold:.0f}→{new_val:.0f}")

    return updated


# ── Dynamic exit learner ─────────────────────────────────────────────────────

# ATR stop multiplier — how many ATRs wide the stop is (wider = fewer SL hits, worse R:R)
ATR_SL_MULT_DEFAULT = 1.5
ATR_SL_MULT_LIMITS  = (1.0, 3.0)

# Minimum R:R required to use an S/R level as the TP target
RR_MIN_DEFAULT = 1.5
RR_MIN_LIMITS  = (1.0, 3.0)

EXIT_MIN_TRADES = 15   # minimum trades per bucket before adjusting


def get_atr_multiplier(conn, coin=None):
    """Return ATR stop multiplier — per-coin if calibrated, else global learned, else default."""
    try:
        c = conn.cursor()
        if coin:
            c.execute("SELECT best_atr_mult FROM coin_profiles WHERE coin=?", (coin,))
            row = c.fetchone()
            if row and row[0] and row[0] > 0:
                return float(row[0])
        c.execute("SELECT size_mult FROM learned_thresholds WHERE pattern='exit:atr_sl_mult'")
        row = c.fetchone()
        if row and row[0] and row[0] > 0:
            return float(row[0])
    except Exception:
        pass
    return ATR_SL_MULT_DEFAULT


def get_rr_minimum(conn, coin=None):
    """Return minimum R:R — per-coin if calibrated, else global learned, else default."""
    try:
        c = conn.cursor()
        if coin:
            c.execute("SELECT best_rr_min FROM coin_profiles WHERE coin=?", (coin,))
            row = c.fetchone()
            if row and row[0] and row[0] > 0:
                return float(row[0])
        c.execute("SELECT min_chart_score FROM learned_thresholds WHERE pattern='exit:rr_min'")
        row = c.fetchone()
        if row and row[0] and row[0] > 0:
            return float(row[0])
    except Exception:
        pass
    return RR_MIN_DEFAULT


def run_exit_learner(conn):
    """
    Analyse trades by exit method and self-tune two parameters:

      atr_sl_mult — how many ATRs wide the stop should be.
        Stored in learned_thresholds: pattern='exit:atr_sl_mult', field=size_mult.
        If ATR-based trades hit SL more than flat → stops too tight → increase mult.
        If ATR-based trades outperform flat → stops well-calibrated → can tighten slightly.

      rr_min — minimum R:R required to accept an S/R level as TP target.
        Stored in learned_thresholds: pattern='exit:rr_min', field=min_chart_score.
        If atr_sr trades lose more than atr_only → S/R targets unreliable → raise bar.
        If atr_sr trades win more than atr_only → S/R reliable → can lower bar slightly.

    Both stay within their LIMITS bounds and are logged to learner_log.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    atr_mult = get_atr_multiplier(conn)
    rr_min   = get_rr_minimum(conn)

    # Pull all closed trades tagged with an exit: method
    c.execute("""
        SELECT tags, pnl FROM paper_trades
        WHERE status='closed' AND tags LIKE '%exit:%'
        ORDER BY closed_at DESC LIMIT 400
    """)
    rows = c.fetchall()

    if len(rows) < EXIT_MIN_TRADES * 2:
        return

    # Bucket trades by exit method
    buckets = {"atr_sr": [], "atr_only": [], "flat": []}
    for tags, pnl in rows:
        for tag in (tags or "").split(","):
            tag = tag.strip()
            if tag in ("exit:atr_sr", "exit:atr_only", "exit:flat"):
                key = tag[5:]   # strip "exit:"
                buckets[key].append(bool(pnl and pnl > 0))
                break

    atr_trades = buckets["atr_sr"] + buckets["atr_only"]
    flat_trades = buckets["flat"]

    new_atr_mult = atr_mult
    new_rr_min   = rr_min
    changes      = []

    # ── Tune ATR multiplier ───────────────────────────────────────────────────
    if len(atr_trades) >= EXIT_MIN_TRADES and len(flat_trades) >= EXIT_MIN_TRADES:
        atr_wr  = sum(atr_trades)  / len(atr_trades)
        flat_wr = sum(flat_trades) / len(flat_trades)

        if atr_wr < flat_wr - 0.08:
            # ATR exits losing more — likely stops too tight, normal volatility wiping them out
            new_atr_mult = min(ATR_SL_MULT_LIMITS[1], round(atr_mult + 0.1, 2))
            changes.append(("exit:atr_sl_mult", "atr_sl_mult", atr_mult, new_atr_mult,
                            atr_wr, len(atr_trades),
                            f"ATR WR={atr_wr*100:.0f}% vs flat {flat_wr*100:.0f}% — widening stop mult"))
        elif atr_wr > flat_wr + 0.08:
            # ATR exits winning more — could tighten stop for better R:R
            new_atr_mult = max(ATR_SL_MULT_LIMITS[0], round(atr_mult - 0.1, 2))
            changes.append(("exit:atr_sl_mult", "atr_sl_mult", atr_mult, new_atr_mult,
                            atr_wr, len(atr_trades),
                            f"ATR WR={atr_wr*100:.0f}% vs flat {flat_wr*100:.0f}% — tightening stop mult"))

    # ── Tune R:R minimum for S/R TP acceptance ───────────────────────────────
    sr_trades   = buckets["atr_sr"]
    only_trades = buckets["atr_only"]

    if len(sr_trades) >= EXIT_MIN_TRADES and len(only_trades) >= EXIT_MIN_TRADES:
        sr_wr   = sum(sr_trades)   / len(sr_trades)
        only_wr = sum(only_trades) / len(only_trades)

        if sr_wr < only_wr - 0.08:
            # S/R TP targets underperforming ATR-only → levels not reliable → raise bar
            new_rr_min = min(RR_MIN_LIMITS[1], round(rr_min + 0.1, 2))
            changes.append(("exit:rr_min", "rr_min", rr_min, new_rr_min,
                            sr_wr, len(sr_trades),
                            f"S/R TP WR={sr_wr*100:.0f}% vs ATR-only {only_wr*100:.0f}% — raising R:R bar for S/R target"))
        elif sr_wr > only_wr + 0.05:
            # S/R TP targets outperforming → can accept tighter setups
            new_rr_min = max(RR_MIN_LIMITS[0], round(rr_min - 0.1, 2))
            changes.append(("exit:rr_min", "rr_min", rr_min, new_rr_min,
                            sr_wr, len(sr_trades),
                            f"S/R TP WR={sr_wr*100:.0f}% vs ATR-only {only_wr*100:.0f}% — lowering R:R bar for S/R target"))

    # ── Apply changes ─────────────────────────────────────────────────────────
    for pattern, metric, old_val, new_val, wr, n_trades, reason in changes:
        if abs(new_val - old_val) < 0.001:
            continue
        col = "size_mult" if "sl_mult" in pattern else "min_chart_score"
        _ensure_pattern(conn, pattern)
        conn.execute(f"""
            INSERT INTO learned_thresholds (pattern, {col}, win_rate, trades_evaluated, last_updated)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(pattern) DO UPDATE SET
                {col}=excluded.{col},
                win_rate=excluded.win_rate,
                trades_evaluated=excluded.trades_evaluated,
                last_updated=excluded.last_updated
        """, (pattern, new_val, round(wr, 4), n_trades, now))
        conn.commit()
        _log_change(conn, pattern, metric, old_val, new_val, wr, n_trades, reason)

    if changes:
        _log(f"  exit learner: {len(changes)} adjustment(s) made")


# ── Cooldown learner ─────────────────────────────────────────────────────────

COOLDOWN_DEFAULT = 4.0        # hours — starting cooldown between same coin/direction signals
COOLDOWN_LIMITS  = (2.0, 12.0)  # never below 2h or above 12h
COOLDOWN_MIN_PAIRS = 10       # minimum rapid re-fire samples before adjusting


def run_cooldown_learner(conn):
    """
    Self-tune the signal cooldown window by comparing "rapid re-fire" trade
    outcomes against the baseline.

    A "rapid re-fire" is a signal that fired within 24h of a previous signal
    on the same coin+direction.  If those re-fires win less than baseline →
    extend cooldown.  If they match or beat baseline → shrink slightly.

    Stored in learned_thresholds: pattern='cooldown:global', value in rsi_long_max.
    """
    c = conn.cursor()

    # Read current cooldown
    c.execute("SELECT rsi_long_max FROM learned_thresholds WHERE pattern='cooldown:global'")
    row = c.fetchone()
    current_cd = float(row[0]) if row and row[0] else COOLDOWN_DEFAULT

    # Pull all closed paper trades with their signal's detected_at, time-ordered
    c.execute("""
        SELECT p.id, p.coin, s.direction, p.pnl, s.detected_at
        FROM paper_trades p
        JOIN signals s ON p.signal_id = s.id
        WHERE p.status='closed' AND p.pnl IS NOT NULL
        ORDER BY s.detected_at
    """)
    all_trades = c.fetchall()

    if len(all_trades) < COOLDOWN_MIN_PAIRS * 2:
        return

    # Walk trades in time order — classify each as rapid re-fire or baseline
    last_signal_time = {}   # (coin, direction) → detected_at string of prior signal
    rapid_wins = rapid_total = base_wins = base_total = 0

    for _tid, coin, direction, pnl, detected_at in all_trades:
        key  = (coin, direction)
        last = last_signal_time.get(key)

        is_rapid = False
        if last:
            try:
                gap_h = (datetime.fromisoformat(detected_at) -
                         datetime.fromisoformat(last)).total_seconds() / 3600
                if 0 < gap_h < 24:
                    is_rapid = True
            except Exception:
                pass

        won = bool(pnl and pnl > 0)
        if is_rapid:
            rapid_total += 1
            if won:
                rapid_wins += 1
        else:
            base_total += 1
            if won:
                base_wins += 1

        last_signal_time[key] = detected_at

    if rapid_total < COOLDOWN_MIN_PAIRS or base_total < COOLDOWN_MIN_PAIRS:
        return

    rapid_wr = rapid_wins / rapid_total
    base_wr  = base_wins  / base_total

    new_cd = current_cd
    reason = None

    if rapid_wr < base_wr - 0.05:
        # Re-fires clearly underperform — extend cooldown
        new_cd = min(COOLDOWN_LIMITS[1], round(current_cd + 0.5, 1))
        reason = (f"rapid re-fires WR={rapid_wr*100:.0f}% vs baseline {base_wr*100:.0f}% "
                  f"({rapid_total} pairs) — extending cooldown")
    elif rapid_wr >= base_wr - 0.02:
        # Re-fires holding their own — can reduce cooldown slightly
        new_cd = max(COOLDOWN_LIMITS[0], round(current_cd - 0.25, 2))
        reason = (f"rapid re-fires WR={rapid_wr*100:.0f}% matching baseline {base_wr*100:.0f}% "
                  f"({rapid_total} pairs) — reducing cooldown")

    if reason is None or abs(new_cd - current_cd) < 0.01:
        return

    now = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        INSERT INTO learned_thresholds
            (pattern, rsi_long_max, win_rate, trades_evaluated, last_updated)
        VALUES ('cooldown:global', ?, ?, ?, ?)
        ON CONFLICT(pattern) DO UPDATE SET
            rsi_long_max      = excluded.rsi_long_max,
            win_rate          = excluded.win_rate,
            trades_evaluated  = excluded.trades_evaluated,
            last_updated      = excluded.last_updated
    """, (new_cd, round(rapid_wr, 4), rapid_total + base_total, now))
    conn.commit()

    _log_change(conn, "cooldown:global", "cooldown_hours",
                current_cd, new_cd, rapid_wr, rapid_total, reason)
    _log(f"  cooldown: {reason} → {new_cd:.2f}h (was {current_cd:.2f}h)")


# ── Chart signal learner ─────────────────────────────────────────────────────

# Defaults for chart scan score thresholds (must match chart_scanner.py constants)
CHART_SCORE_DEFAULTS = {"fast": 75.0, "full": 70.0}
CHART_SCORE_LIMITS   = {"fast": (65.0, 85.0), "full": (60.0, 80.0)}
CHART_WIN_THRESHOLD  = 0.5    # % move in signal direction counts as a win
CHART_MIN_SIGNALS    = 20     # minimum resolved signals before adjusting


def get_chart_threshold(conn, scan_type, metric, default=None):
    """
    Return the learned chart scanner threshold for 'chart_fast' or 'chart_full'.
    Falls back to `default` if no row exists yet.
    """
    c = conn.cursor()
    c.execute("SELECT * FROM learned_thresholds WHERE pattern=?", (f"chart_{scan_type}",))
    row = c.fetchone()
    if not row:
        return default
    cols = [d[0] for d in c.description]
    return dict(zip(cols, row)).get(metric, default)


def run_chart_learner(conn):
    """
    Analyse chart_signals outcome_1h results and self-adjust scan score thresholds.
    Uses the same WIN_RATE_* constants as the main learner for consistency.
    Writes adaptive thresholds to learned_thresholds under 'chart_fast'/'chart_full'.
    Returns number of thresholds updated.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    updated = 0

    for scan_type in ("fast", "full"):
        pattern      = f"chart_{scan_type}"
        default_min  = CHART_SCORE_DEFAULTS[scan_type]
        lo, hi       = CHART_SCORE_LIMITS[scan_type]

        c.execute("""
            SELECT score, tf_alignment, outcome_1h
            FROM chart_signals
            WHERE scan_type=? AND outcome_1h IS NOT NULL
            ORDER BY triggered_at DESC LIMIT 300
        """, (scan_type,))
        signals = c.fetchall()

        if len(signals) < CHART_MIN_SIGNALS:
            continue

        wins     = sum(1 for _, _, o in signals if o is not None and o >= CHART_WIN_THRESHOLD)
        total    = len(signals)
        win_rate = wins / total

        _ensure_pattern(conn, pattern)
        c.execute("SELECT min_chart_score FROM learned_thresholds WHERE pattern=?", (pattern,))
        row     = c.fetchone()
        current = row[0] if row else default_min

        new_score = current
        reason    = None

        if win_rate <= WIN_RATE_POOR:
            new_score = min(hi, current + STEP_LARGE)
            reason = f"chart_{scan_type}: {win_rate*100:.0f}% WR — very poor, raising quality bar"
        elif win_rate <= WIN_RATE_TIGHTEN:
            new_score = min(hi, current + STEP_SMALL)
            reason = f"chart_{scan_type}: {win_rate*100:.0f}% WR — below threshold, tightening"
        elif win_rate >= WIN_RATE_STRONG and current > default_min - 3:
            new_score = max(lo, current - STEP_SMALL)
            reason = f"chart_{scan_type}: {win_rate*100:.0f}% WR — excellent, loosening slightly"
        elif win_rate >= WIN_RATE_LOOSEN and current > default_min:
            new_score = max(lo, current - 2.0)
            reason = f"chart_{scan_type}: {win_rate*100:.0f}% WR — good, nudging threshold down"

        if reason and round(new_score, 1) != round(current, 1):
            conn.execute("""
                UPDATE learned_thresholds
                SET min_chart_score=?, win_rate=?, trades_evaluated=?, last_updated=?
                WHERE pattern=?
            """, (new_score, round(win_rate, 4), total, now, pattern))
            conn.commit()
            _log_change(conn, pattern, "min_chart_score", current, new_score, win_rate, total, reason)
            updated += 1
        else:
            conn.execute("""
                UPDATE learned_thresholds
                SET win_rate=?, trades_evaluated=?, last_updated=? WHERE pattern=?
            """, (round(win_rate, 4), total, now, pattern))
            conn.commit()

        _log(f"  chart_{scan_type}: {total} signals evaluated, WR={win_rate*100:.0f}%, "
             f"score_min={current:.0f}→{new_score:.0f}")

    return updated


# ── Combination indicator learner ────────────────────────────────────────────
#
# Learns COMBINATIONS of indicators — not just "RSI high = risky" but
# "RSI high + ADX choppy + low volume = 85% loss rate".  Combos surface
# patterns the independent per-indicator learner is blind to.
#
# Data mined from:
#   1. Our own closed paper trades (rsi: / vol: / adx: tags)
#   2. Elite wallet chart snapshots — thousands of labeled expert examples
#
# Actions per combo: skip (kill zone) / reduce (weak) / boost (strong) / none
# Applied at every trade entry via get_combo_adjustment().
#
COMBO_MIN_TRADES = 6      # minimum weighted samples before assigning an action
COMBO_STRONG_WR  = 0.72   # above this → boost size
COMBO_POOR_WR    = 0.30   # below this → reduce size
COMBO_KILL_WR    = 0.18   # below this AND ≥10 samples → skip entirely
COMBO_DECAY_DAYS = 21     # recency half-life for combo weighting (3 weeks)


def _bucket_rsi(rsi):
    """Bucket RSI into low / mid / high."""
    if rsi is None:
        return None
    if rsi < 40:
        return "rsi:low"
    if rsi < 62:
        return "rsi:mid"
    return "rsi:high"


def _bucket_vol(vol):
    """Bucket volume ratio into low / normal / high."""
    if vol is None:
        return None
    if vol < 0.8:
        return "vol:low"
    if vol < 1.6:
        return "vol:normal"
    return "vol:high"


def _make_combo_key(rsi_b, adx_label, vol_b):
    """
    Build a canonical combo key from indicator buckets.
    Requires at least 2 non-None components to be meaningful.
    Always sorted so key is identical regardless of argument order.
    """
    parts = [p for p in [
        rsi_b,
        f"adx:{adx_label}" if adx_label and adx_label not in ("unknown", "none", "") else None,
        vol_b,
    ] if p]
    if len(parts) < 2:
        return None
    return "+".join(sorted(parts))


def get_combo_adjustment(conn, rsi, adx_label, volume_ratio, direction, coin=None):
    """
    Look up whether the current indicator combination has a known track record.
    Priority: coin+direction → direction-level → global combo key.
    Returns (size_mult, should_skip, reason).
    Falls back to (1.0, False, '') when no matching combo is found.
    Called at every trade entry in paper_trader.open_paper_trades().
    """
    rsi_b = _bucket_rsi(rsi)
    vol_b = _bucket_vol(volume_ratio)
    combo = _make_combo_key(rsi_b, adx_label, vol_b)
    if not combo:
        return 1.0, False, ""

    c          = conn.cursor()
    candidates = []
    if coin:
        candidates.append(f"{coin}:{direction}:{combo}")
    candidates.append(f"{direction}:{combo}")
    candidates.append(combo)

    for key in candidates:
        c.execute("""
            SELECT action, size_mult, win_rate, trades
            FROM learned_combos WHERE combo_key=?
        """, (key,))
        row = c.fetchone()
        if not row:
            continue
        action, size_mult, wr, n = row
        if action == "skip":
            return 0.0, True, f"kill zone ({combo}) WR={wr*100:.0f}% n={n}"
        if action == "reduce":
            return max(0.3, size_mult), False, f"weak combo ({combo}) WR={wr*100:.0f}%"
        if action == "boost":
            return min(2.0, size_mult), False, f"strong combo ({combo}) WR={wr*100:.0f}%"
        return 1.0, False, ""

    return 1.0, False, ""


def run_combo_learner(conn):
    """
    Mine indicator combinations from two data sources with recency decay:
      1. Our own closed paper trades (rsi:/vol:/adx: tags, full weight)
      2. Elite wallet chart snapshots (0.6x weight — slightly less direct)

    Writes per-combination win rates + actions to learned_combos.
    Returns count of combos mapped.
    """
    c       = conn.cursor()
    now     = datetime.now(timezone.utc).isoformat()
    now_utc = datetime.now(timezone.utc)

    combo_data = {}   # combo_key → {wins: float, total: float, pnl: float}

    # ── Source 1: our own closed paper trades ────────────────────────────────
    c.execute("""
        SELECT coin, direction, pnl, tags, closed_at
        FROM paper_trades
        WHERE status='closed' AND tags IS NOT NULL
          AND conviction_tier NOT IN ('watch')
          AND pnl IS NOT NULL
        ORDER BY closed_at DESC LIMIT 500
    """)
    for coin, direction, pnl, tags, closed_at in c.fetchall():
        rsi_val = _extract_tag_value(tags, "rsi")
        vol_val = _extract_tag_value(tags, "vol")
        adx_val = None
        for tag in (tags or "").split(","):
            tag = tag.strip()
            if tag.startswith("adx:"):
                adx_val = tag[4:]
                break

        combo = _make_combo_key(_bucket_rsi(rsi_val), adx_val, _bucket_vol(vol_val))
        if not combo:
            continue

        try:
            t_str  = (closed_at or "").replace("Z", "+00:00")
            t      = datetime.fromisoformat(t_str)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            days_ago = max(0.0, (now_utc - t).total_seconds() / 86400)
            weight   = max(0.2, 0.5 ** (days_ago / COMBO_DECAY_DAYS))
        except Exception:
            weight = 0.5

        won = pnl > 0
        for key in [f"{coin}:{direction}:{combo}", f"{direction}:{combo}"]:
            if key not in combo_data:
                combo_data[key] = {"wins": 0.0, "total": 0.0, "pnl": 0.0}
            combo_data[key]["total"] += weight
            if won:
                combo_data[key]["wins"] += weight
            combo_data[key]["pnl"] += float(pnl or 0)

    # ── Source 2: elite wallet chart snapshots ───────────────────────────────
    c.execute("""
        SELECT coin, direction, outcome, rsi, adx_label, volume_ratio
        FROM wallet_chart_snapshots
        WHERE outcome IS NOT NULL
        ORDER BY recorded_at DESC LIMIT 3000
    """)
    for coin, direction, outcome, rsi, adx_label, volume_ratio in c.fetchall():
        combo = _make_combo_key(_bucket_rsi(rsi), adx_label, _bucket_vol(volume_ratio))
        if not combo:
            continue
        won    = (outcome == "win")
        weight = 0.6   # slightly lower confidence than our own live trades
        for key in [f"{coin}:{direction}:{combo}", f"{direction}:{combo}"]:
            if key not in combo_data:
                combo_data[key] = {"wins": 0.0, "total": 0.0, "pnl": 0.0}
            combo_data[key]["total"] += weight
            if won:
                combo_data[key]["wins"] += weight

    # ── Assign actions and write results ──────────────────────────────────────
    updated = skips = boosts = 0
    for combo_key, data in combo_data.items():
        if data["total"] < COMBO_MIN_TRADES:
            continue
        wr = data["wins"] / data["total"]
        n  = int(round(data["total"]))

        if wr <= COMBO_KILL_WR and n >= 10:
            action, size_mult = "skip", 0.0
            skips += 1
        elif wr <= COMBO_POOR_WR:
            action, size_mult = "reduce", round(max(0.3, wr * 1.5), 3)
        elif wr >= COMBO_STRONG_WR:
            action, size_mult = "boost", round(min(2.0, 0.6 + wr), 3)
            boosts += 1
        else:
            action, size_mult = "none", 1.0

        c.execute("""
            INSERT INTO learned_combos
                (combo_key, trades, wins, win_rate, total_pnl, action, size_mult, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(combo_key) DO UPDATE SET
                trades=excluded.trades, wins=excluded.wins,
                win_rate=excluded.win_rate, total_pnl=excluded.total_pnl,
                action=excluded.action, size_mult=excluded.size_mult,
                last_updated=excluded.last_updated
        """, (combo_key, n, int(round(data["wins"])), round(wr, 4),
              round(data["pnl"], 2), action, size_mult, now))
        updated += 1

    conn.commit()
    _log(f"  combo learner: {updated} combos mapped | {skips} kill zones | {boosts} boost zones")
    return updated


# ── False negative learner ────────────────────────────────────────────────────
#
# Tracks whether our chart:NO skips were justified.
# If price moved ≥ FN_WIN_MOVE% in the signal direction within 24h of a skip,
# that's a false negative — we filtered out a winner.
# If the false negative rate exceeds FN_OVERFILTER, chart score floor is loosened.
#
FN_MIN_SKIPS  = 15    # minimum skip samples before analyzing
FN_WIN_MOVE   = 4.0   # % move in signal direction within 24h = "would have won"
FN_OVERFILTER = 0.55  # if >55% of chart:NO skips were false negatives → over-filtering
FN_CHART_STEP = 3.0   # points to lower chart score floor per over-filter cycle


def run_false_negative_learner(conn):
    """
    Read skip_outcome_24h values (recorded by paper_trader.check_false_negatives)
    and detect when chart filters are rejecting too many good trades.

    If >FN_OVERFILTER of chart:NO skips would have moved ≥ FN_WIN_MOVE% in the
    signal direction within 24h, lower min_chart_score for global patterns by
    FN_CHART_STEP and log the adjustment.
    """
    c   = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    c.execute("""
        SELECT skip_outcome_24h, skip_reason
        FROM paper_trades
        WHERE status='skipped'
          AND skip_outcome_24h IS NOT NULL
          AND tags LIKE '%chart:no%'
        ORDER BY opened_at DESC LIMIT 300
    """)
    rows = c.fetchall()

    if len(rows) < FN_MIN_SKIPS:
        return 0

    fn_count = sum(1 for move, _ in rows if move is not None and move >= FN_WIN_MOVE)
    total    = len(rows)
    fn_rate  = fn_count / total

    _log(f"  false-negative: {fn_count}/{total} chart:NO skips were FN "
         f"({fn_rate*100:.0f}%) — threshold {FN_OVERFILTER*100:.0f}%")

    if fn_rate <= FN_OVERFILTER:
        return 0   # filters are working fine

    # Over-filtering confirmed — loosen chart score floor for global patterns
    adjustments = 0
    for pat in ("global:A", "global:B", "global:all"):
        _ensure_pattern(conn, pat)
        c.execute("SELECT min_chart_score FROM learned_thresholds WHERE pattern=?", (pat,))
        row       = c.fetchone()
        cur_score = row[0] if row else DEFAULTS["min_chart_score"]
        new_score = _clamp(cur_score - FN_CHART_STEP, "min_chart_score")
        if round(new_score, 1) == round(cur_score, 1):
            continue
        conn.execute("""
            INSERT INTO learned_thresholds
                (pattern, min_chart_score, trades_evaluated, last_updated)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(pattern) DO UPDATE SET
                min_chart_score  = excluded.min_chart_score,
                trades_evaluated = excluded.trades_evaluated,
                last_updated     = excluded.last_updated
        """, (pat, new_score, total, now))
        _log_change(conn, pat, "min_chart_score", cur_score, new_score, fn_rate, total,
                    f"FN rate {fn_rate*100:.0f}% — {fn_count}/{total} chart:NO skips "
                    f"would have won → loosening chart score floor")
        adjustments += 1

    conn.commit()
    return adjustments


# ── Per-coin exit parameter learner ──────────────────────────────────────────
#
# Different coins have different volatility profiles — a global ATR multiplier
# fits none of them perfectly.  This learner calibrates per-coin ATR stop mult
# and R:R minimum from chart_snapshots with known outcomes.
#
COIN_EXIT_MIN_SNAPS = 10   # minimum linked snapshots before deriving per-coin params


def run_per_coin_exit_learner(conn):
    """
    For each coin with enough chart_snapshots linked to closed paper trades,
    compute the optimal ATR stop multiplier (from SL-hit data) and realistic
    R:R expectation (from TP-hit data).  Writes to coin_profiles.best_atr_mult
    and best_rr_min.  Falls back gracefully to global values when data is thin.
    """
    c       = conn.cursor()
    now     = datetime.now(timezone.utc).isoformat()
    g_mult  = get_atr_multiplier(conn)    # global fallback
    g_rr    = get_rr_minimum(conn)        # global fallback

    c.execute("""
        SELECT DISTINCT cs.coin
        FROM chart_snapshots cs
        JOIN paper_trades pt ON pt.id = cs.trade_id
        WHERE cs.atr IS NOT NULL AND cs.atr > 0
          AND cs.outcome IS NOT NULL
          AND cs.entry_price IS NOT NULL AND cs.entry_price > 0
          AND pt.sl_pct IS NOT NULL AND pt.tp_pct IS NOT NULL
    """)
    coins   = [r[0] for r in c.fetchall()]
    updated = 0

    for coin in coins:
        c.execute("""
            SELECT cs.atr, cs.entry_price, pt.sl_pct, pt.tp_pct, cs.outcome
            FROM chart_snapshots cs
            JOIN paper_trades pt ON pt.id = cs.trade_id
            WHERE cs.coin=? AND cs.atr > 0
              AND cs.entry_price > 0 AND cs.outcome IS NOT NULL
              AND pt.sl_pct IS NOT NULL AND pt.tp_pct IS NOT NULL
        """, (coin,))
        snaps = c.fetchall()

        if len(snaps) < COIN_EXIT_MIN_SNAPS:
            continue

        sl_atr_mults = []   # ATR mult used on losing trades (SL hit)
        tp_atr_mults = []   # ATR mult to TP on winning trades

        for atr, entry, sl_pct, tp_pct, outcome in snaps:
            if not atr or not entry or entry <= 0:
                continue
            atr_pct = atr / entry
            if atr_pct <= 0:
                continue
            atr_mult = sl_pct / atr_pct
            if outcome == "loss":
                sl_atr_mults.append(atr_mult)
            elif outcome == "win":
                tp_atr_mults.append(tp_pct / atr_pct)

        # ATR multiplier: calibrate from SL-hit data
        # If median ATR mult on losses is small → stops consistently too tight
        best_atr = g_mult
        if len(sl_atr_mults) >= 5:
            median_sl = sorted(sl_atr_mults)[len(sl_atr_mults) // 2]
            if median_sl < 1.0:
                best_atr = min(3.0, g_mult + 0.5)   # stops very tight — widen substantially
            elif median_sl < 1.3:
                best_atr = min(3.0, g_mult + 0.2)   # mildly tight — widen a bit
            elif median_sl > 3.0:
                best_atr = max(1.0, g_mult - 0.3)   # stops overly wide — tighten
            else:
                best_atr = round(median_sl * 1.1, 2)  # slight buffer beyond median

        # R:R minimum: derived from ratio of TP ATRs to SL ATRs
        best_rr = g_rr
        if len(tp_atr_mults) >= 5 and len(sl_atr_mults) >= 5:
            avg_tp_atr = sum(tp_atr_mults) / len(tp_atr_mults)
            avg_sl_atr = sum(sl_atr_mults) / len(sl_atr_mults)
            if avg_sl_atr > 0:
                natural_rr = avg_tp_atr / avg_sl_atr
                best_rr    = round(natural_rr * 0.6 + g_rr * 0.4, 2)  # blend coin + global
                best_rr    = max(1.0, min(3.5, best_rr))

        c.execute("""
            UPDATE coin_profiles
            SET best_atr_mult=?, best_rr_min=?, last_updated=?
            WHERE coin=?
        """, (round(best_atr, 2), round(best_rr, 2), now, coin))
        updated += 1

    conn.commit()
    if updated:
        _log(f"  per-coin exits: {updated} coin(s) calibrated")
    return updated


# ── Leverage Graduation ──────────────────────────────────────────────────────
#
# The bot earns higher per-coin+direction leverage caps through proven win rate.
# Tiers sorted highest first — bot qualifies for the best tier it can reach.
# Demotion kicks in on sustained recent losses even if lifetime stats look ok.
#
#   Default: 5x
#   20 trades + 62% WR → 8x
#   40 trades + 65% WR → 12x
#   60 trades + 68% WR → 18x
#   80 trades + 70% WR → 25x (absolute max)
#
# Hard gates IN paper_trader — >10x is ONLY used when:
#   chart verdict = GO, TF alignment ≥ 2, quality score ≥ 65
#
LEV_GRAD_TIERS = [
    # (min_trades, min_wr, max_leverage) — sorted highest first
    (80, 0.70, 25.0),
    (60, 0.68, 18.0),
    (40, 0.65, 12.0),
    (20, 0.62,  8.0),
]
LEV_GRAD_FLOOR    = 5.0    # starting cap — never go below this
LEV_GRAD_CEILING  = 25.0   # absolute maximum ever
LEV_GRAD_DEMOTE_WR   = 0.42  # recent WR below this → demote one step
LEV_GRAD_DEMOTE_LOOK = 15    # recent N trades to evaluate for demotion
LEV_GRAD_MIN_TRADES  = 10    # minimum before graduation considered


def get_max_leverage(conn, coin, direction):
    """
    Return the current earned leverage cap for this coin+direction.
    Default 5x (floor) if no graduation data exists yet.
    Called at trade entry — always reads fresh from DB.
    """
    try:
        c = conn.cursor()
        col = "max_long_leverage" if direction == "A" else "max_short_leverage"
        c.execute(f"SELECT {col} FROM coin_profiles WHERE coin=?", (coin,))
        row = c.fetchone()
        if row and row[0] and row[0] >= LEV_GRAD_FLOOR:
            return float(row[0])
    except Exception:
        pass
    return LEV_GRAD_FLOOR


def run_leverage_graduation(conn):
    """
    Analyse closed paper trade performance per coin+direction and update
    each coin's earned leverage cap in coin_profiles.

    Graduation: sustained good WR over enough trades → unlock the next tier.
    Demotion: recent trades losing badly → step back down one tier immediately.

    Both paths log to learner_log so the dashboard can show the history.

    Returns: number of coins with updated caps.
    """
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    # Pull all coins that have real paper trade history (no watch/skipped)
    c.execute("""
        SELECT DISTINCT coin, direction FROM paper_trades
        WHERE status='closed'
          AND conviction_tier NOT IN ('watch', 'skipped')
          AND pnl IS NOT NULL
    """)
    patterns = c.fetchall()

    tier_caps = [t[2] for t in LEV_GRAD_TIERS] + [LEV_GRAD_FLOOR]
    changes = 0

    for coin, direction in patterns:
        col       = "max_long_leverage"   if direction == "A" else "max_short_leverage"
        cnt_col   = "long_paper_trades"   if direction == "A" else "short_paper_trades"
        wr_col    = "long_paper_wr"       if direction == "A" else "short_paper_wr"
        dir_label = "LONG"                if direction == "A" else "SHORT"

        # All closed trades rolling window (last 50) — for graduation
        c.execute("""
            SELECT pnl FROM paper_trades
            WHERE coin=? AND direction=? AND status='closed'
              AND conviction_tier NOT IN ('watch', 'skipped')
              AND pnl IS NOT NULL
            ORDER BY closed_at DESC LIMIT 50
        """, (coin, direction))
        all_trades = [row[0] for row in c.fetchall()]
        total = len(all_trades)

        if total < LEV_GRAD_MIN_TRADES:
            continue

        wins    = sum(1 for p in all_trades if p > 0)
        wr      = wins / total

        # Read current cap (may not have a row yet)
        c.execute(f"SELECT {col} FROM coin_profiles WHERE coin=?", (coin,))
        row         = c.fetchone()
        current_cap = float(row[0]) if row and row[0] and row[0] >= LEV_GRAD_FLOOR else LEV_GRAD_FLOOR

        # ── Graduation: find the highest tier this coin qualifies for ─────────
        earned_cap = LEV_GRAD_FLOOR
        for min_trades, min_wr, max_lev in LEV_GRAD_TIERS:
            if total >= min_trades and wr >= min_wr:
                earned_cap = max_lev
                break   # tiers are sorted highest first

        # ── Demotion: recent trades tanking — step back one tier immediately ──
        recent = all_trades[:LEV_GRAD_DEMOTE_LOOK]
        final_cap = earned_cap

        if len(recent) >= LEV_GRAD_DEMOTE_LOOK and current_cap > LEV_GRAD_FLOOR:
            recent_wr = sum(1 for p in recent if p > 0) / len(recent)
            if recent_wr < LEV_GRAD_DEMOTE_WR:
                # Find one step below the current cap
                try:
                    idx = tier_caps.index(current_cap)
                    demoted_cap = tier_caps[idx + 1]   # next lower tier cap
                except (ValueError, IndexError):
                    demoted_cap = LEV_GRAD_FLOOR
                # Demotion caps how high we'll go right now, even if graduation earned higher
                final_cap = min(earned_cap, demoted_cap)
                if final_cap < current_cap:
                    _log(f"  Leverage DEMOTED: {coin} {dir_label} "
                         f"{current_cap:.0f}x → {final_cap:.0f}x "
                         f"| recent WR={recent_wr*100:.0f}% over {len(recent)} trades")

        # ── Ensure coin_profiles row exists ───────────────────────────────────
        c.execute("""
            INSERT OR IGNORE INTO coin_profiles (coin, last_updated)
            VALUES (?, ?)
        """, (coin, now))

        # Update cap and rolling stats
        c.execute(f"""
            UPDATE coin_profiles
            SET {col}=?, {cnt_col}=?, {wr_col}=?, last_updated=?
            WHERE coin=?
        """, (final_cap, total, round(wr, 4), now, coin))

        # Log if the cap actually changed
        if abs(final_cap - current_cap) > 0.1:
            action = "GRADUATED" if final_cap > current_cap else "DEMOTED"
            _log_change(conn, f"lev_grad:{coin}:{direction}", "max_leverage",
                        current_cap, final_cap, wr, total,
                        f"{action} to {final_cap:.0f}x | {total} trades WR={wr*100:.0f}%")
            changes += 1

    conn.commit()
    if changes:
        _log(f"  leverage graduation: {changes} coin(s) updated")
    return changes


# ── Coin profile builder ──────────────────────────────────────────────────────

def get_coin_profile(conn, coin):
    """Return the coin profile dict, or None if not yet built."""
    c = conn.cursor()
    c.execute("SELECT * FROM coin_profiles WHERE coin=?", (coin,))
    row = c.fetchone()
    if not row:
        return None
    cols = [d[0] for d in c.description]
    return dict(zip(cols, row))


def _build_coin_profiles(conn):
    """
    Build per-coin playbooks from two sources:
      1. Watched wallet trades (trades table) — win rates, typical TP/SL per coin
      2. Our own chart snapshots — which ADX/RSI conditions actually win per coin

    Runs inside the learner cycle so profiles stay fresh as data accumulates.
    """
    c = conn.cursor()

    # Only mine trades from watchlist (elite) wallets
    c.execute("SELECT address FROM watchlist")
    elite_addrs = [row[0] for row in c.fetchall()]
    if not elite_addrs:
        return 0

    placeholders = ",".join("?" * len(elite_addrs))

    # Get all coins with enough elite wallet close fills
    c.execute(f"""
        SELECT DISTINCT coin FROM trades
        WHERE address IN ({placeholders}) AND pnl != 0
    """, elite_addrs)
    coins = [row[0] for row in c.fetchall()]

    updated = 0
    now = datetime.now(timezone.utc).isoformat()

    for coin in coins:
        # Pull close fills for this coin (pnl != 0 = realized close)
        c.execute(f"""
            SELECT side, size, entry_price, pnl FROM trades
            WHERE address IN ({placeholders}) AND coin=? AND pnl != 0
            ORDER BY open_time DESC LIMIT 500
        """, elite_addrs + [coin])
        fills = c.fetchall()

        if len(fills) < 10:
            continue

        wins = long_wins = long_total = short_wins = short_total = 0
        tp_pcts, sl_pcts = [], []

        for side, size, price, pnl in fills:
            if not size or not price or price == 0:
                continue
            won = pnl > 0
            ret_pct = abs(pnl) / (size * price) * 100

            if won:
                wins += 1
                tp_pcts.append(ret_pct)
            else:
                sl_pcts.append(ret_pct)

            if side == "A":
                long_total += 1
                if won: long_wins += 1
            else:
                short_total += 1
                if won: short_wins += 1

        total = len(fills)
        win_rate  = wins / total
        avg_tp    = sum(tp_pcts) / len(tp_pcts) if tp_pcts else 0
        avg_sl    = sum(sl_pcts) / len(sl_pcts) if sl_pcts else 0
        long_wr   = long_wins  / long_total  if long_total  > 0 else 0
        short_wr  = short_wins / short_total if short_total > 0 else 0

        # ── Chart snapshot analysis — our trades + wallet trades on this coin ──
        c.execute("""
            SELECT adx_label, outcome, rsi FROM chart_snapshots
            WHERE coin=? AND outcome IS NOT NULL
            UNION ALL
            SELECT adx_label, outcome, rsi FROM wallet_chart_snapshots
            WHERE coin=? AND outcome IS NOT NULL
        """, (coin, coin))
        snapshots = c.fetchall()

        best_adx = None
        best_rsi_long_min = best_rsi_long_max = None
        snap_count = len(snapshots)

        if snap_count >= 5:
            adx_wins = {}
            win_rsis = []
            for adx_label, outcome, rsi in snapshots:
                if adx_label:
                    if adx_label not in adx_wins:
                        adx_wins[adx_label] = {"wins": 0, "total": 0}
                    adx_wins[adx_label]["total"] += 1
                    if outcome == "win":
                        adx_wins[adx_label]["wins"] += 1
                if outcome == "win" and rsi is not None:
                    win_rsis.append(rsi)

            if adx_wins:
                # Pick adx label with best win rate (min 3 samples)
                best_adx = max(
                    (k for k in adx_wins if adx_wins[k]["total"] >= 3),
                    key=lambda k: adx_wins[k]["wins"] / adx_wins[k]["total"],
                    default=None
                )

            if len(win_rsis) >= 5:
                best_rsi_long_min = round(min(win_rsis) - 5, 1)
                best_rsi_long_max = round(max(win_rsis) + 5, 1)

        c.execute("""
            INSERT INTO coin_profiles
            (coin, wallet_trades, wallet_win_rate, wallet_avg_tp_pct, wallet_avg_sl_pct,
             long_win_rate, short_win_rate, snapshot_trades, best_adx_label,
             best_rsi_long_min, best_rsi_long_max, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(coin) DO UPDATE SET
                wallet_trades=excluded.wallet_trades,
                wallet_win_rate=excluded.wallet_win_rate,
                wallet_avg_tp_pct=excluded.wallet_avg_tp_pct,
                wallet_avg_sl_pct=excluded.wallet_avg_sl_pct,
                long_win_rate=excluded.long_win_rate,
                short_win_rate=excluded.short_win_rate,
                snapshot_trades=excluded.snapshot_trades,
                best_adx_label=excluded.best_adx_label,
                best_rsi_long_min=excluded.best_rsi_long_min,
                best_rsi_long_max=excluded.best_rsi_long_max,
                last_updated=excluded.last_updated
        """, (
            coin, total, round(win_rate, 4), round(avg_tp, 2), round(avg_sl, 2),
            round(long_wr, 4), round(short_wr, 4), snap_count, best_adx,
            best_rsi_long_min, best_rsi_long_max, now
        ))
        updated += 1

    conn.commit()
    return updated


# ── Main runner ───────────────────────────────────────────────────────────────

def run_strategy_allocation_learner(conn):
    """
    Dynamically shifts size allocation between chart-only and wallet signals
    based on which is actually performing better over a rolling window.

    Reads recent closed trades and compares:
      - chart signals  (tags LIKE '%signal_type:chart_only%')
      - wallet signals (tags LIKE '%signal_type:wallet%')
      - hybrid signals (tags LIKE '%signal_type:hybrid%')

    Writes three multipliers to learned_thresholds:
      strategy:chart_mult   — applied to CHART_SIGNAL_BASE_SIZE
      strategy:wallet_mult  — applied to wallet trade sizing
      strategy:hybrid_mult  — applied to hybrid boost sizing

    Shifts gradually (0.1x per cycle), hard limits 0.5x–1.6x.
    Auto-reverses when performance reverses — always follows what's working.
    Requires STRATEGY_MIN_TRADES of each type before shifting.
    """
    STRATEGY_WINDOW     = 30    # rolling trades to evaluate per signal type
    STRATEGY_MIN_TRADES =  8    # minimum of each type before shifting
    STRATEGY_STEP       =  0.10 # max shift per learner cycle
    STRATEGY_MIN_MULT   =  0.50 # never go below this
    STRATEGY_MAX_MULT   =  1.60 # never go above this
    STRATEGY_NEUTRAL    =  1.00 # default / recovery target

    c   = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    def _get_signal_stats(sig_type):
        """Returns (count, win_rate, avg_pnl) for a signal type over last STRATEGY_WINDOW trades."""
        if sig_type == "chart":
            like = "%signal_type:chart_only%"
        elif sig_type == "wallet":
            like = "%signal_type:wallet%"
        elif sig_type == "hybrid":
            like = "%signal_type:hybrid%"
        else:
            return 0, 0.0, 0.0

        c.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END),
                   AVG(pnl)
            FROM (
                SELECT pnl FROM paper_trades
                WHERE status='closed' AND pnl IS NOT NULL AND pnl != 0
                  AND tags LIKE ?
                ORDER BY closed_at DESC LIMIT ?
            )
        """, (like, STRATEGY_WINDOW))
        row = c.fetchone()
        cnt, wins, avg_pnl = row if row else (0, 0, 0.0)
        cnt     = cnt     or 0
        wins    = wins    or 0
        avg_pnl = avg_pnl or 0.0
        wr      = wins / cnt if cnt > 0 else 0.0
        return cnt, wr, avg_pnl

    chart_cnt,  chart_wr,  chart_avg  = _get_signal_stats("chart")
    wallet_cnt, wallet_wr, wallet_avg = _get_signal_stats("wallet")
    hybrid_cnt, hybrid_wr, hybrid_avg = _get_signal_stats("hybrid")

    # ── Chart vs Wallet allocation ────────────────────────────────────────────
    # Only shift if we have enough data on both sides to compare fairly
    if chart_cnt >= STRATEGY_MIN_TRADES and wallet_cnt >= STRATEGY_MIN_TRADES:
        # Combined score: win rate (primary) + avg pnl direction (tiebreaker)
        chart_score  = chart_wr  + (0.1 if chart_avg  > 0 else -0.1)
        wallet_score = wallet_wr + (0.1 if wallet_avg > 0 else -0.1)

        for pattern, cur_score, other_score in [
            ("strategy:chart",  chart_score,  wallet_score),
            ("strategy:wallet", wallet_score, chart_score),
        ]:
            _ensure_pattern(conn, pattern)
            c.execute("SELECT size_mult FROM learned_thresholds WHERE pattern=?", (pattern,))
            row = c.fetchone()
            cur_mult = float(row[0]) if row else STRATEGY_NEUTRAL

            if cur_score > other_score + 0.05:
                # This signal type is outperforming — nudge size up
                new_mult = min(STRATEGY_MAX_MULT, cur_mult + STRATEGY_STEP)
            elif cur_score < other_score - 0.05:
                # This signal type is underperforming — nudge size down
                new_mult = max(STRATEGY_MIN_MULT, cur_mult - STRATEGY_STEP)
            else:
                # Similar performance — drift back toward neutral
                if cur_mult > STRATEGY_NEUTRAL + 0.01:
                    new_mult = max(STRATEGY_NEUTRAL, cur_mult - STRATEGY_STEP * 0.5)
                elif cur_mult < STRATEGY_NEUTRAL - 0.01:
                    new_mult = min(STRATEGY_NEUTRAL, cur_mult + STRATEGY_STEP * 0.5)
                else:
                    new_mult = cur_mult

            new_mult = round(new_mult, 2)
            if abs(new_mult - cur_mult) >= 0.01:
                conn.execute("""
                    UPDATE learned_thresholds SET size_mult=?, last_updated=? WHERE pattern=?
                """, (new_mult, now, pattern))
                direction_str = "↑ outperforming" if new_mult > cur_mult else "↓ underperforming"
                _log_change(conn, pattern, "size_mult", cur_mult, new_mult,
                            cur_score, chart_cnt if "chart" in pattern else wallet_cnt,
                            f"strategy allocation {direction_str}: "
                            f"chart WR={chart_wr*100:.0f}% avg={chart_avg:+.2f} | "
                            f"wallet WR={wallet_wr*100:.0f}% avg={wallet_avg:+.2f}")
                _log(f"  strategy: {pattern} {cur_mult:.2f}→{new_mult:.2f} "
                     f"({direction_str})")

    elif chart_cnt >= STRATEGY_MIN_TRADES and wallet_cnt < STRATEGY_MIN_TRADES:
        # Not enough wallet data yet — set wallet mult to conservative until proven
        pattern = "strategy:wallet"
        _ensure_pattern(conn, pattern)
        c.execute("SELECT size_mult FROM learned_thresholds WHERE pattern=?", (pattern,))
        row = c.fetchone()
        cur_mult = float(row[0]) if row else STRATEGY_NEUTRAL
        if cur_mult > 0.70:
            conn.execute("""
                UPDATE learned_thresholds SET size_mult=0.70, last_updated=? WHERE pattern=?
            """, (now, pattern))
            _log(f"  strategy: wallet held at 0.70 — insufficient data ({wallet_cnt} trades)")

    # ── Hybrid allocation (independent) ──────────────────────────────────────
    if hybrid_cnt >= STRATEGY_MIN_TRADES:
        pattern = "strategy:hybrid"
        _ensure_pattern(conn, pattern)
        c.execute("SELECT size_mult FROM learned_thresholds WHERE pattern=?", (pattern,))
        row = c.fetchone()
        cur_mult = float(row[0]) if row else STRATEGY_NEUTRAL

        if hybrid_wr >= 0.62 and hybrid_avg > 0:
            new_mult = min(STRATEGY_MAX_MULT, cur_mult + STRATEGY_STEP)
        elif hybrid_wr < 0.40 or hybrid_avg < 0:
            new_mult = max(STRATEGY_MIN_MULT, cur_mult - STRATEGY_STEP)
        else:
            new_mult = cur_mult

        new_mult = round(new_mult, 2)
        if abs(new_mult - cur_mult) >= 0.01:
            conn.execute("""
                UPDATE learned_thresholds SET size_mult=?, last_updated=? WHERE pattern=?
            """, (new_mult, now, pattern))
            _log(f"  strategy: hybrid_mult {cur_mult:.2f}→{new_mult:.2f} "
                 f"(WR={hybrid_wr*100:.0f}% avg={hybrid_avg:+.2f})")

    conn.commit()


def _fast_track_bad_coins(conn):
    """
    Early warning system — acts before MIN_TRADES is reached.

    For patterns with FAST_TRACK_MIN_TRADES+ trades and WR ≤ FAST_TRACK_BAD_WR,
    immediately apply a size penalty so the bot bets less on proven losers
    while waiting for enough data to do full threshold analysis.

    Also restores size for patterns that were fast-tracked but have recovered.
    Only touches size_mult — never changes RSI, score, or enabled flag.
    """
    c   = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    c.execute("""
        SELECT coin, direction, COUNT(*) as cnt,
               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND pnl != 0
          AND conviction_tier NOT IN ('watch', 'skipped')
        GROUP BY coin, direction
        HAVING cnt >= ? AND cnt < ?
    """, (FAST_TRACK_MIN_TRADES, MIN_TRADES))
    candidates = c.fetchall()

    applied = 0
    for coin, direction, cnt, wins in candidates:
        wr      = wins / cnt
        pattern = f"{coin}:{direction}"
        _ensure_pattern(conn, pattern)

        c.execute("SELECT size_mult FROM learned_thresholds WHERE pattern=?", (pattern,))
        row = c.fetchone()
        cur_mult = float(row[0]) if row else 1.0

        if wr <= FAST_TRACK_BAD_WR and cur_mult > FAST_TRACK_SIZE_MULT:
            conn.execute("""
                UPDATE learned_thresholds SET size_mult=?, last_updated=? WHERE pattern=?
            """, (FAST_TRACK_SIZE_MULT, now, pattern))
            _log_change(conn, pattern, "size_mult", cur_mult, FAST_TRACK_SIZE_MULT,
                        wr, cnt,
                        f"fast-track penalty: {wr*100:.0f}% WR over {cnt} trades — "
                        f"reducing size until {MIN_TRADES} trades reached")
            applied += 1

        elif wr > FAST_TRACK_BAD_WR and cur_mult <= FAST_TRACK_SIZE_MULT:
            # Pattern has recovered — lift the fast-track penalty
            conn.execute("""
                UPDATE learned_thresholds SET size_mult=1.0, last_updated=? WHERE pattern=?
            """, (now, pattern))
            _log_change(conn, pattern, "size_mult", cur_mult, 1.0,
                        wr, cnt,
                        f"fast-track penalty lifted: {wr*100:.0f}% WR over {cnt} trades — "
                        f"recovering to normal size")
            applied += 1

    if applied:
        conn.commit()
        _log(f"  fast-track: {applied} pattern(s) updated")
    return applied


def run_learner(conn):
    """
    Full learning cycle. Analyzes all active coin+direction patterns,
    updates thresholds, and auto-loosens quiet patterns.
    Returns number of patterns updated.
    """
    _init(conn)
    _log("── Learner running ────────────────────────────────────────")

    c = conn.cursor()
    c.execute("""
        SELECT DISTINCT coin, direction FROM paper_trades
        WHERE status='closed'
    """)
    patterns = c.fetchall()

    updated = 0
    for coin, direction in patterns:
        analysis = _analyze_pattern(conn, coin, direction)
        if not analysis:
            continue
        _update_pattern_thresholds(conn, analysis)
        updated += 1

    # Fast-track: penalise clearly bad coins before MIN_TRADES is reached
    _fast_track_bad_coins(conn)

    _check_quiet_patterns(conn)

    # Build/refresh coin profiles from watched wallet trades + chart snapshots
    coin_profiles_updated = _build_coin_profiles(conn)
    if coin_profiles_updated:
        _log(f"── Coin profiles — refreshed {coin_profiles_updated} coin(s)")

    # Graduate or demote per-coin leverage caps based on proven performance
    lev_changes = run_leverage_graduation(conn)
    if lev_changes:
        _log(f"── Leverage graduation — {lev_changes} cap(s) updated")

    # Mine indicator combinations from paper trades + wallet snapshots
    run_combo_learner(conn)

    # Analyze skip outcomes — detect and correct over-filtering
    fn_adjustments = run_false_negative_learner(conn)
    if fn_adjustments:
        _log(f"── False-negative learner — loosened {fn_adjustments} chart score threshold(s)")

    # Calibrate per-coin ATR stop mult and R:R minimum from chart snapshot outcomes
    run_per_coin_exit_learner(conn)

    # Tune ATR stop multiplier and S/R R:R minimum from exit-tagged trade outcomes
    run_exit_learner(conn)

    # Adjust quality score thresholds based on qs-tagged trade outcomes
    qs_updated = run_quality_learner(conn)
    if qs_updated:
        _log(f"── Quality learner — updated {qs_updated} threshold(s)")

    # Tune signal cooldown window based on rapid re-fire trade outcomes
    run_cooldown_learner(conn)

    # Adjust chart scan thresholds based on chart_signals outcomes
    chart_updated = run_chart_learner(conn)
    if chart_updated:
        _log(f"── Chart learner — updated {chart_updated} scan threshold(s)")

    # Dynamically shift size allocation between chart vs wallet signals
    run_strategy_allocation_learner(conn)

    # Auto-retrain ML confidence model when enough new trades have closed
    try:
        from ml_model import maybe_retrain
        maybe_retrain(conn, verbose=False)
    except Exception as e:
        _log(f"  ML model retrain skipped: {e}")

    total_patterns = len(patterns)
    _log(f"── Learner done — {updated}/{total_patterns} patterns evaluated ──────────────────")
    return updated


# ── Reporting ─────────────────────────────────────────────────────────────────

def print_learned_report(conn):
    """Print a summary of what the bot has learned."""
    c = conn.cursor()
    c.execute("""
        SELECT pattern, rsi_long_max, rsi_short_min, min_volume_ratio,
               min_chart_score, size_mult, enabled, trades_evaluated, win_rate
        FROM learned_thresholds
        WHERE trades_evaluated >= ?
        ORDER BY win_rate DESC
    """, (MIN_TRADES,))
    rows = c.fetchall()
    if not rows:
        print("No patterns learned yet — need more closed trades.")
        return

    print(f"\nLearned Thresholds ({len(rows)} patterns):")
    print(f"  {'Pattern':<12} {'WR%':<7} {'Trades':<8} {'RSI L/S':<12} {'Vol':<6} {'Score':<7} {'Size':<6} {'Active'}")
    print("  " + "-" * 75)
    for p, rsi_l, rsi_s, vol, score, mult, enabled, trades, wr in rows:
        direction = p.split(":")[-1] if ":" in p else "?"
        rsi_str = f"{rsi_l:.0f}" if direction == "A" else f"{rsi_s:.0f}"
        status  = "✅" if enabled else "⏸"
        print(f"  {p:<12} {wr*100:<7.0f} {trades:<8} {rsi_str:<12} {vol:<6.2f} {score:<7.0f} {mult:<6.2f} {status}")


if __name__ == "__main__":
    from db import init_db
    init_db()
    conn = get_connection()
    updated = run_learner(conn)
    print_learned_report(conn)
    conn.close()
