"""
Audit — runs every ~5 minutes inside the autopilot signal loop.

AUTO-FIXES (safe housekeeping):
  1. Trades stuck open past 72h        → close at current price
  2. Wallet balance drift              → recalculate from trade records
  3. Duplicate trades on same signal   → keep first, cancel extras
  4. Expired signals still active      → mark expired

ALERTS (flag only — never silently alter PnL):
  5. Exit price accuracy               → compare vs real candle data
  6. Error rate spike                  → scan autopilot.log for recent errors

Results go to: data/audit.log  +  audit_log table in DB
Dashboard reads the latest row to show a green/yellow/red health badge.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import json
import requests
from datetime import datetime, timezone, timedelta
from db import get_connection
from notifier import alert_audit_red, alert_error_spike

HL_INFO_API   = "https://api.hyperliquid.xyz/info"
AUDIT_LOG     = os.path.join(os.path.dirname(__file__), "..", "data", "audit.log")
AUTOPILOT_LOG = os.path.join(os.path.dirname(__file__), "..", "data", "autopilot.log")

MAX_HOLD_HOURS    = 72
SIGNAL_WINDOW_H   = 8
ERROR_SPIKE_COUNT = 5    # more than this many errors in last 30 min = alert
PRICE_CHECK_LIMIT = 10   # how many recent closed trades to verify prices on
PRICE_TOLERANCE   = 0.02 # 2% tolerance — within this of candle high/low = fine


# ── Helpers ───────────────────────────────────────────────────────────────────

def _log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(AUDIT_LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stdout.isatty():
        print(line, flush=True)


def _get_current_price(coin):
    try:
        resp = requests.post(HL_INFO_API, json={"type": "allMids"}, timeout=5)
        return float(resp.json().get(coin, 0))
    except Exception:
        return 0.0


def _get_candle_range(coin, ts_iso):
    """Return (low, high) of the 1-minute candle containing ts_iso. Returns None on failure."""
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        start_ms = int(dt.timestamp() * 1000) - 60_000
        end_ms   = int(dt.timestamp() * 1000) + 60_000
        resp = requests.post(HL_INFO_API, json={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "1m", "startTime": start_ms, "endTime": end_ms}
        }, timeout=8)
        candles = resp.json()
        if isinstance(candles, list) and candles:
            lows  = [float(c[3]) for c in candles]
            highs = [float(c[2]) for c in candles]
            return min(lows), max(highs)
    except Exception:
        pass
    return None


def _init_audit_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT,
            status TEXT DEFAULT 'green',
            fixes_applied INTEGER DEFAULT 0,
            alerts INTEGER DEFAULT 0,
            summary TEXT
        )
    """)
    conn.commit()


# ── Fix 1: Stuck open trades ──────────────────────────────────────────────────

def fix_stuck_trades(conn):
    """Close any trade that has been open longer than MAX_HOLD_HOURS."""
    c = conn.cursor()
    now = datetime.now(timezone.utc)
    c.execute("SELECT id, coin, direction, entry_price, size_usd, opened_at FROM paper_trades WHERE status='open'")
    rows = c.fetchall()

    fixed = []
    for trade_id, coin, direction, entry_price, size_usd, opened_at_str in rows:
        try:
            opened_at = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
            hold_hours = (now - opened_at).total_seconds() / 3600
            if hold_hours < MAX_HOLD_HOURS:
                continue

            price = _get_current_price(coin)
            if price <= 0:
                continue

            if direction == "B":
                pnl_pct = (price - entry_price) / entry_price
            else:
                pnl_pct = (entry_price - price) / entry_price
            pnl_usd = round(size_usd * pnl_pct, 2)

            c.execute("""
                UPDATE paper_trades
                SET exit_price=?, pnl=?, pnl_pct=?, closed_at=?, status='closed'
                WHERE id=?
            """, (price, pnl_usd, round(pnl_pct * 100, 2), now.isoformat(), trade_id))

            # Credit wallet
            c.execute("""
                UPDATE virtual_wallet SET
                    balance = balance + ? + ?,
                    peak_balance = MAX(peak_balance, balance + ? + ?),
                    last_updated = ?
                WHERE id = 1
            """, (size_usd, pnl_usd, size_usd, pnl_usd, now.isoformat()))
            c.execute("SELECT balance FROM virtual_wallet WHERE id=1")
            new_bal = (c.fetchone() or (0,))[0]
            c.execute("""
                INSERT INTO equity_curve (balance, trade_id, pnl, recorded_at)
                VALUES (?, ?, ?, ?)
            """, (new_bal, trade_id, pnl_usd, now.isoformat()))

            fixed.append(f"trade #{trade_id} {coin} {direction} ({hold_hours:.0f}h open) closed @ ${price:,.4f} PnL=${pnl_usd:+.2f}")
        except Exception as e:
            _log(f"  [!] fix_stuck_trades error on trade #{trade_id}: {e}")

    conn.commit()
    return fixed


