"""
Paper Trader — simulates trades triggered by signals using real market prices.

EVERYTHING is tracked — nothing is ignored. Every signal fires a paper trade
at a size appropriate to its conviction tier:
  - WATCH alert       → micro trade $10  (observation only)
  - WEAK signal       → small trade $50
  - MEDIUM signal     → standard trade $100
  - STRONG signal     → full dynamic sizing $100-$500
  - DELIBERATE entry  → conviction boost on top

Each trade is tagged with its signal properties so the pattern tracker can
surface which "weak" patterns are secretly great over time.

Run: python3 paper_trader.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import json
import requests
from datetime import datetime, timezone, timedelta
from db import get_connection, init_db
from chart import analyze as chart_analyze, check_chart_exit, get_dynamic_exits
from market_context import get_market_context, get_size_multiplier, get_altcoin_bias, get_oi_size_mult
from learner import (get_threshold, get_thresholds, is_pattern_enabled, run_learner,
                     get_coin_profile, get_quality_thresholds,
                     get_atr_multiplier, get_rr_minimum, get_max_leverage,
                     get_combo_adjustment)
try:
    from ml_model import predict_confidence, confidence_to_size_mult
    _ML_AVAILABLE = True
except Exception:
    _ML_AVAILABLE = False
    def predict_confidence(_): return 0.5
    def confidence_to_size_mult(_): return 1.0

HL_INFO_API    = "https://api.hyperliquid.xyz/info"
MAX_HOLD_HOURS = 72

DEFAULT_TP = 0.15
DEFAULT_SL = 0.05
MIN_TP = 0.05
MAX_TP = 1.00
MIN_SL = 0.03
MAX_SL = 0.15

MAX_ENTRY_LAG_RATIO = 0.50

# Leverage simulation — capital risk management
MAX_CAPITAL_RISK   = 0.08   # never risk more than 8% of position capital per trade
MIN_PRICE_SL       = 0.005  # never tighter than 0.5% — slippage/noise floor
MAX_SIM_LEVERAGE   = 10.0   # hard cap — data showed 22-25x caused most losses
CAUTION_MAX_LEVERAGE = 5.0  # chart:caution further caps leverage — not a setup for high leverage
MIN_RR_RATIO       = 2.0    # TP must always be at least 2× the SL (price terms)
SPOT_LEVERAGE      = 1.0    # spot buys = 1x, no amplification

# Partial profit taking
PARTIAL_TP_TRIGGER = 0.60   # close half position when 60% of TP is reached
PARTIAL_SIZE       = 0.50   # close this fraction (50%) at trigger

MAX_WATCH_TRADES   = 15    # max concurrent WATCH micro trades
RESERVE_FOR_TRADES = 250.0 # always keep this much available for standard trades

STRENGTH_TP_MULT   = {"STRONG": 1.20, "MEDIUM": 1.00, "WEAK": 0.85}
STRENGTH_SIZE_MULT = {"STRONG": 1.50, "MEDIUM": 1.00, "WEAK": 0.60}
MAX_SIZE_MULT = 5.0

# Conviction tiers — everything gets tracked, sizing reflects confidence
CONVICTION_SIZES = {
    "watch":    10.0,   # WATCH alert — micro observation trade
    "weak":     50.0,   # WEAK signal — small tracking trade
    "standard": 100.0,  # MEDIUM/STRONG base
}

CONSENSUS_WINDOW_MIN   = 15    # minutes — elite wallets agreeing within this = consensus
CONSENSUS_MIN          = 3     # minimum elite wallets to trigger consensus
CONSENSUS_SIZE_MED     = 2.0   # 3-4 elite wallets → 2x size
CONSENSUS_SIZE_HIGH    = 3.0   # 5+ elite wallets → 3x size
CONSENSUS_TP_MED       = 1.25  # TP widened 25% on medium consensus
CONSENSUS_TP_HIGH      = 1.40  # TP widened 40% on strong consensus

EXIT_WATCH_MINUTES = 120   # look back 2h for wallet closes
EXIT_TOP_RANK      = 10    # only Elite wallets in top 10 trigger exit watches
EXIT_MULTI_MIN     = 2     # 2+ wallets closing = forced exit
EXIT_TP_PROGRESS   = 0.80  # single wallet close triggers exit if 80%+ toward TP
EXIT_LOSS_RANK     = 5     # top-5 wallet closing while we're losing = cut early

# Trailing stop — activates after the trade moves in our favour
TRAIL_TRIGGER_PCT  = 0.015   # activate trail after 1.5% price move in our favour
TRAIL_DISTANCE_PCT = 0.008   # trail 0.8% behind the running high/low

# Chart-only signal trading
CHART_SIGNAL_MIN_SCORE = 70   # minimum composite score to open a chart trade
CHART_SIGNAL_MIN_ALIGN = 2    # minimum TFs aligned
CHART_SIGNAL_BASE_SIZE = 100.0 # base size — equal to wallet signal (Phase 1: TA-first)

# Hybrid boost — wallet signal + chart signal agree in same window
HYBRID_WINDOW_MIN = 30      # minutes to look back for a matching chart signal
HYBRID_SIZE_MULT  = 2.0     # 2× size when both sources agree
HYBRID_TP_MULT    = 1.20    # widen TP by 20%


# ── Price helpers ─────────────────────────────────────────────────────────────

def get_current_price(coin):
    try:
        resp = requests.post(HL_INFO_API, json={"type": "allMids"}, timeout=5)
        return float(resp.json().get(coin, 0))
    except Exception:
        return 0.0


def check_spot_position(coin, wallets):
    """
    Check if triggering wallets hold this coin as a spot position (no leverage).
    Returns True if majority are in spot rather than perp.
    Hyperliquid spot uses a separate clearinghouse state endpoint.
    """
    spot_count = 0
    checked = 0
    for address in wallets[:5]:  # check first 5 wallets, enough signal
        try:
            resp = requests.post(HL_INFO_API, json={
                "type": "spotClearinghouseState",
                "user": address,
            }, timeout=5)
            data = resp.json()
            balances = data.get("balances", [])
            for b in balances:
                token = b.get("coin", "")
                # spot coin names are like "SOL" or "@107" — match against our coin
                if token == coin or token.upper() == coin.upper():
                    held = float(b.get("hold", 0)) + float(b.get("total", 0))
                    if held > 0:
                        spot_count += 1
            checked += 1
        except Exception:
            pass
    if checked == 0:
        return False
    return spot_count / checked >= 0.5  # majority in spot


def fetch_recent_fills(address, since_ms):
    try:
        resp = requests.post(HL_INFO_API, json={
            "type": "userFillsByTime",
            "user": address,
            "startTime": since_ms,
        }, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


# ── Entry: dynamic targets ────────────────────────────────────────────────────

def count_elite_consensus(conn, coin, direction, minutes=CONSENSUS_WINDOW_MIN):
    """
    Count how many watchlist (elite) wallets have entered this coin+direction
    in the last N minutes. Filters by direction so opposing signals don't inflate count.
    Returns (count, list_of_agreeing_addresses).
    """
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()

    # Only count wallets on the watchlist — proven traders agreeing = real signal
    c.execute("SELECT address FROM watchlist")
    elite_addrs = {row[0] for row in c.fetchall()}
    if not elite_addrs:
        return 0, []

    c.execute("""
        SELECT wallets FROM signals
        WHERE coin=? AND direction=? AND detected_at >= ?
    """, (coin, direction, cutoff))

    seen_elite = set()
    for (wallets_json,) in c.fetchall():
        try:
            wallets = json.loads(wallets_json or "[]")
            seen_elite.update(w for w in wallets if w in elite_addrs)
        except Exception:
            pass
    return len(seen_elite), list(seen_elite)


def get_signal_targets(conn, signal_id, current_price, sim_leverage=1.0):
    """Returns (tp_pct, sl_pct, should_enter, reason)"""
    c = conn.cursor()
    c.execute("""
        SELECT wallets, signal_strength, first_entry_price, direction, coin
        FROM signals WHERE id=?
    """, (signal_id,))
    row = c.fetchone()
    if not row:
        return DEFAULT_TP, DEFAULT_SL, True, "defaults (no signal data)"

    wallets_json, strength, first_entry_price, direction, coin = row
    wallets = json.loads(wallets_json or "[]")

    tp_vals, sl_vals = [], []
    if wallets:
        placeholders = ",".join("?" * len(wallets))
        c.execute(
            f"SELECT avg_tp_pct, avg_sl_pct FROM trader_scores WHERE address IN ({placeholders})",
            wallets,
        )
        for avg_tp, avg_sl in c.fetchall():
            if avg_tp and avg_tp > 0:
                tp_vals.append(avg_tp / 100.0)
            if avg_sl and avg_sl < 0:
                sl_vals.append(abs(avg_sl) / 100.0)

    base_tp = sum(tp_vals) / len(tp_vals) if tp_vals else DEFAULT_TP
    base_sl = sum(sl_vals) / len(sl_vals) if sl_vals else DEFAULT_SL

    # ── Coin profile override — use per-coin wallet data when available ───────
    profile = get_coin_profile(conn, coin) if coin else None
    if profile and profile.get("wallet_trades", 0) >= 30:
        profile_tp = profile["wallet_avg_tp_pct"] / 100.0
        profile_sl = profile["wallet_avg_sl_pct"] / 100.0
        if profile_tp > 0:
            # Blend: 60% coin profile, 40% wallet score averages
            base_tp = profile_tp * 0.6 + base_tp * 0.4
        if profile_sl > 0:
            base_sl = profile_sl * 0.6 + base_sl * 0.4

    tp = base_tp * STRENGTH_TP_MULT.get(strength, 1.0)
    tp = max(MIN_TP, min(MAX_TP, tp))

    # ── Leverage-aware SL — cap capital loss at MAX_CAPITAL_RISK per trade ────
    # sim_leverage is already capped by the per-coin earned cap before this is called,
    # so no secondary clamp here — just ensure it's at least 1.0
    lev = max(1.0, sim_leverage)
    if lev > 1.0:
        # Price SL tightens as leverage rises: 8% capital risk ÷ leverage = price SL
        price_sl = MAX_CAPITAL_RISK / lev
        sl = max(MIN_PRICE_SL, min(MAX_SL, price_sl))
    else:
        sl = max(MIN_SL, min(MAX_SL, base_sl))

    # ── Enforce minimum 2:1 R/R — TP must be at least 2× the SL ─────────────
    if tp < sl * MIN_RR_RATIO:
        tp = min(MAX_TP, sl * MIN_RR_RATIO)

    if first_entry_price and first_entry_price > 0 and current_price > 0:
        if direction == "B":
            already_moved = (current_price - first_entry_price) / first_entry_price
        else:
            already_moved = (first_entry_price - current_price) / first_entry_price

        if already_moved > tp * MAX_ENTRY_LAG_RATIO:
            return tp, sl, False, (f"entry lag — price already moved "
                                   f"{already_moved*100:.1f}% of {tp*100:.1f}% target")
        tp = max(MIN_TP, tp - already_moved)

    lev_str = f" | {lev:.0f}x → price SL={sl*100:.2f}%" if lev > 1.0 else ""
    reason = (f"wallets avg TP={base_tp*100:.1f}% SL={base_sl*100:.1f}% "
              f"× {STRENGTH_TP_MULT.get(strength,1.0)}x ({strength}) "
              f"→ TP={tp*100:.1f}% SL={sl*100:.2f}%{lev_str}")
    return tp, sl, True, reason


# ── Entry: dynamic position sizing ───────────────────────────────────────────

def get_signal_leverage(coin, wallets):
    """
    Fetch live leverage for triggering wallets on this coin from open positions.
    Returns (avg_leverage, max_leverage, lev_type_majority).
    """
    from positions import fetch_all_positions
    try:
        watchlist = {w: 99 for w in wallets}
        all_pos, _, _ = fetch_all_positions(watchlist)
        coin_pos = [p for p in all_pos if p["coin"] == coin]
        if coin_pos:
            levs = [p["leverage"] for p in coin_pos if p.get("leverage", 0) > 0]
            types = [p.get("lev_type", "cross") for p in coin_pos]
            avg_lev = sum(levs) / len(levs) if levs else 1
            max_lev = max(levs) if levs else 1
            lev_type = max(set(types), key=types.count) if types else "cross"
            return avg_lev, max_lev, lev_type
    except Exception:
        pass
    return 1, 1, "cross"


def get_atr_size_mult(atr_abs, price):
    """
    ATR-based position sizing multiplier.

    High volatility (large ATR relative to price) → smaller position.
    Low volatility (tight ATR) → standard or slightly larger position.

    ATR % of price  →  size multiplier
      ≥ 8%          →  0.50  (extreme — crypto blow-off or crash)
      ≥ 5%          →  0.70  (high)
      ≥ 3%          →  0.85  (elevated)
      1–3%          →  1.00  (normal)
      ≤ 1%          →  1.15  (compressed / low-vol breakout)
    """
    if atr_abs is None or price is None or price <= 0:
        return 1.0
    atr_pct = (atr_abs / price) * 100
    if atr_pct >= 8.0:   return 0.50
    if atr_pct >= 5.0:   return 0.70
    if atr_pct >= 3.0:   return 0.85
    if atr_pct <= 1.0:   return 1.15
    return 1.0


def get_kelly_multiplier(conn, coin):
    """
    Kelly criterion size multiplier based on this coin's closed trade history.
    Half-Kelly is used for safety. Requires 20+ closed trades to activate.
    Returns multiplier: 0.3 (losing coin) → 1.0 (neutral) → 2.0 (strong edge).
    """
    c = conn.cursor()
    c.execute("""
        SELECT pnl, size_usd FROM paper_trades
        WHERE coin=? AND status='closed' AND size_usd > 0 AND conviction_tier != 'watch'
    """, (coin,))
    trades = c.fetchall()
    if len(trades) < 20:
        return 1.0  # not enough data yet

    wins   = [abs(pnl / size) for pnl, size in trades if pnl > 0 and size > 0]
    losses = [abs(pnl / size) for pnl, size in trades if pnl < 0 and size > 0]
    if not wins or not losses:
        return 0.5 if not wins else 1.5

    p   = len(wins) / len(trades)
    q   = 1.0 - p
    b   = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
    if b <= 0:
        return 0.5

    kelly      = (p * b - q) / b
    half_kelly = kelly * 0.5

    if half_kelly < 0:       return 0.3   # negative edge — shrink size
    elif half_kelly < 0.05:  return 0.75  # marginal edge
    elif half_kelly < 0.15:  return 1.0   # decent edge — normal size
    elif half_kelly < 0.30:  return 1.5   # strong edge — size up
    else:                    return 2.0   # exceptional edge


def compute_position_size(conn, signal_id):
    """
    Base $100 × score mult × strength mult × leverage conviction mult.
    Higher leverage from proven Elite traders = higher conviction = bigger size.
    Capped at 5× base.
    """
    c = conn.cursor()
    c.execute("SELECT wallets, signal_strength, coin FROM signals WHERE id=?", (signal_id,))
    row = c.fetchone()
    if not row:
        return CONVICTION_SIZES["standard"], 1, 1, "cross"

    wallets_json, strength, coin = row
    wallets = json.loads(wallets_json or "[]")

    scores = []
    if wallets:
        placeholders = ",".join("?" * len(wallets))
        c.execute(
            f"SELECT score FROM trader_scores WHERE address IN ({placeholders})",
            wallets,
        )
        scores = [r[0] for r in c.fetchall() if r[0] and r[0] > 0]

    score_norm = (sum(scores) / len(scores) / 100.0) if scores else 0.5
    score_mult = 0.5 + score_norm

    strength_mult = STRENGTH_SIZE_MULT.get(strength, 1.0)

    # Leverage conviction: if proven traders are using high leverage, they're confident
    # We scale our position size up slightly — NOT mirroring their leverage, just noting conviction
    avg_lev, max_lev, lev_type = get_signal_leverage(coin, wallets)
    if avg_lev >= 20:
        lev_mult = 1.3   # high conviction — they're sizing up with leverage
    elif avg_lev >= 10:
        lev_mult = 1.15
    elif avg_lev >= 5:
        lev_mult = 1.0
    else:
        lev_mult = 0.85  # low leverage = testing, less conviction

    kelly_mult = get_kelly_multiplier(conn, coin)
    size = CONVICTION_SIZES["standard"] * score_mult * strength_mult * lev_mult * kelly_mult
    size = max(CONVICTION_SIZES["standard"] * 0.5, min(CONVICTION_SIZES["standard"] * MAX_SIZE_MULT, size))
    return round(size, 2), avg_lev, max_lev, lev_type


# ── Exit: wallet close detection ─────────────────────────────────────────────

def check_exit_signals(conn, coin, direction, entry_price, tp_pct, current_price, opened_at_str):
    """
    Exit logic — bot uses its OWN chart judgment first.
    Elite wallets are only a safety exit if 2+ close simultaneously.

    Priority:
      1. Chart-based exit (RSI extreme, EMA crossover) — bot's own judgment
      2. 2+ Elite wallets closing at same time — high-confidence exit only
    Single wallet closes are ignored — too noisy, caused most of our losses.
    """
    # Don't exit in first 30 minutes — give the trade breathing room
    try:
        opened_at = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
        hold_mins = (datetime.now(timezone.utc) - opened_at).total_seconds() / 60
        if hold_mins < 30:
            return False, ""
    except Exception:
        pass

    # Layer 1 — Chart-based exit (bot's own judgment)
    chart_exit, chart_reason = check_chart_exit(coin, direction, entry_price)
    if chart_exit:
        return True, f"chart signal — {chart_reason}"

    # Layer 2 — 2+ Elite wallets closing = safety exit only
    c = conn.cursor()
    now = datetime.now(timezone.utc)
    since_ms = int((now - timedelta(minutes=EXIT_WATCH_MINUTES)).timestamp() * 1000)

    c.execute("SELECT address, rank FROM watchlist WHERE rank <= ?", (EXIT_TOP_RANK,))
    elite_wallets = {row[0]: row[1] for row in c.fetchall()}
    if not elite_wallets:
        return False, ""

    closing_wallets = []
    for address, rank in elite_wallets.items():
        fills = fetch_recent_fills(address, since_ms)
        for fill in fills:
            try:
                if fill.get("coin") != coin:
                    continue
                if float(fill.get("closedPnl", 0)) != 0:
                    closing_wallets.append({"address": address, "rank": rank})
                    break
            except Exception:
                continue

    if len(closing_wallets) >= EXIT_MULTI_MIN:
        return True, f"{len(closing_wallets)} Elite wallets closed {coin} — consensus exit"

    return False, ""


# ── Chart snapshot persistence ───────────────────────────────────────────────

def save_chart_snapshot(conn, trade_id, coin, direction, entry_price, chart, conviction_tier, sim_leverage):
    """Save full chart indicator state at trade entry — linked to outcome when trade closes."""
    try:
        c = conn.cursor()
        tf_scores = chart.get("tf_scores", {})
        c.execute("""
            INSERT OR IGNORE INTO chart_snapshots
            (trade_id, coin, direction, entry_price, rsi, ema_signal, momentum,
             adx, adx_label, volume_ratio, bb_pct_b, bb_squeeze, chart_score,
             chart_verdict, sr_label, nearest_support, nearest_resistance,
             conviction_tier, sim_leverage,
             tf_15m_score, tf_1h_score, tf_4h_score, tf_1d_score,
             tf_alignment, funding_rate, atr, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            trade_id, coin, direction, entry_price,
            chart.get("rsi"), chart.get("ema_signal"), chart.get("momentum"),
            chart.get("adx"), chart.get("adx_label"), chart.get("volume_ratio"),
            chart.get("bb_pct_b"), int(chart.get("bb_squeeze", False)),
            chart.get("score"), chart.get("verdict"),
            chart.get("sr_label"), chart.get("nearest_support"), chart.get("nearest_resistance"),
            conviction_tier, sim_leverage,
            tf_scores.get("15m"), tf_scores.get("1h"), tf_scores.get("4h"), tf_scores.get("1d"),
            chart.get("tf_alignment", 0), chart.get("funding_rate"),
            chart.get("atr"),
            datetime.now(timezone.utc).isoformat()
        ))
    except Exception:
        pass


