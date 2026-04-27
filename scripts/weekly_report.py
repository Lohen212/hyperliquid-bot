"""
Weekly Bot Scorecard
====================
Run any time to get a clear picture of how the bot is performing.

Usage:
    python3 scripts/weekly_report.py
    python3 scripts/weekly_report.py --days 14   # look back 14 days instead of 7

Prints:
  - Wallet health
  - Win rate + avg win vs avg loss (the key ratio)
  - Signal type breakdown
  - Best / worst coins this week
  - Open positions with live unrealised P&L
  - Red flag alerts
"""

import sys, os, argparse
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import get_connection
from datetime import datetime, timezone, timedelta

try:
    import requests
    _REQUESTS_OK = True
except ImportError:
    _REQUESTS_OK = False

# ── Helpers ───────────────────────────────────────────────────────────────────

def pct(n, d):
    return (n / d * 100) if d else 0.0

def ratio_str(avg_win, avg_loss):
    """Returns e.g. '2.3 : 1'  or  '0.4 : 1 ⚠️'"""
    if avg_loss == 0:
        return "∞ : 1 ✅"
    r = avg_win / avg_loss
    flag = "✅" if r >= 1.2 else ("⚠️" if r >= 0.8 else "🚨")
    return f"{r:.2f} : 1  {flag}"

def bar(value, max_val, width=20, fill="█", empty="░"):
    filled = int(round(value / max_val * width)) if max_val else 0
    filled = max(0, min(width, filled))
    return fill * filled + empty * (width - filled)

def live_prices(coins):
    """Fetch all mid prices in one call. Returns dict {coin: price}."""
    if not _REQUESTS_OK:
        return {}
    try:
        resp = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "allMids"}, timeout=6
        )
        mids = resp.json()
        return {c: float(mids[c]) for c in coins if c in mids}
    except Exception:
        return {}

def signal_type(tags):
    if not tags:
        return "other"
    if "signal_type:hybrid" in tags:
        return "hybrid"
    if "signal_type:chart_only" in tags:
        return "chart"
    if "signal_type:wallet" in tags:
        return "wallet"
    if "strength:WATCH" in tags or "conviction_tier:watch" in tags:
        return "watch"
    return "other"


# ── Main report ───────────────────────────────────────────────────────────────

