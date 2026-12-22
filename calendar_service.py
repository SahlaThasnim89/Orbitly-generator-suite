"""Calendar helpers: working-hours slots and date/time parsing in the company timezone."""

import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", re.I)


def get_tz(name):
    if ZoneInfo and name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone.utc


def now_for_company(config):
    calendar_cfg = config.get("calendar") or {}
    return datetime.now(get_tz(calendar_cfg.get("timezone") or "Asia/Kolkata"))


def today_for_company(config):
    return now_for_company(config).date()


def parse_clock(text):
    """Parse '5 PM', '5:30pm', '17:00' into 'HH:MM' (24h), or None."""
    if not text:
        return None
    raw = str(text).strip().replace(".", "")
    match = _CLOCK_RE.match(raw)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = (match.group(3) or "").lower()
    if minute > 59:
        return None
    if meridiem:
        if hour < 1 or hour > 12:
            return None
        if meridiem == "pm" and hour != 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
    elif hour > 23:
        return None
    return f"{hour:02d}:{minute:02d}"


def parse_date(text, config):
    """Parse 'YYYY-MM-DD', 'today', 'tomorrow', 'yesterday' into a date."""
    if not text:
        return None
    raw = str(text).strip().lower()
    today = today_for_company(config)
    if raw == "today":
        return today
    if raw == "tomorrow":
        return today + timedelta(days=1)
    if raw == "yesterday":
        return today - timedelta(days=1)
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _to_minutes(hhmm):
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def _fmt(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def slots_for_date(config, date_obj, booked_times=None, now=None):
    """Return available slot start times ('HH:MM') for a date."""
    calendar_cfg = config.get("calendar") or {}
    if not calendar_cfg.get("enabled", True):
        return []
    booked = set(booked_times or [])
    day_key = WEEKDAYS[date_obj.weekday()]
    if day_key not in (calendar_cfg.get("days") or []):
        return []
    try:
        slot_minutes = int(calendar_cfg.get("slot_minutes") or 30)
        open_minutes = _to_minutes(calendar_cfg.get("open_time") or "09:00")
        close_minutes = _to_minutes(calendar_cfg.get("close_time") or "18:00")
    except (TypeError, ValueError):
        return []
    if slot_minutes <= 0 or close_minutes <= open_minutes:
        return []

    now = now or now_for_company(config)
    today = now.date()
    if date_obj < today:
        return []
    now_minutes = now.hour * 60 + now.minute if date_obj == today else -1

    slots = []
    cursor = open_minutes
    while cursor + slot_minutes <= close_minutes:
        if cursor > now_minutes:
            label = _fmt(cursor)
            if label not in booked:
                slots.append(label)
        cursor += slot_minutes
    return slots


def next_available_dates(config, booked_fn, start_date, days=7, max_dates=3):
    """Find upcoming dates with open slots. Returns [(date_iso, slots), ...]."""
    results = []
    for offset in range(days):
        date_obj = start_date + timedelta(days=offset)
        slots = slots_for_date(config, date_obj, booked_fn(date_obj.isoformat()))
        if slots:
            results.append((date_obj.isoformat(), slots))
            if len(results) >= max_dates:
                break
    return results


def display_time(hhmm):
    """'17:00' -> '5:00 PM' for nicer spoken/tool output."""
    try:
        hour, minute = [int(part) for part in hhmm.split(":")]
    except Exception:
        return hhmm
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{minute:02d} {suffix}"