def update_chart_snapshot_outcome(conn, trade_id, outcome, pnl_pct, hold_seconds):
    """Fill in the outcome once a trade closes — completes the learning record."""
    try:
        c = conn.cursor()
        c.execute("""
            UPDATE chart_snapshots
            SET outcome=?, pnl_pct=?, hold_seconds=?, closed_at=?
            WHERE trade_id=?
        """, (outcome, pnl_pct, hold_seconds, datetime.now(timezone.utc).isoformat(), trade_id))
    except Exception:
        pass


# ── Hybrid signal detection ──────────────────────────────────────────────────

def check_hybrid_signal(conn, coin, direction):
    """Return (is_hybrid, chart_signal_id, score, alignment) if chart_signals has a
    matching pending entry for this coin+direction within HYBRID_WINDOW_MIN."""
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=HYBRID_WINDOW_MIN)).isoformat()
    c.execute("""
        SELECT id, score, tf_alignment FROM chart_signals
        WHERE coin=? AND direction=? AND triggered_at >= ?
          AND score >= ? AND tf_alignment >= ?
          AND COALESCE(funding_signal, '') != 'headwind'
        ORDER BY score DESC LIMIT 1
    """, (coin, direction, cutoff, CHART_SIGNAL_MIN_SCORE, CHART_SIGNAL_MIN_ALIGN))
    row = c.fetchone()
    if row:
        return True, row[0], row[1], row[2]
    return False, None, None, None


