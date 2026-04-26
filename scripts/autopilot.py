"""
Autopilot — dual-speed paper trading loop.

EXIT loop  — every 5 seconds: checks all open trades for TP/SL/wallet closes.
             Exits need to be near-instant to protect profits.

SIGNAL loop — every 30 seconds: scans for new signals, opens new trades,
              updates pattern stats.

Run: python3 autopilot.py
Stop: Ctrl+C
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import time
import threading
import atexit
from datetime import datetime, timezone

from db import get_connection, init_db
from signals import detect_signals
from paper_trader import (
    open_paper_trades,
    open_watch_paper_trades,
    open_chart_trades,
    close_paper_trades,
    update_pattern_stats,
)
from audit import run_audit
from notifier import alert_low_balance, alert_zero_balance
from learner import run_learner
from macro_calendar import is_safe_to_trade, next_event

EXIT_INTERVAL   = 5    # seconds between exit checks
SIGNAL_INTERVAL = 30   # seconds between signal scans
LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "autopilot.log")
PID_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "autopilot.pid")

_stop_event = threading.Event()
# Serialize all DB writes — prevents "database is locked" when both threads write simultaneously
_db_lock = threading.Lock()


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    # Only print to stdout when running in an interactive terminal
    if sys.stdout.isatty():
        print(line, flush=True)


def _acquire_pid_lock():
    """Write PID file. Exit if another instance is already running."""
    if os.path.exists(PID_PATH):
        try:
            with open(PID_PATH) as f:
                old_pid = int(f.read().strip())
            # Check if that process is actually alive
            os.kill(old_pid, 0)
            print(f"Autopilot already running as PID {old_pid}. Exiting.")
            sys.exit(1)
        except (ProcessLookupError, ValueError):
            pass  # stale PID file — safe to overwrite

    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    atexit.register(_release_pid_lock)


def _release_pid_lock():
    try:
        os.remove(PID_PATH)
    except Exception:
        pass


# ── Exit loop — runs every 5 seconds ─────────────────────────────────────────

def exit_loop():
    while not _stop_event.is_set():
        try:
            with _db_lock:
                conn = get_connection()
                closed = close_paper_trades(conn)
                conn.close()
            if closed:
                log(f"EXIT — closed {closed} trade(s)")
        except Exception as e:
            log(f"EXIT loop error: {e}")
        _stop_event.wait(EXIT_INTERVAL)


# ── Signal loop — runs every 30 seconds ──────────────────────────────────────

def signal_loop():
    cycle = 1
    while not _stop_event.is_set():
        try:
            with _db_lock:
                conn = get_connection()
                new_signals = detect_signals(conn)

                # Macro safe mode — pause new entries around major economic events
                safe_to_trade, macro_reason = is_safe_to_trade()
                if not safe_to_trade:
                    log(f"MACRO SAFE MODE — {macro_reason}")
                    watch_opened = 0
                    opened       = 0
                    chart_opened = 0
                else:
                    watch_opened = open_watch_paper_trades(conn)
                    opened       = open_paper_trades(conn)
                    chart_opened = open_chart_trades(conn)
                if cycle % 20 == 0:
                    update_pattern_stats(conn)
                # Learner every 25 cycles (~12 min)
                if cycle % 25 == 0:
                    updated = run_learner(conn)
                    if updated:
                        log(f"LEARNER cycle {cycle} — updated {updated} pattern(s)")
                # Audit every 10 cycles (~5 min)
                audit_status  = None
                if cycle % 10 == 0:
                    audit_status, fixes, alerts = run_audit(conn)
                conn.close()

            if any([new_signals, watch_opened, opened, chart_opened]):
                log(f"SIGNAL cycle {cycle} — new:{len(new_signals)} "
                    f"watch:{watch_opened} opened:{opened} chart:{chart_opened}")
            elif cycle % 20 == 0:
                log(f"SIGNAL cycle {cycle} — quiet, monitoring...")
            if audit_status:
                if audit_status == "green":
                    log(f"AUDIT cycle {cycle} — all checks passed")
                elif audit_status == "yellow":
                    log(f"AUDIT cycle {cycle} — {len(fixes)} fix(es) applied: {' | '.join(fixes)}")
                else:
                    log(f"AUDIT cycle {cycle} — RED: {len(alerts)} alert(s) need attention — check data/audit.log")

            # Balance alerts — check every signal cycle
            with _db_lock:
                _conn = get_connection()
                _bal = _conn.execute("SELECT balance FROM virtual_wallet WHERE id=1").fetchone()
                _conn.close()
            if _bal:
                _balance = _bal[0]
                if _balance <= 0:
                    alert_zero_balance(_balance)
                elif _balance < 50:
                    alert_low_balance(_balance)

        except Exception as e:
            log(f"SIGNAL loop error: {e}")

        cycle += 1
        _stop_event.wait(SIGNAL_INTERVAL)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    _acquire_pid_lock()
    init_db()
    log("=" * 60)
    log(f"Autopilot started (PID {os.getpid()}) — exits every {EXIT_INTERVAL}s | signals every {SIGNAL_INTERVAL}s")
    ev_name, ev_date, ev_days = next_event()
    if ev_name:
        log(f"Next macro event: {ev_name} on {ev_date} ({ev_days} day(s) away)")
    safe_to_trade, macro_reason = is_safe_to_trade()
    if not safe_to_trade:
        log(f"⚠ Starting in MACRO SAFE MODE — {macro_reason}")
    log("Press Ctrl+C to stop")
    log("=" * 60)

    exit_thread   = threading.Thread(target=exit_loop,   daemon=True)
    signal_thread = threading.Thread(target=signal_loop, daemon=True)

    exit_thread.start()
    signal_thread.start()

    try:
        while not _stop_event.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        log("Autopilot stopping...")
        _stop_event.set()

    exit_thread.join(timeout=10)
    signal_thread.join(timeout=10)
    log("Autopilot stopped.")


if __name__ == "__main__":
    main()
