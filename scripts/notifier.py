"""
Notifier — sends email alerts for critical bot events.

Triggered by:
  - Wallet balance critically low (< $50)
  - Wallet balance hits zero
  - Audit status goes RED
  - Error spike detected

To change where alerts go: edit ALERT_TO in config.py
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import smtplib
import socket
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config import ALERT_FROM, ALERT_PASSWORD, ALERT_TO

SMTP_HOST    = "smtp.gmail.com"
SMTP_PORT    = 587
SMTP_TIMEOUT = 10   # seconds — prevents indefinite hang on DNS failure

# Don't spam — minimum minutes between same alert type
COOLDOWN_MINUTES = 60   # 1 hour between same alert type, persisted across restarts
_COOLDOWN_FILE = os.path.join(os.path.dirname(__file__), "..", "data", ".alert_cooldowns.json")
_last_sent = {}  # in-memory cache; file is source of truth

# Track consecutive DNS failures — only log the first one per session to avoid log spam
_dns_failures = 0


def _load_cooldowns():
    """Load persisted cooldown timestamps from disk."""
    global _last_sent
    try:
        with open(_COOLDOWN_FILE, "r") as f:
            raw = __import__("json").load(f)
        _last_sent = {k: datetime.fromisoformat(v) for k, v in raw.items()}
    except Exception:
        _last_sent = {}


def _save_cooldowns():
    """Persist cooldown timestamps to disk so they survive restarts."""
    try:
        with open(_COOLDOWN_FILE, "w") as f:
            __import__("json").dump(
                {k: v.isoformat() for k, v in _last_sent.items()}, f
            )
    except Exception:
        pass


# Load on import
_load_cooldowns()


def _cooldown_ok(alert_type):
    from datetime import timedelta
    now = datetime.now()
    last = _last_sent.get(alert_type)
    if last and (now - last).total_seconds() < COOLDOWN_MINUTES * 60:
        return False
    _last_sent[alert_type] = now
    _save_cooldowns()
    return True


def _can_reach_smtp():
    """
    Quick DNS pre-flight check — resolves smtp.gmail.com before we try SMTP.
    Returns False immediately if DNS fails instead of hanging.
    Suppresses repeated log spam: only logs the first failure and every 10th after.
    """
    global _dns_failures
    try:
        socket.getaddrinfo(SMTP_HOST, SMTP_PORT, socket.AF_INET,
                           socket.SOCK_STREAM, socket.IPPROTO_TCP)
        if _dns_failures > 0:
            print(f"[Notifier] DNS resolved — connectivity restored after {_dns_failures} failure(s)", flush=True)
            _dns_failures = 0
        return True
    except OSError:
        _dns_failures += 1
        if _dns_failures == 1 or _dns_failures % 10 == 0:
            print(f"[Notifier] DNS check failed for {SMTP_HOST} (failure #{_dns_failures}) — skipping alert", flush=True)
        return False


def send_alert(subject, body, alert_type="general"):
    """Send an email alert. Returns True if sent, False if skipped or failed."""
    if not _cooldown_ok(alert_type):
        return False

    # Pre-flight connectivity check — skip cleanly if no DNS (avoids log spam)
    if not _can_reach_smtp():
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"[Hyperliquid Bot] {subject}"
        msg["From"]    = ALERT_FROM
        msg["To"]      = ALERT_TO

        # Plain text version
        text_body = f"{body}\n\n---\nSent by Hyperliquid Paper Trader Bot\n{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"

        # HTML version — clean and readable on mobile
        html_body = f"""
<html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:20px;">
  <div style="background:#1a1a2e;border-radius:12px;padding:24px;color:#fff;">
    <h2 style="margin:0 0 16px 0;color:#fff;">⚡ Hyperliquid Bot Alert</h2>
    <h3 style="color:#ff4b4b;margin:0 0 12px 0;">{subject}</h3>
    <div style="background:#0d0d1a;border-radius:8px;padding:16px;color:#ccc;white-space:pre-wrap;font-size:14px;">{body}</div>
    <p style="color:#666;font-size:12px;margin:16px 0 0 0;">{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} · Hyperliquid Paper Trader</p>
  </div>
</body></html>
"""
        msg.attach(MIMEText(text_body, "plain"))
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
            server.starttls()
            server.login(ALERT_FROM, ALERT_PASSWORD)
            server.sendmail(ALERT_FROM, ALERT_TO, msg.as_string())

        return True

    except Exception as e:
        print(f"[Notifier] Failed to send alert ({alert_type}): {e}", flush=True)
        return False


# ── Specific alert types ──────────────────────────────────────────────────────

def alert_low_balance(balance, threshold=50):
    subject = f"⚠️ Wallet Balance Low — ${balance:.2f} remaining"
    body = (
        f"Your paper trading wallet is running low.\n\n"
        f"Current balance: ${balance:.2f}\n"
        f"Warning threshold: ${threshold:.2f}\n\n"
        f"The bot will automatically skip new trades if balance drops below trade size.\n"
        f"Check the dashboard to review open positions."
    )
    return send_alert(subject, body, alert_type="low_balance")


def alert_zero_balance(balance):
    subject = "🚨 Wallet Balance Hit Zero — Bot Cannot Open New Trades"
    body = (
        f"Your paper trading wallet has reached ${balance:.2f}.\n\n"
        f"The bot is still running and monitoring open trades,\n"
        f"but cannot open any new positions until existing trades close and return capital.\n\n"
        f"This is important data — it means the strategy deployed capital faster\n"
        f"than trades were closing profitably. Review the dashboard for details."
    )
    return send_alert(subject, body, alert_type="zero_balance")


def alert_audit_red(alerts):
    subject = f"🔴 Audit Alert — {len(alerts)} issue(s) need your attention"
    issues = "\n".join(f"• {a}" for a in alerts)
    body = (
        f"The automated audit found {len(alerts)} issue(s) that need review:\n\n"
        f"{issues}\n\n"
        f"These were NOT auto-fixed — they require human review to ensure\n"
        f"the paper trading numbers remain accurate."
    )
    return send_alert(subject, body, alert_type="audit_red")


def alert_error_spike(error_count, latest_error):
    subject = f"⚠️ Error Spike — {error_count} errors in the last 15 minutes"
    body = (
        f"The autopilot has logged {error_count} errors in the last 15 minutes.\n\n"
        f"Latest error:\n{latest_error}\n\n"
        f"The bot attempts to recover automatically, but you should check\n"
        f"data/autopilot.log for the full error history."
    )
    return send_alert(subject, body, alert_type="error_spike")


# ── Test ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("Sending test alert...")
    ok = send_alert(
        "✅ Bot alerts are working",
        "This is a test message from your Hyperliquid Paper Trader Bot.\n\nEmail alerts are configured correctly. You will be notified when:\n• Wallet balance drops below $50\n• Wallet hits $0\n• Audit finds a problem\n• Error spike detected",
        alert_type="test"
    )
    print("Sent!" if ok else "Failed — check config.py credentials")
