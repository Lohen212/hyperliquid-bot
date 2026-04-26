"""
Trader scoring system — finds consistently profitable traders regardless of size.

Composite Score (0-100):
  Win Rate        45%  — steep curve, 80%+ is where real points are earned
  Profit Factor   35%  — total $ won / total $ lost (the single most powerful metric)
  Consistency     20%  — lowest win rate across all time windows (no one-hit wonders)

Profit Factor explained:
  1.0  = breaking even (every dollar won, a dollar lost)
  2.0  = making $2 for every $1 lost — good
  3.0  = making $3 for every $1 lost — elite
  5.0+ = exceptional

Hard filters (ALL must pass to appear on watchlist):
  - Minimum 30 closing trades in best window  (statistical significance)
  - Minimum 60% win rate
  - Positive total PnL in best window         (must be net profitable)
  - Profit factor must be > 1.0               (can't be losing money overall)
  - Minimum avg $1 profit per closing trade   (filters dust/arb traders)
  - Trades must span at least 14 days         (filters bots)
  - Max 100 trades/day average                (filters HFT bots)
  - Must have a closing trade in last 90 days (filters inactive/ghost accounts)
  - Risk:Reward must be under 75              (above = likely arb, not directional)

Score multiplier — sample confidence:
  30-49 trades : 0.82x
  50-99 trades : 0.90x
  100-199 trades: 0.96x
  200+ trades  : 1.00x
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

from datetime import datetime, timezone, timedelta
from db import get_connection, init_db

LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "scorer_run.log")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)

WINDOWS = {"7d": 7, "30d": 30, "90d": 90, "180d": 180, "365d": 365, "all": None}
WATCHLIST_SIZE     = 500
MIN_TRADES         = 30
MIN_WIN_RATE       = 0.60
MIN_AVG_PNL        = 1.0
MIN_PROFIT_FACTOR  = 1.0      # must make more than they lose overall
MAX_PROFIT_FACTOR  = 25.0     # above this = almost certainly arb, not directional trading
MIN_ELITE_PNL      = 5000.0   # minimum all-time PnL for Elite tier
MIN_DAYS_ACTIVE    = 14
MAX_TRADES_PER_DAY = 100
RECENCY_DAYS       = 90
MAX_RR             = 75.0


def cutoff(days):
    if days is None:
        return "2000-01-01"
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def get_activity_profile(c, address):
    """Return (days_active, avg_trades_per_day, days_since_last_trade)."""
    c.execute("""
        SELECT MIN(open_time), MAX(open_time), COUNT(*)
        FROM trades WHERE address=? AND pnl != 0
    """, (address,))
    row = c.fetchone()
    if not row or not row[0]:
        return 0, 0, 9999
    try:
        first = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
        last  = datetime.fromisoformat(row[1].replace("Z", "+00:00"))
        now   = datetime.now(timezone.utc)
        days       = max(1, (last - first).days)
        days_since = (now - last).days
        return days, row[2] / days, days_since
    except Exception:
        return 0, 0, 9999


def compute_window_stats(c, address):
    stats = {}
    for label, days in WINDOWS.items():
        since = cutoff(days)
        c.execute("""
            SELECT
                COUNT(*)                                                        as trades,
                SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END)                      as wins,
                SUM(pnl)                                                        as total_pnl,
                AVG(pnl)                                                        as avg_pnl,
                AVG(size * entry_price)                                         as avg_size_usd,
                SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END)                    as gross_profit,
                SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END)               as gross_loss
            FROM trades
            WHERE address=? AND open_time >= ? AND pnl != 0
        """, (address, since))
        row = c.fetchone()
        trades       = row[0] or 0
        wins         = row[1] or 0
        total_pnl    = row[2] or 0.0
        avg_pnl      = row[3] or 0.0
        avg_size_usd = row[4] or 0.0
        gross_profit = row[5] or 0.0
        gross_loss   = row[6] or 0.0
        win_rate     = wins / trades if trades > 0 else 0.0
        profit_factor = round(gross_profit / gross_loss, 3) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

        c.execute("""
            SELECT coin, SUM(pnl) as coin_pnl
            FROM trades WHERE address=? AND open_time >= ? AND pnl != 0
            GROUP BY coin ORDER BY coin_pnl DESC LIMIT 1
        """, (address, since))
        best = c.fetchone()
        best_coin = best[0] if best else ""

        stats[label] = {
            "trades": trades, "wins": wins, "win_rate": win_rate,
            "total_pnl": total_pnl, "avg_pnl": avg_pnl,
            "avg_size_usd": avg_size_usd, "best_coin": best_coin,
            "gross_profit": gross_profit, "gross_loss": gross_loss,
            "profit_factor": profit_factor,
        }
    return stats


def win_rate_curve(wr):
    """Steep curve — near-zero below 60%, strong rewards from 75%+."""
    if wr < 0.50: return 0.0
    if wr < 0.60: return (wr - 0.50) / 0.10 * 0.05
    if wr < 0.70: return 0.05 + (wr - 0.60) / 0.10 * 0.15
    if wr < 0.80: return 0.20 + (wr - 0.70) / 0.10 * 0.35
    if wr < 0.85: return 0.55 + (wr - 0.80) / 0.05 * 0.25
    if wr < 0.90: return 0.80 + (wr - 0.85) / 0.05 * 0.15
    return 0.95 + min((wr - 0.90) / 0.10, 1.0) * 0.05


def profit_factor_score(pf):
    """
    Curve for profit factor:
      <= 1.0 : 0     (losing or breaking even)
      1.0-1.5: 0-15% (marginal)
      1.5-2.0: 15-35%
      2.0-3.0: 35-65%
      3.0-5.0: 65-90%
      5.0+   : 90-100%
    """
    if pf <= 1.0: return 0.0
    if pf < 1.5:  return (pf - 1.0) / 0.5 * 0.15
    if pf < 2.0:  return 0.15 + (pf - 1.5) / 0.5 * 0.20
    if pf < 3.0:  return 0.35 + (pf - 2.0) / 1.0 * 0.30
    if pf < 5.0:  return 0.65 + (pf - 3.0) / 2.0 * 0.25
    return 0.90 + min((pf - 5.0) / 5.0, 1.0) * 0.10


def consistency_score(stats):
    """Floor win rate across meaningful time windows — excludes 7d (too short)."""
    window_wrs = [stats[l]["win_rate"] for l in ["30d", "90d", "180d", "365d"]]
    valid = [wr for wr, l in zip(window_wrs, ["30d", "90d", "180d", "365d"])
             if stats[l]["trades"] >= MIN_TRADES]
    if not valid:
        return 0.0
    return win_rate_curve(min(valid))


def sample_confidence(trades):
    """More trades = more reliable signal."""
    if trades < 50:  return 0.82
    if trades < 100: return 0.90
    if trades < 200: return 0.96
    return 1.0


def best_window(stats):
    """
    Pick the most recent window where the trader passes the core filters.
    Tries 90d first — if a trader is on a genuine hot streak recently, use that.
    Falls back to 180d, 365d, all if earlier windows don't qualify.
    """
    for label in ["90d", "180d", "365d", "all"]:
        s = stats[label]
        if s["trades"] >= MIN_TRADES and s["win_rate"] >= MIN_WIN_RATE and s["total_pnl"] > 0:
            return label, s
    # No window passed filters — return most data-rich window for scoring to reject
    for label in ["180d", "365d", "all"]:
        if stats[label]["trades"] >= MIN_TRADES:
            return label, stats[label]
    return "all", stats["all"]


def compute_score(stats, days_active=0, avg_per_day=0, days_since_last=9999, risk_reward=0.0):
    label, s = best_window(stats)
    s_all  = stats["all"]
    pf_all = s_all["profit_factor"]   # all-time PF for arb detection

    # ── Hard filters ──────────────────────────────────────────────────────────
    if s["trades"] < MIN_TRADES:          return 0.0
    if s["win_rate"] < MIN_WIN_RATE:      return 0.0
    if s["total_pnl"] <= 0:               return 0.0
    if pf_all < MIN_PROFIT_FACTOR:        return 0.0   # all-time must be profitable
    if s["avg_pnl"] < MIN_AVG_PNL:        return 0.0
    if days_active < MIN_DAYS_ACTIVE:     return 0.0
    if avg_per_day > MAX_TRADES_PER_DAY:  return 0.0
    if days_since_last > RECENCY_DAYS:    return 0.0
    if risk_reward > MAX_RR:              return 0.0
    if pf_all > MAX_PROFIT_FACTOR:        return 0.0   # all-time PF catches true arb
    if pf_all >= 99.0:                    return 0.0   # zero all-time losses = arb/market making
    if s_all["total_pnl"] < MIN_ELITE_PNL: return 0.0  # must have meaningful all-time earnings

    # ── Scoring ───────────────────────────────────────────────────────────────
    wr_score   = win_rate_curve(s["win_rate"])
    pf_score   = profit_factor_score(pf_all)           # score on all-time PF
    cons_score = consistency_score(stats)
    conf       = sample_confidence(s["trades"])
    recency    = 1.0 if label in ("90d", "180d") else 0.92 if label == "365d" else 0.85

    score = (
        wr_score   * 0.45 +
        pf_score   * 0.35 +
        cons_score * 0.20
    ) * 100 * recency * conf

    return round(score, 2)


def run_scorer(top_n=WATCHLIST_SIZE):
    init_db()
    conn = get_connection()
    c = conn.cursor()

    # Skip HFT bots (>10k trades) — they cause extremely slow queries and can't be copy-traded
    MAX_TOTAL_TRADES = 10000
    c.execute("SELECT address FROM traders WHERE total_trades >= ? AND total_trades <= ?",
              (MIN_TRADES, MAX_TOTAL_TRADES))
    addresses = [row[0] for row in c.fetchall()]
    total = len(addresses)
    # Clear log for this run
    try:
        open(LOG_PATH, "w").close()
    except Exception:
        pass
    log(f"Scoring {total:,} traders...")
    log(f"Weights: Win Rate 45% | Profit Factor 35% | Consistency 20%")
    log(f"Filters: {MIN_TRADES}+ trades, {MIN_WIN_RATE*100:.0f}%+ win rate, PF>{MIN_PROFIT_FACTOR}, "
        f"active last {RECENCY_DAYS}d, positive PnL")

    now = datetime.now(timezone.utc).isoformat()
    scored = []
    pf_all_map = {}   # address -> all-time profit factor, used for Rising tier

    for i, address in enumerate(addresses):
        stats = compute_window_stats(c, address)
        days_active, avg_per_day, days_since_last = get_activity_profile(c, address)

        # TP/SL/RR — needed for hard filter before scoring
        c.execute("""
            SELECT
                AVG(CASE WHEN pnl > 0 AND size * entry_price > 0
                    THEN (pnl / (size * entry_price)) * 100 END),
                AVG(CASE WHEN pnl < 0 AND size * entry_price > 0
                    THEN (pnl / (size * entry_price)) * 100 END),
                AVG(size * entry_price)
            FROM trades WHERE address=? AND pnl != 0 AND size > 0 AND entry_price > 0
        """, (address,))
        tp_row = c.fetchone()
        avg_tp_pct     = round(tp_row[0], 2) if tp_row[0] else 0.0
        avg_sl_pct     = round(tp_row[1], 2) if tp_row[1] else 0.0
        avg_trade_size = round(tp_row[2], 2) if tp_row[2] else 0.0
        risk_reward    = round(abs(avg_tp_pct / avg_sl_pct), 2) if avg_sl_pct and avg_sl_pct != 0 else 0.0

        score = compute_score(stats, days_active, avg_per_day, days_since_last, risk_reward)

        s_all = stats["all"]
        cons  = consistency_score(stats)
        win_lbl, s_win = best_window(stats)

        # Save time-window stats
        for label, s in stats.items():
            c.execute("""
                INSERT INTO trader_stats
                (address, window, trades, wins, win_rate, total_pnl, avg_pnl_per_trade, best_coin, last_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(address, window) DO UPDATE SET
                    trades=excluded.trades, wins=excluded.wins, win_rate=excluded.win_rate,
                    total_pnl=excluded.total_pnl, avg_pnl_per_trade=excluded.avg_pnl_per_trade,
                    best_coin=excluded.best_coin, last_updated=excluded.last_updated
            """, (address, label, s["trades"], s["wins"], s["win_rate"],
                  s["total_pnl"], s["avg_pnl"], s["best_coin"], now))

        pf_all_map[address] = s_all["profit_factor"]

        scored.append((
            address, score,
            s_win["win_rate"], s_win["total_pnl"], s_win["trades"],
            s_all["win_rate"], s_all["total_pnl"], s_all["trades"],
            cons, s_win["avg_pnl"], s_win["avg_size_usd"],
            avg_tp_pct, avg_sl_pct, risk_reward, avg_trade_size,
            s_all["profit_factor"],   # all-time PF (consistent with filter logic)
        ))

        if (i + 1) % 500 == 0:
            log(f"  {i+1:,}/{total:,}...")
            conn.commit()

    scored.sort(key=lambda x: x[1], reverse=True)

    for rank, row in enumerate(scored, start=1):
        (address, score, wr, pnl, t, wr_all, pnl_all, t_all, cons,
         avg_pnl, avg_size, avg_tp, avg_sl, rr, trade_size, pf) = row
        c.execute("""
            INSERT INTO trader_scores
            (address, score, rank, win_rate_6mo, pnl_6mo, trades_6mo,
             win_rate_all, pnl_all, trades_all, consistency_score, last_scored,
             avg_tp_pct, avg_sl_pct, risk_reward, avg_trade_size_usd, profit_factor)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(address) DO UPDATE SET
                score=excluded.score, rank=excluded.rank,
                win_rate_6mo=excluded.win_rate_6mo, pnl_6mo=excluded.pnl_6mo,
                trades_6mo=excluded.trades_6mo, win_rate_all=excluded.win_rate_all,
                pnl_all=excluded.pnl_all, trades_all=excluded.trades_all,
                consistency_score=excluded.consistency_score, last_scored=excluded.last_scored,
                avg_tp_pct=excluded.avg_tp_pct, avg_sl_pct=excluded.avg_sl_pct,
                risk_reward=excluded.risk_reward, avg_trade_size_usd=excluded.avg_trade_size_usd,
                profit_factor=excluded.profit_factor
        """, (address, score, rank, wr, pnl, t, wr_all, pnl_all, t_all, cons, now,
              avg_tp, avg_sl, rr, trade_size, pf))

    # ── Proven Elite watchlist ────────────────────────────────────────────────
    elite = [r for r in scored if r[1] > 0][:top_n]
    elite_addresses = {r[0] for r in elite}

    def get_specialist_coin(address, min_wr=0.70, min_trades=15):
        """
        Return the coin this wallet dominates, or None.
        Looks for a single coin with ≥min_wr win rate and ≥min_trades closed fills.
        If the top coin accounts for ≥70% of all their trades it's a true specialist.
        """
        c.execute("""
            SELECT coin,
                   COUNT(*)                                          as n,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END)        as wins,
                   SUM(pnl)                                          as coin_pnl
            FROM trades WHERE address=? AND pnl != 0
            GROUP BY coin ORDER BY n DESC LIMIT 1
        """, (address,))
        row = c.fetchone()
        if not row:
            return None
        primary_coin, n, wins, coin_pnl = row
        if n < min_trades or (coin_pnl or 0) <= 0:
            return None
        coin_wr = wins / n
        if coin_wr < min_wr:
            return None
        # Check concentration — primary coin should be ≥50% of all trades
        c.execute("SELECT COUNT(*) FROM trades WHERE address=? AND pnl != 0", (address,))
        total = (c.fetchone() or (0,))[0]
        if total > 0 and n / total < 0.50:
            return None
        return primary_coin

    # Preserve existing specialists — they're found by discover_specialists.py with different criteria
    c.execute("SELECT address, rank, score, added_at, specialist_coin FROM watchlist WHERE tier='specialist'")
    preserved_specialists = c.fetchall()

    c.execute("DELETE FROM watchlist")
    for rank, row in enumerate(elite, start=1):
        spec_coin = get_specialist_coin(row[0])
        c.execute("INSERT INTO watchlist (address, rank, score, added_at, tier, specialist_coin) VALUES (?, ?, ?, ?, 'elite', ?)",
                  (row[0], rank, row[1], now, spec_coin))

    # ── Rising tier ───────────────────────────────────────────────────────────
    # Traders NOT in Elite who are exceptional in the last 90 days:
    #   70%+ win rate in 90d, 20+ trades in 90d, positive 90d PnL,
    #   all-time PF between 1.0 and 25.0, active last 30 days, not HFT
    rising = []
    for address, score, wr, pnl, t, wr_all, pnl_all, t_all, cons, avg_pnl, avg_size, avg_tp, avg_sl, rr, trade_size, pf in scored:
        if address in elite_addresses:
            continue

        # Pull 90d stats and activity profile from what we already computed
        c.execute("""
            SELECT trades, win_rate, total_pnl, avg_pnl_per_trade
            FROM trader_stats WHERE address=? AND window='90d'
        """, (address,))
        row90 = c.fetchone()
        if not row90:
            continue

        t90, wr90, pnl90, avg90 = row90
        MIN_RISING_TOTAL_PNL = 500.0
        if t90 < 20:             continue   # need meaningful recent sample
        if wr90 < 0.70:          continue   # must be genuinely hot (70%+)
        if pnl90 < MIN_RISING_TOTAL_PNL: continue   # min $500 total 90d PnL (filters dust)
        if (avg90 or 0) < 1.0:   continue   # min $1/trade
        if pf_all_map.get(address, 0) >= 99.0: continue  # zero all-time losses = arb
        if rr > MAX_RR:          continue   # no arb
        if pf_all_map.get(address, 0) < MIN_PROFIT_FACTOR: continue
        if pf_all_map.get(address, 99) > MAX_PROFIT_FACTOR: continue

        # Recency — must have traded in last 30 days
        c.execute("SELECT MAX(open_time) FROM trades WHERE address=? AND pnl!=0", (address,))
        last_row = c.fetchone()
        if not last_row or not last_row[0]:
            continue
        try:
            last_dt = datetime.fromisoformat(last_row[0].replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last_dt).days > 30:
                continue
        except Exception:
            continue

        # Rising score — based on 90d performance, capped at 75 to stay below Elite
        rising_wr_score = win_rate_curve(wr90)
        rising_pf_score = profit_factor_score(pf_all_map.get(address, 1.0))
        rising_score = round((rising_wr_score * 0.55 + rising_pf_score * 0.45) * 75, 2)

        rising.append((address, rising_score, wr90, pnl90, t90, avg90, avg_tp, avg_sl, rr, trade_size))

    rising.sort(key=lambda x: x[1], reverse=True)
    rising = rising[:50]   # cap Rising list at 50

    for rank, row in enumerate(rising, start=1):
        address, rising_score, wr90, pnl90, t90, avg90, avg_tp, avg_sl, rr, trade_size = row
        spec_coin = get_specialist_coin(address)
        c.execute("INSERT INTO watchlist (address, rank, score, added_at, tier, specialist_coin) VALUES (?, ?, ?, ?, 'rising', ?)",
                  (address, rank, rising_score, now, spec_coin))
        # Also write score into trader_scores so dashboard JOIN works correctly
        c.execute("""
            INSERT INTO trader_scores (address, score, rank, win_rate_6mo, pnl_6mo, trades_6mo,
                avg_tp_pct, avg_sl_pct, risk_reward, avg_trade_size_usd, last_scored)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(address) DO UPDATE SET
                score              = excluded.score,
                rank               = excluded.rank,
                win_rate_6mo       = excluded.win_rate_6mo,
                pnl_6mo            = excluded.pnl_6mo,
                trades_6mo         = excluded.trades_6mo,
                avg_tp_pct         = excluded.avg_tp_pct,
                avg_sl_pct         = excluded.avg_sl_pct,
                risk_reward        = excluded.risk_reward,
                avg_trade_size_usd = excluded.avg_trade_size_usd,
                last_scored        = excluded.last_scored
        """, (address, rising_score, rank, wr90, pnl90, t90,
              avg_tp or 0.0, avg_sl or 0.0, rr or 0.0, trade_size or 0.0, now))

    # ── Specialist tier ───────────────────────────────────────────────────────
    # Coin experts: trade ≤3 coins, ≥75% win rate on primary coin, 20+ trades on it
    # These traders have deep edge in one specific coin — highest signal for that coin
    placed_addresses = elite_addresses | {r[0] for r in rising}
    specialists = []

    for address, score, wr, pnl, t, wr_all, pnl_all, t_all, cons, avg_pnl, avg_size, avg_tp, avg_sl, rr, trade_size, pf in scored:
        if address in placed_addresses:
            continue
        if t_all < 30:
            continue
        if pf_all_map.get(address, 0) >= 99.0:
            continue
        if pf_all_map.get(address, 0) > MAX_PROFIT_FACTOR:
            continue

        # Count distinct coins (close fills only)
        c.execute("SELECT COUNT(DISTINCT coin) FROM trades WHERE address=? AND pnl != 0", (address,))
        coin_count = (c.fetchone() or (0,))[0]
        if coin_count > 3 or coin_count == 0:
            continue

        # Win rate on primary coin
        c.execute("""
            SELECT coin, COUNT(*) as n,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(pnl) as total_pnl
            FROM trades WHERE address=? AND pnl != 0
            GROUP BY coin ORDER BY n DESC LIMIT 1
        """, (address,))
        top_row = c.fetchone()
        if not top_row:
            continue
        primary_coin, coin_trades, coin_wins, coin_pnl = top_row
        if coin_trades < 20:
            continue
        coin_wr = coin_wins / coin_trades
        if coin_wr < 0.75 or (coin_pnl or 0) <= 0:
            continue

        # Must be recently active
        c.execute("SELECT MAX(open_time) FROM trades WHERE address=? AND pnl!=0", (address,))
        last_row = c.fetchone()
        if not last_row or not last_row[0]:
            continue
        try:
            last_dt = datetime.fromisoformat(last_row[0].replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last_dt).days > 90:
                continue
        except Exception:
            continue

        # Score: weights coin-specific win rate heavily + volume confidence
        spec_score = round(win_rate_curve(coin_wr) * 65 + min(coin_trades / 200, 1.0) * 15, 2)
        specialists.append((address, spec_score, primary_coin, coin_wr, coin_trades, coin_pnl))

    specialists.sort(key=lambda x: x[1], reverse=True)
    specialists = specialists[:100]

    for rank, row in enumerate(specialists, start=1):
        address, spec_score, primary_coin = row[0], row[1], row[2]
        c.execute("INSERT OR IGNORE INTO watchlist (address, rank, score, added_at, tier, specialist_coin) VALUES (?, ?, ?, ?, 'specialist', ?)",
                  (address, rank, spec_score, now, primary_coin))

    # Restore preserved specialists that weren't found by the in-run scorer pass
    # (discover_specialists.py uses different/looser criteria and runs separately)
    elite_rising_addresses = {r[0] for r in elite} | {r[0] for r in rising} | {r[0] for r in specialists}
    restored = 0
    for address, rank, score, added_at, specialist_coin in preserved_specialists:
        if address not in elite_rising_addresses:
            c.execute("INSERT OR IGNORE INTO watchlist (address, rank, score, added_at, tier, specialist_coin) VALUES (?, ?, ?, ?, 'specialist', ?)",
                      (address, rank, score, added_at, specialist_coin))
            if c.rowcount:
                restored += 1

    conn.commit()
    conn.close()

    total_specialists = len(specialists) + restored
    log(f"\n{'='*95}")
    log(f"PROVEN ELITE: {len(elite)} | RISING: {len(rising)} | SPECIALISTS: {total_specialists} ({len(specialists)} new + {restored} preserved)  (out of {total:,} total)")
    log(f"{'='*95}")
    log(f"\n── PROVEN ELITE ──")
    log(f"{'Rank':<6} {'Score':<7} {'WR%':<8} {'Prof.Factor':<13} {'Avg$/Trade':<13} {'TP%':<8} {'SL%':<8} {'R:R':<7} {'Trades'}")
    log("-" * 95)
    for rank, row in enumerate(elite[:20], start=1):
        (address, score, wr, pnl, t, wr_all, pnl_all, t_all, cons,
         avg_pnl, avg_size, avg_tp, avg_sl, rr, trade_size, pf) = row
        log(f"#{rank:<5} {score:<7.1f} {wr*100:<8.1f} {pf:<13.2f} ${avg_pnl:<12.2f} +{avg_tp:<7.1f} {avg_sl:<8.1f} {rr:<7.2f} {t}")

    if rising:
        log(f"\n── RISING ──")
        log(f"{'Rank':<6} {'Score':<7} {'WR% 90d':<10} {'PnL 90d':<14} {'Avg$/Trade':<13} {'Trades 90d'}")
        log("-" * 70)
        for rank, row in enumerate(rising[:10], start=1):
            address, rising_score, wr90, pnl90, t90, avg90, avg_tp, avg_sl, rr, trade_size = row
            log(f"#{rank:<5} {rising_score:<7.1f} {wr90*100:<10.1f} ${pnl90:<13,.0f} ${avg90:<12.2f} {t90}")


if __name__ == "__main__":
    run_scorer()