# ── Open trades ───────────────────────────────────────────────────────────────

# ── Virtual wallet ────────────────────────────────────────────────────────────

def get_balance(conn):
    c = conn.cursor()
    c.execute("SELECT balance, peak_balance, starting_balance FROM virtual_wallet WHERE id=1")
    row = c.fetchone()
    return (row[0], row[1], row[2]) if row else (500.0, 500.0, 500.0)


def deduct_balance(conn, amount, trade_id):
    """Deduct trade size from balance when opening a trade."""
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    c.execute("""
        UPDATE virtual_wallet SET
            balance = balance - ?,
            last_updated = ?
        WHERE id = 1
    """, (amount, now))
    conn.commit()


def credit_balance(conn, amount, pnl, trade_id):
    """Return size + PnL to balance when closing a trade. Update peak and equity curve."""
    c = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    # Compute new balance first, then update peak atomically using the new value
    c.execute("""
        UPDATE virtual_wallet SET
            balance = balance + ? + ?,
            peak_balance = MAX(peak_balance, balance + ? + ?),
            last_updated = ?
        WHERE id = 1
    """, (amount, pnl, amount, pnl, now))
    # Read the now-updated balance for the equity snapshot
    c.execute("SELECT balance FROM virtual_wallet WHERE id=1")
    new_balance = (c.fetchone() or (500.0,))[0]
    c.execute("""
        INSERT INTO equity_curve (balance, trade_id, pnl, recorded_at)
        VALUES (?, ?, ?, ?)
    """, (new_balance, trade_id, pnl, now))
    conn.commit()


def build_tags(coin, direction, strength, timing_label, avg_leverage):
    """Build a comma-separated tag string for pattern analysis."""
    tags = [f"strength:{strength}", f"coin:{coin}", f"dir:{direction}"]
    if timing_label:
        tags.append(f"timing:{timing_label.split(' ')[0]}")
    if avg_leverage and avg_leverage >= 20:
        tags.append("lev:high")
    elif avg_leverage and avg_leverage >= 10:
        tags.append("lev:mid")
    else:
        tags.append("lev:low")
    return ",".join(tags)