def run_report(days=7):
    conn = get_connection()
    c    = conn.cursor()

    now       = datetime.now(timezone.utc)
    week_ago  = (now - timedelta(days=days)).isoformat()
    prev_start = (now - timedelta(days=days * 2)).isoformat()

    WIDTH = 60
    DIV   = "─" * WIDTH

    print(f"\n{'═' * WIDTH}")
    print(f"  📊  WEEKLY BOT SCORECARD  —  {now.strftime('%a %d %b %Y  %H:%M UTC')}")
    print(f"{'═' * WIDTH}")

    # ── Wallet ────────────────────────────────────────────────────────────────
    c.execute("""
        SELECT balance, starting_balance, peak_balance
        FROM virtual_wallet ORDER BY id DESC LIMIT 1
    """)
    row = c.fetchone()
    bal, start_bal, peak_bal = row if row else (0, 500, 500)

    total_pnl     = bal - start_bal
    total_pnl_pct = pct(total_pnl, start_bal)
    drawdown      = pct(peak_bal - bal, peak_bal)

    print(f"\n  💰  WALLET")
    print(f"  {DIV}")
    print(f"  Balance       ${bal:>10,.2f}")
    print(f"  Started       ${start_bal:>10,.2f}")
    print(f"  Total P&L     ${total_pnl:>+10,.2f}  ({total_pnl_pct:+.1f}%)")
    print(f"  Peak balance  ${peak_bal:>10,.2f}")
    if drawdown > 0:
        flag = "🚨" if drawdown > 30 else ("⚠️" if drawdown > 15 else "")
        print(f"  Drawdown      {drawdown:>9.1f}%  {flag}")

    # ── This week's scorecard ─────────────────────────────────────────────────
    c.execute("""
        SELECT COUNT(*),
               SUM(pnl),
               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END),
               AVG(CASE WHEN pnl > 0 THEN pnl END),
               AVG(CASE WHEN pnl < 0 THEN ABS(pnl) END),
               MIN(pnl),
               MAX(pnl)
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND closed_at >= ?
    """, (week_ago,))
    r = c.fetchone()
    t_cnt, t_pnl, t_wins, avg_w, avg_l, worst, best = r
    t_cnt  = t_cnt  or 0
    t_pnl  = t_pnl  or 0.0
    t_wins = t_wins or 0
    avg_w  = avg_w  or 0.0
    avg_l  = avg_l  or 0.0
    wr     = pct(t_wins, t_cnt)

    # Previous period for comparison
    c.execute("""
        SELECT COUNT(*), SUM(pnl), SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END)
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL
          AND closed_at >= ? AND closed_at < ?
    """, (prev_start, week_ago))
    pr = c.fetchone()
    prev_cnt, prev_pnl, prev_wins = pr if pr else (0, 0, 0)
    prev_cnt  = prev_cnt  or 0
    prev_pnl  = prev_pnl  or 0.0
    prev_wins = prev_wins or 0
    prev_wr   = pct(prev_wins, prev_cnt)

    wr_arrow  = "↑" if wr > prev_wr  else ("↓" if wr < prev_wr  else "→")
    pnl_arrow = "↑" if t_pnl > prev_pnl else ("↓" if t_pnl < prev_pnl else "→")

    print(f"\n  📈  THIS WEEK  (last {days} days)")
    print(f"  {DIV}")
    print(f"  Trades        {t_cnt:>4}  (prev period: {prev_cnt})")
    print(f"  Win rate      {wr:>5.1f}%  {wr_arrow}  (prev: {prev_wr:.1f}%)")
    print(f"  Net P&L       ${t_pnl:>+9,.2f}  {pnl_arrow}  (prev: ${prev_pnl:+,.2f})")
    print(f"  Avg win       ${avg_w:>9,.2f}")
    print(f"  Avg loss      ${avg_l:>9,.2f}")
    print(f"  Win/Loss ratio  {ratio_str(avg_w, avg_l)}")
    if best is not None:
        print(f"  Best trade    ${best:>+9,.2f}")
    if worst is not None:
        flag = "  🚨" if abs(worst) > 30 else ""
        print(f"  Worst trade   ${worst:>+9,.2f}{flag}")

    # Win rate bar
    print(f"\n  Win rate  [{bar(wr, 100)}]  {wr:.1f}%")
    print(f"  Target    [{bar(55, 100)}]  55.0%")

    # ── Signal type breakdown ─────────────────────────────────────────────────
    c.execute("""
        SELECT tags, conviction_tier, COUNT(*), SUM(pnl),
               SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END)
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND closed_at >= ?
        GROUP BY
            CASE WHEN tags LIKE '%signal_type:hybrid%'    THEN 'hybrid'
                 WHEN tags LIKE '%signal_type:chart_only%' THEN 'chart'
                 WHEN tags LIKE '%signal_type:wallet%'     THEN 'wallet'
                 WHEN tags LIKE '%strength:WATCH%'         THEN 'watch'
                 ELSE 'other' END
        ORDER BY SUM(pnl) DESC
    """, (week_ago,))

    # Re-query grouped cleanly
    c.execute("""
        SELECT
            CASE WHEN tags LIKE '%signal_type:hybrid%'     THEN 'hybrid'
                 WHEN tags LIKE '%signal_type:chart_only%' THEN 'chart'
                 WHEN tags LIKE '%signal_type:wallet%'     THEN 'wallet'
                 WHEN tags LIKE '%strength:WATCH%'         THEN 'watch'
                 ELSE 'other' END AS stype,
            COUNT(*),
            SUM(pnl),
            SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END)
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND closed_at >= ?
        GROUP BY stype
        ORDER BY SUM(pnl) DESC
    """, (week_ago,))
    rows = c.fetchall()

    if rows:
        print(f"\n  🔍  SIGNAL TYPE BREAKDOWN")
        print(f"  {DIV}")
        print(f"  {'Type':<10} {'Trades':>6}  {'WR':>6}  {'P&L':>10}")
        print(f"  {'────':<10} {'──────':>6}  {'──':>6}  {'───':>10}")
        for stype, cnt, spnl, swins in rows:
            swr  = pct(swins, cnt)
            icon = "✅" if (spnl or 0) > 0 else "🔴"
            print(f"  {stype:<10} {cnt:>6}  {swr:>5.1f}%  ${(spnl or 0):>+9,.2f}  {icon}")

    # ── Top coins ─────────────────────────────────────────────────────────────
    c.execute("""
        SELECT coin, COUNT(*) as trades,
               SUM(pnl) as total_pnl,
               SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) as wins
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND closed_at >= ?
        GROUP BY coin
        HAVING COUNT(*) >= 2
        ORDER BY SUM(pnl) DESC
        LIMIT 5
    """, (week_ago,))
    best_coins = c.fetchall()

    c.execute("""
        SELECT coin, COUNT(*) as trades,
               SUM(pnl) as total_pnl,
               SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) as wins
        FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL AND closed_at >= ?
        GROUP BY coin
        HAVING COUNT(*) >= 2
        ORDER BY SUM(pnl) ASC
        LIMIT 5
    """, (week_ago,))
    worst_coins = c.fetchall()

    if best_coins:
        print(f"\n  🏆  BEST COINS THIS WEEK  (≥2 trades)")
        print(f"  {DIV}")
        for coin, cnt, cpnl, cwins in best_coins:
            cwr = pct(cwins, cnt)
            print(f"  {coin:<12} {cnt:>2} trades  {cwr:>5.1f}% WR  ${(cpnl or 0):>+8,.2f}")

    if worst_coins:
        print(f"\n  💀  WORST COINS THIS WEEK  (≥2 trades)")
        print(f"  {DIV}")
        for coin, cnt, cpnl, cwins in worst_coins:
            cwr = pct(cwins, cnt)
            flag = "  🚨" if abs(cpnl or 0) > 30 else ""
            print(f"  {coin:<12} {cnt:>2} trades  {cwr:>5.1f}% WR  ${(cpnl or 0):>+8,.2f}{flag}")

    # ── Open positions ────────────────────────────────────────────────────────
    c.execute("""
        SELECT id, coin, direction, entry_price, size_usd, opened_at, conviction_tier
        FROM paper_trades WHERE status='open'
        ORDER BY opened_at DESC
    """)
    opens = c.fetchall()

    if opens:
        coins_needed = [row[1] for row in opens]
        prices = live_prices(coins_needed)

        print(f"\n  📂  OPEN POSITIONS ({len(opens)})")
        print(f"  {DIV}")
        total_unreal = 0.0
        for tid, coin, d, ep, sz, oa, tier in opens:
            ep_f  = float(ep)
            sz_f  = float(sz)
            px    = prices.get(coin, 0)
            age_h = (now - datetime.fromisoformat(oa.replace("Z", "+00:00"))).total_seconds() / 3600
            if px > 0:
                unreal = ((px - ep_f) / ep_f * sz_f) if d == "A" else ((ep_f - px) / ep_f * sz_f)
                total_unreal += unreal
                unreal_str = f"${unreal:+.2f}"
                flag = "🔴" if unreal < -10 else ("🟡" if unreal < 0 else "🟢")
            else:
                unreal_str = "n/a"
                flag = ""
            dir_str = "LONG" if d == "A" else "SHORT"
            print(f"  {coin:<10} {dir_str:<6} ${sz_f:>5.0f}  {age_h:>4.0f}h  unreal {unreal_str:>8}  {flag}")
        print(f"  {'':10} {'':6} {'':5}  {'':>4}   Total  ${total_unreal:>+8.2f}")

    # ── Red flag alerts ───────────────────────────────────────────────────────
    flags = []

    # Single trade losing > $30
    c.execute("""
        SELECT coin, direction, pnl, closed_at FROM paper_trades
        WHERE status='closed' AND pnl < -30 AND closed_at >= ?
        ORDER BY pnl ASC
    """, (week_ago,))
    big_losers = c.fetchall()
    for coin, d, pnl_v, ca in big_losers:
        flags.append(f"🚨 Large loss: {coin} {'LONG' if d=='A' else 'SHORT'} ${pnl_v:+.2f}  — ATR sizing should prevent these now")

    # Consecutive losses (last 5 trades)
    c.execute("""
        SELECT pnl FROM paper_trades
        WHERE status='closed' AND pnl IS NOT NULL
        ORDER BY closed_at DESC LIMIT 8
    """)
    recent_pnls = [r[0] for r in c.fetchall()]
    consec = 0
    for p in recent_pnls:
        if p < 0:
            consec += 1
        else:
            break
    if consec >= 4:
        flags.append(f"⚠️  {consec} consecutive losses — check if market regime changed")

    # Win rate below 45% this week
    if t_cnt >= 10 and wr < 45:
        flags.append(f"⚠️  Win rate {wr:.1f}% this week — below healthy threshold (45%)")

    # Balance critically low
    if bal < 80:
        flags.append(f"🚨 Balance ${bal:.2f} — consider topping up or pausing new trades")

    # Any open trade > 48h without hitting TP/SL
    for tid, coin, d, ep, sz, oa, tier in opens:
        age_h = (now - datetime.fromisoformat(oa.replace("Z", "+00:00"))).total_seconds() / 3600
        if age_h > 48:
            flags.append(f"⚠️  {coin} {'LONG' if d=='A' else 'SHORT'} has been open {age_h:.0f}h — may be stuck")

    print(f"\n  {'🔔  ALERTS' if flags else '✅  NO RED FLAGS'}")
    print(f"  {DIV}")
    if flags:
        for f in flags:
            print(f"  {f}")
    else:
        print(f"  Everything looks healthy. Let it run.")

    # ── Phase progress ────────────────────────────────────────────────────────
    c.execute("SELECT COUNT(*) FROM paper_trades WHERE status='closed' AND pnl IS NOT NULL")
    total_closed = c.fetchone()[0] or 0
    phase2_target = 250
    phase2_pct    = min(100, pct(total_closed, phase2_target))

    print(f"\n  🗺️   PHASE PROGRESS")
    print(f"  {DIV}")
    print(f"  Phase 1 — Regime, CVD, ATR sizing      ✅ LIVE")
    print(f"  Phase 2 — ML signal model (XGBoost)    ⏳ [{bar(phase2_pct, 100, 16)}] {total_closed}/{phase2_target} trades")
    print(f"  Phase 3 — Liquidation heatmaps, OB     ⏳ After Phase 2")

    if total_closed >= phase2_target:
        print(f"\n  ✅  You have enough data to start Phase 2! Ask to begin training.")
    else:
        remaining = phase2_target - total_closed
        est_days  = remaining / max(t_cnt / days, 1) if t_cnt else "?"
        if isinstance(est_days, float):
            print(f"\n  ~{remaining} more closed trades needed for Phase 2  (~{est_days:.0f} days at current pace)")

    print(f"\n{'═' * WIDTH}\n")
    conn.close()


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Weekly bot scorecard")
    parser.add_argument("--days", type=int, default=7,
                        help="Look-back window in days (default: 7)")
    args = parser.parse_args()
    run_report(days=args.days)
