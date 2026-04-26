"""
Macro Calendar — safe mode around known high-impact economic events.

Fed rate decisions and CPI prints move crypto 5-10% in minutes and wash out
every technical setup. The bot pauses new standard entries in a danger window
around these dates. WATCH micro-trades still open — observation doesn't stop.

Events tracked:
  - FOMC rate decisions (Fed) — biggest single mover for crypto
  - CPI releases (inflation data) — second biggest
  - PCE releases (Fed's preferred inflation gauge)

Dates are hardcoded for the year — published months in advance and never change.
Update this file each January for the new year.
"""

from datetime import datetime, timezone, date, timedelta

# ── 2026 Event Calendar ───────────────────────────────────────────────────────
# All times approximate — events occur in US Eastern time (FOMC ~2pm, CPI ~8:30am)
# We use UTC date matching so no timezone math needed for the safe-mode window

MACRO_EVENTS_2026 = [
    # FOMC rate decisions — day of announcement (second day of 2-day meeting)
    {"date": date(2026, 1, 28),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 3, 18),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 4, 29),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 6, 10),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 7, 29),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 9, 16),  "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 10, 28), "name": "FOMC Rate Decision",    "impact": "critical"},
    {"date": date(2026, 12, 9),  "name": "FOMC Rate Decision",    "impact": "critical"},

    # CPI releases — US Consumer Price Index (inflation)
    {"date": date(2026, 1, 14),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 2, 11),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 3, 11),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 4, 10),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 5, 13),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 6, 10),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 7, 14),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 8, 12),  "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 9, 9),   "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 10, 14), "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 11, 12), "name": "US CPI Release",        "impact": "high"},
    {"date": date(2026, 12, 9),  "name": "US CPI Release",        "impact": "high"},

    # PCE releases — Fed's preferred inflation gauge, released last Friday of month
    {"date": date(2026, 1, 30),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 2, 27),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 3, 27),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 4, 30),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 5, 29),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 6, 26),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 7, 31),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 8, 28),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 9, 25),  "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 10, 30), "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 11, 25), "name": "PCE Inflation",         "impact": "medium"},
    {"date": date(2026, 12, 18), "name": "PCE Inflation",         "impact": "medium"},
]

# How far before and after each event to pause new entries (hours)
DANGER_WINDOW = {
    "critical": {"before": 18, "after": 4},   # FOMC: cautious 18h before, 4h after
    "high":     {"before": 12, "after": 2},   # CPI: cautious 12h before, 2h after
    "medium":   {"before":  6, "after": 1},   # PCE: cautious 6h before, 1h after
}


def get_active_event(now=None):
    """
    Check if we're currently in a macro danger window.
    Returns (True, event_name, hours_until/since) or (False, None, None).
    """
    if now is None:
        now = datetime.now(timezone.utc)

    for event in MACRO_EVENTS_2026:
        impact  = event["impact"]
        windows = DANGER_WINDOW[impact]

        # Event is assumed to fire at 14:00 UTC (covers both 8:30am and 2pm ET)
        event_dt = datetime(
            event["date"].year, event["date"].month, event["date"].day,
            14, 0, 0, tzinfo=timezone.utc
        )

        before_start = event_dt - timedelta(hours=windows["before"])
        after_end    = event_dt + timedelta(hours=windows["after"])

        if before_start <= now <= after_end:
            if now < event_dt:
                hours_away = (event_dt - now).total_seconds() / 3600
                timing = f"{hours_away:.1f}h until"
            else:
                hours_since = (now - event_dt).total_seconds() / 3600
                timing = f"{hours_since:.1f}h since"
            return True, event["name"], timing, impact

    return False, None, None, None


def is_safe_to_trade(now=None):
    """
    Returns (True, None) if safe to open new trades.
    Returns (False, reason_string) if in macro danger window.
    """
    active, name, timing, impact = get_active_event(now)
    if active:
        return False, f"{name} ({timing}) — safe mode active, skipping new entries"
    return True, None


def next_event(now=None):
    """Returns the next upcoming macro event as (name, date, days_away)."""
    if now is None:
        now = datetime.now(timezone.utc)
    now_date = now.date()

    upcoming = [e for e in MACRO_EVENTS_2026 if e["date"] >= now_date]
    if not upcoming:
        return None, None, None

    next_ev = min(upcoming, key=lambda e: e["date"])
    days_away = (next_ev["date"] - now_date).days
    return next_ev["name"], next_ev["date"], days_away


if __name__ == "__main__":
    safe, reason = is_safe_to_trade()
    name, ev_date, days = next_event()
    print(f"Safe to trade: {safe}" + (f" — {reason}" if reason else ""))
    if name:
        print(f"Next event: {name} on {ev_date} ({days} days away)")