def open_chart_trades(conn):
    """Open paper trades from autonomous chart scanner signals (no wallet signal required)."""
    c = conn.cursor()
    c.execute("""
        SELECT id, coin, direction, score, tf_alignment, funding_signal, entry_price, triggered_at
        FROM chart_signals
        WHERE traded=0 AND status='pending'
          AND score >= ? AND tf_alignment >= ?
        ORDER BY score DESC, triggered_at DESC
    """, (CHART_SIGNAL_MIN_SCORE, CHART_SIGNAL_MIN_ALIGN))
    pending = c.fetchall()

    opened = 0
    for cs_id, coin, direction, score, tf_alignment, funding_signal, cs_entry_price, triggered_at in pending:
        # One trade per coin at a time
        c.execute("SELECT id FROM paper_trades WHERE status='open' AND coin=?", (coin,))
        if c.fetchone():
            c.execute("UPDATE chart_signals SET traded=1 WHERE id=?", (cs_id,))
            conn.commit()
            continue

        # Never trade into a funding headwind
        if funding_signal == "headwind":
            c.execute("UPDATE chart_signals SET traded=1, status='skipped' WHERE id=?", (cs_id,))
            conn.commit()
            print(f"  Chart signal {coin} {direction} — funding headwind, skipping")
            continue

        # Pattern enabled check
        if not is_pattern_enabled(conn, coin, direction):
            c.execute("UPDATE chart_signals SET traded=1, status='skipped' WHERE id=?", (cs_id,))
            conn.commit()
            continue

        price = get_current_price(coin)
        if price <= 0:
            continue

        # Entry lag check — skip if price already moved >40% of the default target
        if cs_entry_price and cs_entry_price > 0:
            if direction == "A":
                already_moved = (price - cs_entry_price) / cs_entry_price
            else:
                already_moved = (cs_entry_price - price) / cs_entry_price
            if already_moved > DEFAULT_TP * 0.40:
                print(f"  Chart signal {coin} {direction} — entry lag {already_moved*100:.1f}%, skipping")
                c.execute("UPDATE chart_signals SET traded=1, status='skipped' WHERE id=?", (cs_id,))
                conn.commit()
                continue

        # TP/SL — dynamic exits, per-coin calibrated params where available
        _atr_mult = get_atr_multiplier(conn, coin)
        _rr_min   = get_rr_minimum(conn, coin)
        dyn_tp, dyn_sl, exit_method, atr_abs = get_dynamic_exits(
            coin, direction, price,
            atr_sl_mult=_atr_mult, rr_min=_rr_min,
        )
        if dyn_tp and dyn_sl:
            tp = max(MIN_TP, min(MAX_TP, dyn_tp))
            sl = max(MIN_SL, min(MAX_SL, dyn_sl))
        else:
            score_factor = score / 100.0
            tp = max(MIN_TP, min(MAX_TP, DEFAULT_TP * score_factor * 1.2))
            sl = DEFAULT_SL
            exit_method = "flat"
            atr_abs = None
        if tp < sl * MIN_RR_RATIO:
            tp = min(MAX_TP, sl * MIN_RR_RATIO)

        # ML confidence — predict win probability from full indicator state
        ml_features = dict(chart_snap, coin=coin, direction=direction,
                           conviction_tier="chart")
        ml_conf     = predict_confidence(ml_features)
        ml_mult     = confidence_to_size_mult(ml_conf)

        # Size — base × Kelly × ATR × strategy allocation × ML confidence
        kelly_mult    = get_kelly_multiplier(conn, coin)
        atr_mult      = get_atr_size_mult(atr_abs, price)
        strategy_mult = get_threshold(conn, "strategy", "chart", "size_mult")
        size = round(CHART_SIGNAL_BASE_SIZE * kelly_mult * atr_mult * strategy_mult * ml_mult, 2)
        size = max(CONVICTION_SIZES["weak"], min(CONVICTION_SIZES["standard"] * 2, size))

        # Market context
        mkt = get_market_context()
        mkt_mult = get_size_multiplier(direction, mkt)
        size = round(size * mkt_mult, 2)
        if coin != "BTC":
            alt_mult = get_altcoin_bias(mkt)
            if direction == "B":
                alt_mult = 2.0 - alt_mult
            size = round(size * alt_mult, 2)
        size = max(CONVICTION_SIZES["weak"], size)

        balance, _, _ = get_balance(conn)
        if balance < size:
            print(f"  Skipping chart signal {coin} — insufficient balance (${balance:.2f})")
            continue

        tags = (f"signal_type:chart_only,coin:{coin},dir:{direction},"
                f"score:{int(score)},align:{tf_alignment},exit:{exit_method}")
        if atr_abs is not None:
            tags += f",atr:{atr_abs:.6f}"
        if _ML_AVAILABLE:
            tags += f",ml:{ml_conf:.2f}"

        now = datetime.now(timezone.utc).isoformat()
        c.execute("""
            INSERT INTO paper_trades
            (coin, direction, entry_price, size_usd, opened_at,
             status, tp_pct, sl_pct, conviction_tier, tags)
            VALUES (?, ?, ?, ?, ?, 'open', ?, ?, 'chart', ?)
        """, (coin, direction, price, size, now, tp, sl, tags))
        trade_id = c.lastrowid

        # Run full chart analysis to get complete indicator snapshot for ML training
        # (chart_signals only stores score + alignment — we need RSI, ADX, TF scores etc.)
        try:
            full_chart = chart_analyze(coin, direction)
        except Exception:
            full_chart = {}
        # Merge chart_signals data into full analysis (prefer richer source)
        chart_snap = full_chart if full_chart.get("rsi") is not None else {
            "score": score, "verdict": "GO", "tf_alignment": tf_alignment,
            "funding_rate": None,
        }
        # Always ensure score/alignment from the original signal are preserved
        chart_snap["score"]        = score
        chart_snap["tf_alignment"] = tf_alignment
        if atr_abs is not None:
            chart_snap["atr"] = atr_abs
        save_chart_snapshot(conn, trade_id, coin, direction, price, chart_snap, "chart", 1.0)
        c.execute("UPDATE chart_signals SET traded=1, status='active' WHERE id=?", (cs_id,))
        deduct_balance(conn, size, trade_id)
        opened += 1
        print(f"  Opened [CHART] {coin} {direction} @ ${price:,.4f} | "
              f"Size=${size:.0f} | TP={tp*100:.1f}% SL={sl*100:.1f}% | "
              f"score={score:.0f} align={tf_alignment}/4 | bal=${get_balance(conn)[0]:.2f}")

    conn.commit()
    return opened


def check_false_negatives(conn):
    """
    For recently skipped trades that are 4h+ or 24h+ old, fetch current price
    and record the % move in the signal direction.  This data feeds
    run_false_negative_learner() which detects and corrects over-filtering.
    Called every autopilot cycle so outcomes are recorded promptly.
    """
    c   = conn.cursor()
    now = datetime.now(timezone.utc)

    # 4h outcomes — skipped trades ≥4h ago, no 4h outcome yet, within last 72h
    c.execute("""
        SELECT id, coin, direction, entry_price
        FROM paper_trades
        WHERE status='skipped'
          AND skip_outcome_4h IS NULL
          AND opened_at <= ?
          AND opened_at >= ?
    """, (
        (now - timedelta(hours=4)).isoformat(),
        (now - timedelta(hours=72)).isoformat(),
    ))
    for trade_id, coin, direction, entry_price in c.fetchall():
        price = get_current_price(coin)
        if price <= 0 or not entry_price or entry_price <= 0:
            continue
        move = ((price - entry_price) / entry_price * 100 if direction == "A"
                else (entry_price - price) / entry_price * 100)
        c.execute("UPDATE paper_trades SET skip_outcome_4h=? WHERE id=?",
                  (round(move, 2), trade_id))

    # 24h outcomes — skipped trades ≥24h ago, no 24h outcome yet, within last 5 days
    c.execute("""
        SELECT id, coin, direction, entry_price
        FROM paper_trades
        WHERE status='skipped'
          AND skip_outcome_24h IS NULL
          AND opened_at <= ?
          AND opened_at >= ?
    """, (
        (now - timedelta(hours=24)).isoformat(),
        (now - timedelta(hours=120)).isoformat(),
    ))
    for trade_id, coin, direction, entry_price in c.fetchall():
        price = get_current_price(coin)
        if price <= 0 or not entry_price or entry_price <= 0:
            continue
        move = ((price - entry_price) / entry_price * 100 if direction == "A"
                else (entry_price - price) / entry_price * 100)
        c.execute("UPDATE paper_trades SET skip_outcome_24h=?, skip_outcome_at=? WHERE id=?",
                  (round(move, 2), now.isoformat(), trade_id))

    conn.commit()


def open_watch_paper_trades(conn):
    """Open micro paper trades ($10) for WATCH alerts — observation only."""
    c = conn.cursor()
    c.execute("""
        SELECT s.id, s.coin, s.direction, s.first_entry_price, s.detected_at
        FROM signals s
        LEFT JOIN paper_trades pt ON pt.signal_id = s.id
        WHERE s.status = 'watch' AND pt.id IS NULL
    """)
    pending = c.fetchall()

    # Cap total concurrent WATCH trades upfront
    c.execute("SELECT COUNT(*) FROM paper_trades WHERE status='open' AND conviction_tier='watch'")
    if c.fetchone()[0] >= MAX_WATCH_TRADES:
        return 0

    opened = 0
    for signal_id, coin, direction, first_price, detected_at in pending:
        # Re-check cap inside loop — may fill up mid-batch
        c.execute("SELECT COUNT(*) FROM paper_trades WHERE status='open' AND conviction_tier='watch'")
        if c.fetchone()[0] >= MAX_WATCH_TRADES:
            break

        # One trade per coin at a time — no opposing or duplicate open positions
        c.execute("SELECT id FROM paper_trades WHERE status='open' AND coin=?", (coin,))
        if c.fetchone():
            continue

        price = get_current_price(coin)
        if price <= 0:
            price = first_price or 0
        if price <= 0:
            continue

        tags = build_tags(coin, direction, "WATCH", None, 1)
        trade_size = CONVICTION_SIZES["watch"]
        balance, _, _ = get_balance(conn)
        # Reserve capital for standard trades — WATCH trades cannot eat into this reserve
        if balance - trade_size < RESERVE_FOR_TRADES:
            break
        if balance < trade_size:
            print(f"  Skipping WATCH {coin} — insufficient balance (${balance:.2f} < ${trade_size})")
            continue

        now = datetime.now(timezone.utc).isoformat()
        c.execute("""
            INSERT INTO paper_trades
            (signal_id, coin, direction, entry_price, size_usd, opened_at,
             status, tp_pct, sl_pct, conviction_tier, tags)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, 'watch', ?)
        """, (signal_id, coin, direction, price,
              trade_size, now,
              DEFAULT_TP, DEFAULT_SL, tags))
        trade_id = c.lastrowid
        deduct_balance(conn, trade_size, trade_id)
        opened += 1
        print(f"  Micro trade (WATCH) {coin} {direction} @ ${price:,.4f} | $10 observation | balance=${get_balance(conn)[0]:.2f}")

    conn.commit()
    return opened


