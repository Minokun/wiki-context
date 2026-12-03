"""Centralized Asia/Shanghai (+08:00) time helpers with zero external tzdata dependency."""

from __future__ import annotations

import datetime as dt

SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")


def now_shanghai() -> dt.datetime:
    """Return the current timezone-aware datetime in Asia/Shanghai (+08:00)."""
    return dt.datetime.now(SHANGHAI_TZ)


def iso_shanghai(ts: dt.datetime | None = None) -> str:
    """Format a datetime (or now) as ISO-8601 in Asia/Shanghai (+08:00)."""
    if ts is None:
        cur = now_shanghai()
    elif ts.tzinfo is None:
        cur = ts.replace(tzinfo=SHANGHAI_TZ)
    else:
        cur = ts.astimezone(SHANGHAI_TZ)
    return cur.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def parse_iso_shanghai(raw: str | None) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp string and convert it to Asia/Shanghai (+08:00)."""
    s = (raw or "").strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ)


def to_shanghai_iso(raw: str | None) -> str:
    """Normalize an ISO-8601 timestamp string to Asia/Shanghai (+08:00), or return stripped input if unparseable."""
    s = (raw or "").strip()
    if not s:
        return ""
    parsed = parse_iso_shanghai(s)
    if parsed is None:
        return s
    return iso_shanghai(parsed)


def parse_iso_epoch(raw: str | None) -> float:
    """Parse an ISO-8601 timestamp string to a Unix epoch float, or 0.0 if empty/invalid."""
    parsed = parse_iso_shanghai(raw)
    return parsed.timestamp() if parsed is not None else 0.0


def today_shanghai() -> str:
    """Return today's ISO date string (YYYY-MM-DD) in Asia/Shanghai."""
    return now_shanghai().date().isoformat()


def hm_shanghai() -> str:
    """Return current HH:MM string in Asia/Shanghai."""
    return now_shanghai().strftime("%H:%M")


def slug_shanghai(ts: dt.datetime | None = None) -> str:
    """Return YYYYMMDD-HHMMSS slug in Asia/Shanghai."""
    if ts is None:
        cur = now_shanghai()
    elif ts.tzinfo is None:
        cur = ts.replace(tzinfo=SHANGHAI_TZ)
    else:
        cur = ts.astimezone(SHANGHAI_TZ)
    return cur.strftime("%Y%m%d-%H%M%S")


def compact_slug_shanghai(ts: dt.datetime | None = None) -> str:
    """Return YYYYMMDDTHHMMSS compact slug in Asia/Shanghai."""
    if ts is None:
        cur = now_shanghai()
    elif ts.tzinfo is None:
        cur = ts.replace(tzinfo=SHANGHAI_TZ)
    else:
        cur = ts.astimezone(SHANGHAI_TZ)
    return cur.strftime("%Y%m%dT%H%M%S")