# ── Fix 2: Wallet balance reconciliation ─────────────────────────────────────

def fix_wallet_balance(conn):
    """
    Reconcile wallet balance against trade records.
    Only corrects small drifts (< starting_balance) — large discrepancies
    mean pre-wallet trades are in the count and should not be auto-corrected.
    """
    c = conn.cursor()
    c.execute("SELECT balance, starting_balance, last_updated FROM virtual_wallet WHERE id=1")
    row = c.fetchone()
    if not row:
        return []
    actual_bal, starting, last_updated = row[0], row[1], row[2]

    # Only count trades opened AFTER the wallet was last updated (post-integration)
    # Use the equity_curve as source of truth for balance snapshots
    c.execute("SELECT balance, recorded_at FROM equity_curve ORDER BY id DESC LIMIT 1")
    eq_row = c.fetchone()

    if eq_row:
        # Most recent equity snapshot + open trades since then = expected balance
        last_snap_bal, last_snap_time = eq_row
        c.execute("""
            SELECT COALESCE(SUM(size_usd), 0) FROM paper_trades
            WHERE status='open' AND opened_at > ?
        """, (last_snap_time,))
        deployed_since = c.fetchone()[0]
        expected = last_snap_bal - deployed_since
    else:
        # No equity history yet — use starting balance minus all post-integration open trades
        # Only run if total deployed is within a plausible range of starting balance
        c.execute("SELECT COALESCE(SUM(size_usd), 0) FROM paper_trades WHERE status='open'")
        deployed = c.fetchone()[0]
        c.execute("SELECT COALESCE(SUM(pnl), 0) FROM paper_trades WHERE status='closed'")
        realized_pnl = c.fetchone()[0]
        expected = starting - deployed + realized_pnl

        # If expected is negative or the drift exceeds starting_balance,
        # this is a pre-wallet data mismatch — don't touch it
        if expected < 0 or abs(actual_bal - expected) > starting:
            return []

    drift = abs(actual_bal - expected)
    if drift < 0.10:
        return []

    now = datetime.now(timezone.utc).isoformat()
    c.execute("UPDATE virtual_wallet SET balance=?, last_updated=? WHERE id=1", (round(expected, 2), now))
    conn.commit()
    return [f"wallet balance corrected: was ${actual_bal:.2f}, should be ${expected:.2f} (drift=${drift:.2f}) — recalculated from trade records"]


# ── Fix 3: Duplicate trades on same signal ────────────────────────────────────

def fix_duplicate_trades(conn):
    """If 2+ open trades share the same signal_id, keep the earliest, cancel the rest."""
    c = conn.cursor()
    c.execute("""
        SELECT signal_id, COUNT(*) as n
        FROM paper_trades
        WHERE status='open' AND signal_id IS NOT NULL
        GROUP BY signal_id HAVING n > 1
    """)
    dupes = c.fetchall()

    fixed = []
    now = datetime.now(timezone.utc).isoformat()
    for signal_id, count in dupes:
        c.execute("""
            SELECT id, coin, direction FROM paper_trades
            WHERE status='open' AND signal_id=?
            ORDER BY opened_at ASC
        """, (signal_id,))
        trades = c.fetchall()
        # Keep first, cancel the rest
        for trade_id, coin, direction in trades[1:]:
            c.execute("""
                UPDATE paper_trades SET status='skipped', skip_reason='audit: duplicate signal trade'
                WHERE id=?
            """, (trade_id,))
            # Refund the size back to wallet
            c.execute("SELECT size_usd FROM paper_trades WHERE id=?", (trade_id,))
            size_row = c.fetchone()
            if size_row:
                c.execute("""
                    UPDATE virtual_wallet SET balance = balance + ?, last_updated=? WHERE id=1
                """, (size_row[0], now))
            fixed.append(f"trade #{trade_id} {coin} {direction} cancelled — duplicate of signal #{signal_id}")

    conn.commit()
    return fixed


# ── Fix 4: Expired signals still active ──────────────────────────────────────