def open_paper_trades(conn):
    # Load adaptive quality thresholds once per cycle — learner updates these over time
    _qs = get_quality_thresholds(conn)
    qs_full     = _qs["full"]      # default 65 — full size
    qs_standard = _qs["standard"]  # default 55 — 75% size
    qs_reduced  = _qs["reduced"]   # default 42 — 50% size
    # below qs_reduced → 25% size

    c = conn.cursor()
    c.execute("""
        SELECT s.id, s.coin, s.direction, s.detected_at, s.signal_strength,
               s.timing_label, s.avg_leverage, COALESCE(s.quality_score, 50.0)
        FROM signals s
        LEFT JOIN paper_trades pt ON pt.signal_id = s.id
        WHERE s.status = 'active' AND pt.id IS NULL
    """)
    pending = c.fetchall()

    opened = 0
    for signal_id, coin, direction, detected_at, strength, timing_label, avg_leverage, quality_score in pending:
        # One trade per coin at a time — no opposing or duplicate open positions
        c.execute("SELECT id FROM paper_trades WHERE status='open' AND coin=?", (coin,))
        if c.fetchone():
            continue

        price = get_current_price(coin)
        if price <= 0:
            continue

        # ── Detect actual leverage and spot status live ───────────────────────
        wallets_json = conn.execute("SELECT wallets FROM signals WHERE id=?", (signal_id,)).fetchone()
        wallets = json.loads((wallets_json[0] if wallets_json else None) or "[]")
        live_avg_lev, live_max_lev, live_lev_type = get_signal_leverage(coin, wallets)
        is_spot = check_spot_position(coin, wallets) if live_avg_lev <= 1.0 else False

        # Dynamic per-coin leverage cap — earned through proven win rate (default 5x)
        # Only advances to higher tiers once the bot proves it can trade that coin well
        coin_max_lev = get_max_leverage(conn, coin, direction)

        # Use live leverage; cap at earned per-coin cap; spot = 1x
        sim_leverage = SPOT_LEVERAGE if is_spot else min(live_avg_lev or 1.0, coin_max_lev)

        tp, sl, should_enter, reason = get_signal_targets(conn, signal_id, price, sim_leverage)
        tags = build_tags(coin, direction, strength or "MEDIUM", timing_label, avg_leverage)

        # ── Pattern enabled check ─────────────────────────────────────────────
        if not is_pattern_enabled(conn, coin, direction):
            print(f"  Skipping {coin} {direction} — pattern paused by learner")
            conn.commit()
            continue

        # ── Chart confirmation (with learned thresholds) ──────────────────────
        chart = chart_analyze(coin, direction)

        # Apply learned RSI threshold for this coin+direction
        learned_rsi_max   = get_threshold(conn, coin, direction, "rsi_long_max")
        learned_rsi_min   = get_threshold(conn, coin, direction, "rsi_short_min")
        learned_vol_min   = get_threshold(conn, coin, direction, "min_volume_ratio")
        learned_score_min = get_threshold(conn, coin, direction, "min_chart_score")
        learned_size_mult = get_threshold(conn, coin, direction, "size_mult")

        # Override chart RSI check with learned threshold
        if chart["rsi"] is not None:
            if direction == "A" and chart["rsi"] > learned_rsi_max:
                chart["verdict"] = "NO"
                chart["reasons"].append(f"Learned RSI ceiling {learned_rsi_max} exceeded (RSI={chart['rsi']})")
            elif direction == "B" and chart["rsi"] < learned_rsi_min:
                chart["verdict"] = "NO"
                chart["reasons"].append(f"Learned RSI floor {learned_rsi_min} not met (RSI={chart['rsi']})")

        # Override volume check with learned minimum
        if chart["volume_ratio"] < learned_vol_min:
            chart["verdict"] = "NO"
            chart["reasons"].append(f"Volume {chart['volume_ratio']}x below learned minimum {learned_vol_min}x")

        # Override chart score minimum
        if chart["score"] < learned_score_min:
            chart["verdict"] = "NO"
            chart["reasons"].append(f"Chart score {chart['score']} below learned minimum {learned_score_min}")

        # ── Coin profile — apply direction win rate and learned RSI bounds ──────
        profile = get_coin_profile(conn, coin)
        if profile and profile.get("wallet_trades", 0) >= 30:
            dir_wr = profile.get("long_win_rate" if direction == "A" else "short_win_rate") or 0
            # Skip directions where this specific coin has historically poor win rate
            if 0 < dir_wr < 0.25 and profile["wallet_trades"] >= 50:
                chart["verdict"] = "NO"
                chart["reasons"].append(
                    f"Coin profile: {direction} win rate {dir_wr*100:.0f}% on {coin} — historically poor direction"
                )
            # Apply best RSI bounds learned from wallet trades + chart snapshots
            if direction == "A" and profile.get("best_rsi_long_max") and chart.get("rsi") is not None:
                if chart["rsi"] > profile["best_rsi_long_max"]:
                    chart["verdict"] = "NO"
                    chart["reasons"].append(
                        f"RSI {chart['rsi']:.0f} above coin profile ceiling {profile['best_rsi_long_max']:.0f}"
                    )
            elif direction == "B" and profile.get("best_rsi_long_min") and chart.get("rsi") is not None:
                if chart["rsi"] < profile["best_rsi_long_min"]:
                    chart["verdict"] = "NO"
                    chart["reasons"].append(
                        f"RSI {chart['rsi']:.0f} below coin profile floor {profile['best_rsi_long_min']:.0f}"
                    )

        chart_tag = f"chart:{chart['verdict'].lower()}"
        if chart_tag not in tags:
            tags = tags + "," + chart_tag

        # ── High-leverage hard gates — >10x only on truly elite setups ─────────
        # Even if the coin has EARNED a higher leverage tier, the current trade
        # must clear all three bars to actually use it.  A good long-term WR
        # doesn't guarantee THIS trade is the right moment for high leverage.
        if sim_leverage > 10.0:
            gates_met = (
                chart["verdict"] == "GO"
                and chart.get("tf_alignment", 0) >= 2
                and quality_score >= 65.0
            )
            if not gates_met:
                sim_leverage = min(sim_leverage, 10.0)
                tp, sl, should_enter, reason = get_signal_targets(conn, signal_id, price, sim_leverage)
                tags = tags + ",lev_gated"   # learner can see which setups got gated

        # chart:caution — re-cap leverage and recalculate targets
        # Data: caution + high leverage caused most losses (ETH 22x caution = -$92, -$25)
        if chart["verdict"] == "CAUTION" and sim_leverage > CAUTION_MAX_LEVERAGE:
            sim_leverage = CAUTION_MAX_LEVERAGE
            tp, sl, should_enter, reason = get_signal_targets(conn, signal_id, price, sim_leverage)
            tags = tags + ",lev_capped"

        if chart["verdict"] == "NO":
            print(f"  Chart NO — skipping {coin} {direction} | score={chart['score']} | {chart['reasons'][0] if chart['reasons'] else ''}")
            now = datetime.now(timezone.utc).isoformat()
            c.execute("""
                INSERT INTO paper_trades
                (signal_id, coin, direction, entry_price, size_usd, opened_at,
                 status, tp_pct, sl_pct, conviction_tier, tags, skip_reason)
                VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?, ?, 'skipped', ?, ?)
            """, (signal_id, coin, direction, price, CONVICTION_SIZES["standard"], now,
                  tp, sl, tags, f"chart NO (score={chart['score']}): {'; '.join(chart['reasons'])}"))
            conn.commit()
            continue

        # ── Combination indicator gate ────────────────────────────────────────
        # Checks the current RSI+ADX+volume state against known losing combos.
        # Mined from our own trades + thousands of elite wallet examples.
        # skip=True → kill zone (historically ≤18% WR); combo_mult adjusts size.
        combo_mult, combo_skip, combo_reason = get_combo_adjustment(
            conn,
            rsi          = chart.get("rsi"),
            adx_label    = chart.get("adx_label"),
            volume_ratio = chart.get("volume_ratio"),
            direction    = direction,
            coin         = coin,
        )
        if combo_skip:
            print(f"  Combo kill zone — {coin} {direction}: {combo_reason}")
            now = datetime.now(timezone.utc).isoformat()
            c.execute("""
                INSERT INTO paper_trades
                (signal_id, coin, direction, entry_price, size_usd, opened_at,
                 status, tp_pct, sl_pct, conviction_tier, tags, skip_reason)
                VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?, ?, 'skipped', ?, ?)
            """, (signal_id, coin, direction, price, CONVICTION_SIZES["standard"], now,
                  tp, sl, tags + ",combo:skip", f"combo kill zone: {combo_reason}"))
            conn.commit()
            continue

        # ── Dynamic exits — ATR-based SL + S/R TP ────────────────────────────
        # Per-coin calibrated params used where available (fallback: global learned).
        _atr_mult = get_atr_multiplier(conn, coin)
        _rr_min   = get_rr_minimum(conn, coin)
        dyn_tp, dyn_sl, exit_method, atr_abs = get_dynamic_exits(
            coin, direction, price,
            nearest_support=chart.get("nearest_support"),
            nearest_resistance=chart.get("nearest_resistance"),
            atr_sl_mult=_atr_mult,
            rr_min=_rr_min,
        )
        if dyn_tp and dyn_sl:
            # Respect leverage capital-risk cap — ATR stop still can't risk >8% of capital
            if sim_leverage > 1.0:
                price_sl_cap = MAX_CAPITAL_RISK / sim_leverage
                dyn_sl = max(MIN_PRICE_SL, min(dyn_sl, price_sl_cap))
            dyn_tp = max(MIN_TP, min(MAX_TP, dyn_tp))
            dyn_sl = max(MIN_PRICE_SL if sim_leverage > 1.0 else MIN_SL, min(MAX_SL, dyn_sl))
            # Enforce minimum R:R
            if dyn_tp < dyn_sl * MIN_RR_RATIO:
                dyn_tp = min(MAX_TP, dyn_sl * MIN_RR_RATIO)
            tp, sl = dyn_tp, dyn_sl
            tags = tags + f",exit:{exit_method}"
            if atr_abs is not None:
                chart["atr"] = atr_abs   # stored in snapshot for learner
        else:
            tags = tags + ",exit:flat"

        # ── ADX-based TP widening — strong trends justify bigger targets ──────
        adx_label = chart.get("adx_label", "unknown")
        if adx_label == "strong":
            tp = min(MAX_TP, tp * 1.30)
        elif adx_label == "trending":
            tp = min(MAX_TP, tp * 1.15)
        elif adx_label == "choppy":
            tp = max(MIN_TP, tp * 0.80)
            sl = max(MIN_SL, sl * 0.85)  # tighten SL too in choppy conditions

        # ── Elite consensus — multiple watchlist wallets agreeing = strong signal ─
        consensus_count, consensus_wallets = count_elite_consensus(conn, coin, direction)
        consensus_size_mult = 1.0
        if consensus_count >= 5:
            consensus_size_mult = CONSENSUS_SIZE_HIGH
            tp = min(MAX_TP, tp * CONSENSUS_TP_HIGH)
            print(f"  CONSENSUS STRONG {coin} {direction}: {consensus_count} elite wallets in {CONSENSUS_WINDOW_MIN}min → {consensus_size_mult}x size, TP +40%")
        elif consensus_count >= CONSENSUS_MIN:
            consensus_size_mult = CONSENSUS_SIZE_MED
            tp = min(MAX_TP, tp * CONSENSUS_TP_MED)
            print(f"  CONSENSUS {coin} {direction}: {consensus_count} elite wallets in {CONSENSUS_WINDOW_MIN}min → {consensus_size_mult}x size, TP +25%")

        # ── Hybrid boost — wallet signal + chart signal agree ────────────────
        is_hybrid, hybrid_cs_id, hybrid_score, hybrid_align = check_hybrid_signal(conn, coin, direction)
        hybrid_size_mult = 1.0
        if is_hybrid:
            # Base hybrid multiplier × learned hybrid allocation
            learned_hybrid = get_threshold(conn, "strategy", "hybrid", "size_mult")
            hybrid_size_mult = HYBRID_SIZE_MULT * learned_hybrid
            tp = min(MAX_TP, tp * HYBRID_TP_MULT)
            tags = tags + f",signal_type:hybrid,hybrid:chart_score={int(hybrid_score or 0)}"
            print(f"  HYBRID {coin} {direction}: wallet + chart agree (score={hybrid_score:.0f} align={hybrid_align}/4) → {hybrid_size_mult:.1f}x size, TP +20%")
        else:
            tags = tags + ",signal_type:wallet"

        # ── Pattern memory — skip repeat losers (current leverage regime only) ─────
        # Only considers trades taken at or below the current max leverage cap
        # (MAX_SIM_LEVERAGE = 10x). This ensures pre-reseed 22-25x losses don't
        # permanently blacklist coins that are performing fine at the new 5x cap.
        # Requires 8 trades (not 5) to avoid early false positives.
        coin_dir_tag = f"coin:{coin}"
        thirty_days_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        c.execute("""
            SELECT COUNT(*) as trades,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins
            FROM paper_trades
            WHERE tags LIKE ? AND status='closed'
              AND closed_at >= ?
              AND (sim_leverage IS NULL OR sim_leverage <= ?)
        """, (f"%{coin_dir_tag}%", thirty_days_ago, MAX_SIM_LEVERAGE))
        pat = c.fetchone()
        if pat and pat[0] and pat[0] >= 8:
            wins_recent = pat[1] or 0
            loss_rate = 1 - (wins_recent / pat[0])
            if loss_rate >= 0.70:
                print(f"  Pattern skip — {coin} has {loss_rate*100:.0f}% loss rate over {pat[0]} recent trades (≤{MAX_SIM_LEVERAGE}x leverage)")
                now = datetime.now(timezone.utc).isoformat()
                c.execute("""
                    INSERT INTO paper_trades
                    (signal_id, coin, direction, entry_price, size_usd, opened_at,
                     status, tp_pct, sl_pct, conviction_tier, tags, skip_reason)
                    VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?, ?, 'skipped', ?, ?)
                """, (signal_id, coin, direction, price, CONVICTION_SIZES["standard"], now,
                      tp, sl, tags, f"pattern memory: {loss_rate*100:.0f}% loss rate over {pat[0]} recent trades"))
                conn.commit()
                continue

        if not should_enter:
            if strength == "WEAK":
                trade_size = CONVICTION_SIZES["weak"]
                balance, _, _ = get_balance(conn)
                if balance < trade_size:
                    print(f"  Skipping WEAK {coin} — insufficient balance (${balance:.2f})")
                    conn.commit()
                    continue
                now = datetime.now(timezone.utc).isoformat()
                c.execute("""
                    INSERT INTO paper_trades
                    (signal_id, coin, direction, entry_price, size_usd, opened_at,
                     status, tp_pct, sl_pct, conviction_tier, tags, skip_reason)
                    VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, 'weak', ?, ?)
                """, (signal_id, coin, direction, price, trade_size, now,
                      tp, sl, tags, f"entry lag but tracking: {reason}"))
                trade_id = c.lastrowid
                deduct_balance(conn, trade_size, trade_id)
                opened += 1
                print(f"  Tracking (WEAK) {coin} {direction} @ ${price:,.4f} | $50 | entry lag | balance=${get_balance(conn)[0]:.2f}")
            else:
                print(f"  Skipping {coin} {direction} — {reason}")
                now = datetime.now(timezone.utc).isoformat()
                c.execute("""
                    INSERT INTO paper_trades
                    (signal_id, coin, direction, entry_price, size_usd, opened_at,
                     status, tp_pct, sl_pct, conviction_tier, tags, skip_reason)
                    VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?, ?, 'skipped', ?, ?)
                """, (signal_id, coin, direction, price, CONVICTION_SIZES["standard"], now,
                      tp, sl, tags, reason))
            conn.commit()
            continue

        size, avg_lev, max_lev, lev_type = compute_position_size(conn, signal_id)
        if strength == "WEAK":
            size = CONVICTION_SIZES["weak"]
            conviction_tier = "weak"
        else:
            conviction_tier = "standard"

        # Chart CAUTION reduces size, GO can boost it
        size = round(size * chart["size_mult"], 2)

        # Apply what the bot has learned about this specific pattern
        size = round(size * learned_size_mult, 2)

        # Elite consensus boost — multiple proven wallets agreeing = high conviction
        size = round(size * consensus_size_mult, 2)

        # Hybrid boost — wallet signal + chart signal agree simultaneously
        size = round(size * hybrid_size_mult, 2)

        # Market context adjusts size based on Fear & Greed + BTC trend
        mkt = get_market_context()
        mkt_mult = get_size_multiplier(direction, mkt)
        size = round(size * mkt_mult, 2)

        # Altcoin bias — when BTC dominance rising, altcoin longs get penalized
        alt_mult = 1.0
        if coin != "BTC":
            alt_mult = get_altcoin_bias(mkt)
            # Only penalize longs when dominance rising, only boost longs when falling
            if direction == "B":
                alt_mult = 2.0 - alt_mult  # invert — rising dom = good for shorts
            size = round(size * alt_mult, 2)

        # OI signal — open interest rising = more conviction, dropping = reduce size
        oi_mult = get_oi_size_mult(coin, direction)
        if oi_mult != 1.0:
            size = round(size * oi_mult, 2)
            oi_signal_str = "rising" if oi_mult > 1.0 else ("liq_cascade" if oi_mult <= 0.55 else "dropping")
            tags = tags + f",oi:{oi_signal_str}"

        # ATR sizing — high volatility = smaller position to control risk
        _atr_size = get_atr_size_mult(atr_abs, price)
        if _atr_size != 1.0:
            size = round(size * _atr_size, 2)
            if _atr_size < 1.0:
                tags = tags + f",atr_size:{_atr_size:.2f}"

        # Strategy allocation — learner shifts weight toward whichever signal type is winning
        _strat_mult = get_threshold(conn, "strategy", "wallet", "size_mult")
        if _strat_mult != 1.0:
            size = round(size * _strat_mult, 2)
            tags = tags + f",strat_w:{_strat_mult:.2f}"

        # ML confidence — predict win probability, scale size accordingly
        _ml_features = dict(chart, coin=coin, direction=direction,
                            conviction_tier=conviction_tier)
        _ml_conf = predict_confidence(_ml_features)
        _ml_mult = confidence_to_size_mult(_ml_conf)
        if _ml_mult != 1.0:
            size = round(size * _ml_mult, 2)
            tags = tags + f",ml:{_ml_conf:.2f}"

        # Quality score gate — thresholds are adaptive (learner tunes them from trade outcomes)
        # Falls back to defaults (65/55/42) until enough data accumulates
        if quality_score >= qs_full:
            quality_mult = 1.0
        elif quality_score >= qs_standard:
            quality_mult = 0.75
        elif quality_score >= qs_reduced:
            quality_mult = 0.50
        else:
            quality_mult = 0.25
        size = round(size * quality_mult, 2)
        tags = tags + f",qs:{quality_score:.0f}"

        # Combination indicator adjustment — known good/bad indicator state patterns
        size = round(size * combo_mult, 2)
        if combo_mult < 0.99:
            tags = tags + ",combo:reduced"
        elif combo_mult > 1.01:
            tags = tags + ",combo:boosted"

        size = max(CONVICTION_SIZES["weak"], size)

        balance, _, _ = get_balance(conn)
        if balance < size:
            print(f"  Skipping {coin} [{conviction_tier.upper()}] — insufficient balance (${balance:.2f} < ${size:.0f})")
            conn.commit()
            continue

        # ── Enrich tags with all signals the learner can analyze later ────────
        extra_tags = []
        if chart.get("adx_label") and chart["adx_label"] != "unknown":
            extra_tags.append(f"adx:{chart['adx_label']}")
        if chart.get("rsi") is not None:
            extra_tags.append(f"rsi:{chart['rsi']:.0f}")
        if chart.get("volume_ratio") is not None:
            extra_tags.append(f"vol:{chart['volume_ratio']:.1f}")
        if consensus_count >= CONSENSUS_MIN:
            extra_tags.append(f"consensus:{consensus_count}")
        if chart.get("sr_label") and chart["sr_label"] != "no S/R data":
            sr_zone = "support" if (direction == "A" and chart.get("nearest_support")) else \
                      "resistance" if (direction == "B" and chart.get("nearest_resistance")) else "midrange"
            extra_tags.append(f"sr:{sr_zone}")
        if sim_leverage > 1.0:
            extra_tags.append(f"lev:{sim_leverage:.0f}x")
        if is_spot:
            extra_tags.append("spot")
        # Tag the graduation tier cap that was in effect — learner uses this to
        # compare performance at different leverage tiers per coin
        extra_tags.append(f"lev_tier:{int(coin_max_lev)}x")
        if extra_tags:
            tags = tags + "," + ",".join(extra_tags)

        now = datetime.now(timezone.utc).isoformat()
        c.execute("""
            INSERT INTO paper_trades
            (signal_id, coin, direction, entry_price, size_usd, opened_at,
             status, tp_pct, sl_pct, conviction_tier, tags, sim_leverage, lev_type, is_spot)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)
        """, (signal_id, coin, direction, price, size, now, tp, sl, conviction_tier, tags,
              sim_leverage, live_lev_type if sim_leverage > 1.0 else "none", int(is_spot)))
        trade_id = c.lastrowid
        save_chart_snapshot(conn, trade_id, coin, direction, price, chart, conviction_tier, sim_leverage)
        deduct_balance(conn, size, trade_id)
        opened += 1
        chart_str = (f"chart={chart['verdict']}({chart['score']}) RSI={chart['rsi']} "
                     f"ADX={chart.get('adx_label','?')} vol={chart['volume_ratio']}x")
        mkt_str   = f"F&G={mkt['fng_score']} dom={mkt.get('btc_dominance','?')}% ({mkt_mult}x/{alt_mult}x)"
        lev_str   = f"SPOT" if is_spot else (f"{sim_leverage:.0f}x {live_lev_type}" if sim_leverage > 1.0 else "1x")
        sr_str    = chart.get("sr_label", "")[:40] if chart.get("sr_label") else ""
        print(f"  Opened [{conviction_tier.upper()}] {coin} {direction} @ ${price:,.4f} | "
              f"Size=${size:.0f} | TP={tp*100:.1f}% SL={sl*100:.2f}% | {lev_str} | {chart_str} | {mkt_str}"
              + (f" | {sr_str}" if sr_str else "") +
              f" | bal=${get_balance(conn)[0]:.2f}")

    conn.commit()
    return opened


# ── Close trades ──────────────────────────────────────────────────────────────

def close_paper_trades(conn):
    c = conn.cursor()
    c.execute("""
        SELECT id, coin, direction, entry_price, size_usd, opened_at, tp_pct, sl_pct,
               COALESCE(sim_leverage, 1.0), COALESCE(partial_closed, 0),
               COALESCE(trail_activated, 0), trail_stop_price
        FROM paper_trades WHERE status = 'open'
    """)
    open_trades = c.fetchall()

    closed = 0
    now = datetime.now(timezone.utc)

    for trade_id, coin, direction, entry_price, size_usd, opened_at_str, tp_pct, sl_pct, sim_leverage, partial_closed, trail_activated, trail_stop_price in open_trades:
        current_price = get_current_price(coin)
        if current_price <= 0:
            continue

        tp_pct     = tp_pct or DEFAULT_TP
        sl_pct     = sl_pct or DEFAULT_SL
        sim_leverage = sim_leverage or 1.0

        opened_at  = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
        hold_hours = (now - opened_at).total_seconds() / 3600

        # Price move % — same regardless of leverage
        if direction == "A":
            price_move_pct = (current_price - entry_price) / entry_price
        else:
            price_move_pct = (entry_price - current_price) / entry_price

        # Capital P&L — amplified by leverage
        capital_pnl_pct = price_move_pct * sim_leverage
        pnl_usd         = size_usd * capital_pnl_pct
        # pnl_pct stored as price_move for consistency with TP/SL price checks
        pnl_pct = price_move_pct
        reason  = None

        # TP/SL checks in price terms — consistent regardless of leverage
        if pnl_pct <= -sl_pct:
            cap_loss = abs(capital_pnl_pct) * 100
            reason = f"stop loss ({sl_pct*100:.2f}% price | {cap_loss:.1f}% capital)"
        elif pnl_pct >= tp_pct:
            cap_gain = capital_pnl_pct * 100
            reason = f"take profit ({tp_pct*100:.1f}% price | {cap_gain:.1f}% capital)"
        elif hold_hours >= MAX_HOLD_HOURS:
            reason = f"time limit ({MAX_HOLD_HOURS}h)"

        # ── Trailing stop — activate at TRAIL_TRIGGER_PCT, then protect gains ──
        if not reason:
            if trail_activated and trail_stop_price:
                # Check if trail stop was hit
                if direction == "A" and current_price <= trail_stop_price:
                    reason = f"trailing stop (${trail_stop_price:,.4f})"
                elif direction == "B" and current_price >= trail_stop_price:
                    reason = f"trailing stop (${trail_stop_price:,.4f})"

            if not reason and pnl_pct >= TRAIL_TRIGGER_PCT:
                # Activate or tighten the trail
                if direction == "A":
                    new_trail = round(current_price * (1 - TRAIL_DISTANCE_PCT), 8)
                    if not trail_activated or new_trail > (trail_stop_price or 0):
                        c.execute("UPDATE paper_trades SET trail_activated=1, trail_stop_price=? WHERE id=?",
                                  (new_trail, trade_id))
                        if not trail_activated:
                            print(f"  [~] Trail activated {coin} LONG @ ${current_price:,.4f} → stop ${new_trail:,.4f}")
                else:
                    new_trail = round(current_price * (1 + TRAIL_DISTANCE_PCT), 8)
                    if not trail_activated or new_trail < (trail_stop_price or float("inf")):
                        c.execute("UPDATE paper_trades SET trail_activated=1, trail_stop_price=? WHERE id=?",
                                  (new_trail, trade_id))
                        if not trail_activated:
                            print(f"  [~] Trail activated {coin} SHORT @ ${current_price:,.4f} → stop ${new_trail:,.4f}")

        # ── Partial profit taking — bank 50% at 60% of TP ────────────────────
        if not reason and not partial_closed and price_move_pct >= tp_pct * PARTIAL_TP_TRIGGER:
            partial_size    = size_usd * PARTIAL_SIZE
            partial_cap_pnl = price_move_pct * sim_leverage * PARTIAL_SIZE
            partial_pnl_usd = size_usd * partial_cap_pnl
            new_size        = round(size_usd * (1 - PARTIAL_SIZE), 2)
            c.execute("""
                UPDATE paper_trades
                SET size_usd=?, partial_closed=1, partial_close_price=?, partial_pnl=?
                WHERE id=?
            """, (new_size, current_price, round(partial_pnl_usd, 2), trade_id))
            credit_balance(conn, partial_size, round(partial_pnl_usd, 2), trade_id)
            conn.commit()
            print(f"  [½] Partial close {coin} {direction} @ ${current_price:,.4f} — "
                  f"banked ${partial_pnl_usd:+.2f} ({price_move_pct*100:.1f}% of {tp_pct*100:.1f}% TP) "
                  f"| half still running | bal=${get_balance(conn)[0]:.2f}")

        # Exit signal check — chart-based first, then Elite wallet consensus
        if not reason:
            exit_triggered, exit_reason = check_exit_signals(
                conn, coin, direction, entry_price, tp_pct, current_price, opened_at_str
            )
            if exit_triggered:
                reason = f"exit signal — {exit_reason}"

        if reason:
            c.execute("""
                UPDATE paper_trades
                SET exit_price=?, pnl=?, pnl_pct=?, capital_pnl_pct=?, closed_at=?, status='closed'
                WHERE id=?
            """, (current_price, round(pnl_usd, 2), round(pnl_pct * 100, 2),
                  round(capital_pnl_pct * 100, 2), now.isoformat(), trade_id))
            outcome = "win" if pnl_usd > 0 else ("breakeven" if pnl_usd == 0 else "loss")
            hold_secs = (now - opened_at).total_seconds()
            update_chart_snapshot_outcome(conn, trade_id, outcome, round(pnl_pct * 100, 2), hold_secs)
            credit_balance(conn, size_usd, round(pnl_usd, 2), trade_id)
            closed += 1
            balance_now = get_balance(conn)[0]
            emoji = "+" if pnl_usd > 0 else "-"
            sign = "+" if pnl_usd >= 0 else ""
            print(f"  [{emoji}] Closed {coin} {direction} ({reason}): "
                  f"{pnl_pct*100:+.1f}% / ${pnl_usd:+.2f} | wallet=${balance_now:.2f}")

    conn.commit()
    return closed