def fix_expired_signals(conn):
    """Mark signals older than SIGNAL_WINDOW_H hours as expired if still active/watch."""
    c = conn.cursor()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=SIGNAL_WINDOW_H)).isoformat()
    c.execute("""
        SELECT id, coin, direction, status, detected_at FROM signals
        WHERE status IN ('active', 'watch') AND detected_at < ?
    """, (cutoff,))
    rows = c.fetchall()

    fixed = []
    for sig_id, coin, direction, status, detected_at in rows:
        c.execute("UPDATE signals SET status='expired' WHERE id=?", (sig_id,))
        fixed.append(f"signal #{sig_id} {coin} {direction} ({status}) expired — detected {detected_at[:16]}")

    conn.commit()
    return fixed


# ── Alert 5: Exit price accuracy ─────────────────────────────────────────────

def check_price_accuracy(conn):
    """
    For the last N closed trades, verify exit_price falls within the candle
    high/low at close_time. Flags any that are suspiciously outside real prices.
    """
    c = conn.cursor()
    c.execute("""
        SELECT id, coin, direction, exit_price, closed_at, pnl
        FROM paper_trades
        WHERE status='closed' AND exit_price IS NOT NULL AND closed_at IS NOT NULL
        ORDER BY closed_at DESC LIMIT ?
    """, (PRICE_CHECK_LIMIT,))
    rows = c.fetchall()

    alerts = []
    for trade_id, coin, direction, exit_price, closed_at, pnl in rows:
        candle = _get_candle_range(coin, closed_at)
        if not candle:
            continue
        low, high = candle
        # Allow PRICE_TOLERANCE% outside the candle range (slippage buffer)
        if exit_price < low * (1 - PRICE_TOLERANCE) or exit_price > high * (1 + PRICE_TOLERANCE):
            alerts.append(
                f"PRICE ACCURACY — trade #{trade_id} {coin}: exit=${exit_price:.4f} "
                f"but candle range was ${low:.4f}–${high:.4f} at {closed_at[:16]}. "
                f"PnL recorded=${pnl:+.2f}. Review close_paper_trades logic."
            )

    return alerts


# ── Alert 6: Error rate spike ─────────────────────────────────────────────────

def check_error_rate():
    """Count errors in autopilot.log in the last 15 minutes."""
    alerts = []
    try:
        # Only look at the last 15 minutes — avoids stale pre-fix errors triggering alerts
        cutoff = datetime.now() - timedelta(minutes=15)
        error_count = 0
        recent_errors = []
        with open(AUTOPILOT_LOG, "r") as f:
            for line in f:
                try:
                    ts_str = line[1:20]
                    ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                    if ts >= cutoff and ("loop error" in line.lower()):
                        error_count += 1
                        recent_errors.append(line.strip())
                except Exception:
                    continue

        if error_count >= ERROR_SPIKE_COUNT:
            alerts.append(
                f"ERROR SPIKE — {error_count} loop errors in last 15 min. "
                f"Latest: {recent_errors[-1] if recent_errors else 'see audit.log'}"
            )
    except Exception as e:
        alerts.append(f"ERROR RATE CHECK failed: {e}")
    return alerts


# ── Alert 7: Chart signal performance ────────────────────────────────────────

CHART_ALERT_MIN_SIGNALS = 30     # need at least this many resolved signals
CHART_ALERT_WR_THRESHOLD = 0.32  # below this 1h win rate → alert (thresholds may need raising)
CHART_WIN_PCT = 0.5              # % move in signal direction counts as a win
CHART_SILENT_HOURS = 12          # only alert if scanner hasn't fired in this many hours

def check_chart_signal_performance(conn):
    """
    Alert if recent chart_signals have a very low 1h win rate.
    Indicates scan thresholds may be too loose or market regime has shifted.
    """
    c = conn.cursor()
    alerts = []

    for scan_type in ("fast", "full"):
        c.execute("""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN outcome_1h >= ? THEN 1 ELSE 0 END) as wins
            FROM chart_signals
            WHERE scan_type=? AND outcome_1h IS NOT NULL
              AND triggered_at > datetime('now', '-7 days')
        """, (CHART_WIN_PCT, scan_type))
        row = c.fetchone()
        if not row or not row[0] or row[0] < CHART_ALERT_MIN_SIGNALS:
            continue
        total, wins = row
        wr = (wins or 0) / total
        if wr < CHART_ALERT_WR_THRESHOLD:
            alerts.append(
                f"CHART SIGNALS ({scan_type.upper()}) — {wr*100:.0f}% 1h win rate over {total} signals "
                f"(last 7d). Thresholds too loose or regime shifted. Learner will auto-adjust."
            )

    # Also flag if chart_scanner.py hasn't written a signal in 6+ hours
    c.execute("""
        SELECT MAX(triggered_at) FROM chart_signals
        WHERE triggered_at > datetime('now', '-24 hours')
    """)
    row = c.fetchone()
    last_signal = row[0] if row else None
    if last_signal:
        try:
            fired = datetime.fromisoformat(last_signal.replace("Z", "+00:00"))
            hours_ago = (datetime.now(timezone.utc) - fired).total_seconds() / 3600
            if hours_ago > CHART_SILENT_HOURS:
                alerts.append(
                    f"CHART SCANNER SILENT — no chart signals in {hours_ago:.0f}h. "
                    f"chart_scanner.py may be down. Check data/chart_scanner.log."
                )
        except Exception:
            pass
    else:
        alerts.append(
            "CHART SCANNER SILENT — no chart signals in last 24h. "
            "chart_scanner.py may not be running. Check watchdog.sh."
        )

    return alerts