# ── Summary ───────────────────────────────────────────────────────────────────

def print_summary(conn):
    c = conn.cursor()
    c.execute("""
        SELECT COUNT(*) as total,
               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
               SUM(pnl) as total_pnl,
               AVG(pnl_pct) as avg_pnl_pct
        FROM paper_trades WHERE status = 'closed'
    """)
    row = c.fetchone()
    total, wins, total_pnl, avg_pct = row
    if total and total > 0:
        print(f"\nPaper Trading Summary")
        print(f"  Closed trades:  {total}")
        print(f"  Win rate:       {(wins or 0)/total*100:.1f}%")
        print(f"  Total PnL:      ${total_pnl or 0:+.2f}")
        print(f"  Avg per trade:  {avg_pct or 0:+.2f}%")
    else:
        print("\nNo closed paper trades yet.")

    c.execute("SELECT COUNT(*) FROM paper_trades WHERE status='open'")
    print(f"  Open trades:      {c.fetchone()[0]}")
    c.execute("SELECT COUNT(*) FROM paper_trades WHERE status='skipped'")
    print(f"  Skipped (lag):    {c.fetchone()[0]}")


def update_pattern_stats(conn):
    """
    Recompute win rates per tag from all closed trades.
    Flags any 'weak' pattern that has crossed 65%+ win rate.
    """
    c = conn.cursor()
    c.execute("""
        SELECT tags, pnl, pnl_pct FROM paper_trades
        WHERE status = 'closed' AND tags IS NOT NULL
    """)
    rows = c.fetchall()

    tag_data = {}
    for tags_str, pnl, pnl_pct in rows:
        for tag in tags_str.split(","):
            tag = tag.strip()
            if not tag:
                continue
            if tag not in tag_data:
                tag_data[tag] = {"trades": 0, "wins": 0, "pnl": 0.0, "pnl_pcts": []}
            tag_data[tag]["trades"] += 1
            if pnl and pnl > 0:
                tag_data[tag]["wins"] += 1
            if pnl:
                tag_data[tag]["pnl"] += pnl
            if pnl_pct:
                tag_data[tag]["pnl_pcts"].append(pnl_pct)

    now = datetime.now(timezone.utc).isoformat()
    upgrades = []
    for tag, d in tag_data.items():
        avg_pct = sum(d["pnl_pcts"]) / len(d["pnl_pcts"]) if d["pnl_pcts"] else 0
        wr = d["wins"] / d["trades"] if d["trades"] > 0 else 0
        c.execute("""
            INSERT INTO pattern_stats (tag, trades, wins, total_pnl, avg_pnl_pct, last_updated)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tag) DO UPDATE SET
                trades=excluded.trades, wins=excluded.wins,
                total_pnl=excluded.total_pnl, avg_pnl_pct=excluded.avg_pnl_pct,
                last_updated=excluded.last_updated
        """, (tag, d["trades"], d["wins"], round(d["pnl"], 2), round(avg_pct, 2), now))

        # Flag weak patterns that are secretly winning
        if tag.startswith("strength:WEAK") and d["trades"] >= 10 and wr >= 0.65:
            upgrades.append((tag, wr, d["trades"]))

    conn.commit()

    if upgrades:
        print("\n🔔 PATTERN UPGRADE ALERTS — weak signals worth watching:")
        for tag, wr, n in upgrades:
            print(f"  {tag}: {wr*100:.0f}% win rate over {n} trades — consider upgrading!")

    return tag_data