# ── Main audit runner ─────────────────────────────────────────────────────────

def run_audit(conn):
    """
    Run all checks. Auto-applies safe fixes. Returns (status, fixes, alerts).
    status = 'green' | 'yellow' | 'red'
    """
    _init_audit_table(conn)
    _log("── Audit running ──────────────────────────────────────────")

    all_fixes  = []
    all_alerts = []

    # Auto-fixes
    for label, fn in [
        ("Stuck trades",        lambda: fix_stuck_trades(conn)),
        ("Wallet balance",      lambda: fix_wallet_balance(conn)),
        ("Duplicate trades",    lambda: fix_duplicate_trades(conn)),
        ("Expired signals",     lambda: fix_expired_signals(conn)),
    ]:
        try:
            results = fn()
            for msg in results:
                _log(f"  [FIXED] {msg}")
                all_fixes.append(msg)
        except Exception as e:
            _log(f"  [!] {label} fix error: {e}")

    # Alerts only
    for label, fn in [
        ("Price accuracy",        check_price_accuracy),
        ("Error rate",            check_error_rate),
        ("Chart signal perf",     check_chart_signal_performance),
    ]:
        try:
            args = [conn] if label in ("Price accuracy", "Chart signal perf") else []
            results = fn(*args)
            for msg in results:
                _log(f"  [ALERT] {msg}")
                all_alerts.append(msg)
        except Exception as e:
            _log(f"  [!] {label} check error: {e}")

    # Determine overall status
    if all_alerts:
        status = "red"
    elif all_fixes:
        status = "yellow"
    else:
        status = "green"

    summary_parts = []
    if all_fixes:
        summary_parts.append(f"{len(all_fixes)} fix(es) applied")
    if all_alerts:
        summary_parts.append(f"{len(all_alerts)} alert(s) need attention")
    if not summary_parts:
        summary_parts.append("all checks passed")

    summary = " | ".join(summary_parts)
    _log(f"  Status: {status.upper()} — {summary}")
    _log("───────────────────────────────────────────────────────────")

    # Send email alerts for anything that needs human attention
    if all_alerts:
        error_alerts = [a for a in all_alerts if "ERROR SPIKE" in a]
        other_alerts = [a for a in all_alerts if "ERROR SPIKE" not in a]
        if error_alerts:
            alert_error_spike(ERROR_SPIKE_COUNT, error_alerts[0])
        if other_alerts:
            alert_audit_red(other_alerts)

    # Persist result
    now = datetime.now(timezone.utc).isoformat()
    alert_detail = " | ".join(all_alerts) if all_alerts else None
    fix_detail   = " | ".join(all_fixes)  if all_fixes  else None
    full_summary = summary
    if alert_detail:
        full_summary += " || ALERTS: " + alert_detail
    if fix_detail:
        full_summary += " || FIXES: " + fix_detail

    conn.execute("""
        INSERT INTO audit_log (run_at, status, fixes_applied, alerts, summary)
        VALUES (?, ?, ?, ?, ?)
    """, (now, status, len(all_fixes), len(all_alerts), full_summary))
    conn.commit()

    return status, all_fixes, all_alerts


if __name__ == "__main__":
    from db import init_db
    init_db()
    conn = get_connection()
    status, fixes, alerts = run_audit(conn)
    conn.close()
    print(f"\nAudit complete: {status.upper()}")
    if fixes:
        print(f"  Fixed {len(fixes)} issue(s)")
    if alerts:
        print(f"  {len(alerts)} alert(s) need your attention — check data/audit.log")