def print_pattern_report(conn):
    """Print top performing and underperforming patterns."""
    c = conn.cursor()
    c.execute("""
        SELECT tag, trades, wins, ROUND(wins*100.0/trades,1) as wr,
               ROUND(avg_pnl_pct,2) as avg_pct, ROUND(total_pnl,2) as total_pnl
        FROM pattern_stats WHERE trades >= 5
        ORDER BY wr DESC LIMIT 20
    """)
    rows = c.fetchall()
    if not rows:
        return
    print("\nTop Patterns (min 5 trades):")
    print(f"  {'Tag':<30} {'Trades':<8} {'WR%':<8} {'Avg%':<8} {'Total PnL'}")
    print("  " + "-" * 65)
    for tag, trades, wins, wr, avg_pct, total_pnl in rows:
        print(f"  {tag:<30} {trades:<8} {wr:<8.1f} {avg_pct:<8.2f} ${total_pnl:+.2f}")


def run():
    init_db()
    conn = get_connection()

    check_false_negatives(conn)

    print("Opening micro trades for WATCH alerts...")
    watch_opened = open_watch_paper_trades(conn)
    print(f"Opened: {watch_opened} WATCH micro trade(s)")

    print("\nChecking for new signals to paper trade...")
    opened = open_paper_trades(conn)
    print(f"Opened: {opened} new paper trade(s)")

    print("\nChecking for chart-only signals...")
    chart_opened = open_chart_trades(conn)
    print(f"Opened: {chart_opened} chart signal trade(s)")

    print("\nChecking open paper trades...")
    closed = close_paper_trades(conn)
    print(f"Closed: {closed} paper trade(s)")

    print("\nUpdating pattern stats...")
    update_pattern_stats(conn)

    print_summary(conn)
    print_pattern_report(conn)
    conn.close()


if __name__ == "__main__":
    run()
