"""Turning what people type into slash-command options into dates and times.

Discord options are plain strings, so "Nov 9", "8:30pm" and "3h" have to be
read here. Everything raises ParseError with a sentence the bot can show as is.
"""

import re
from datetime import date, datetime, time

MAX_OFFSET_MINUTES = 60 * 24 * 30  # matches models.MAX_OFFSET_MINUTES


class ParseError(ValueError):
    pass


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _month(word: str) -> int | None:
    return _MONTHS.get(word[:3].lower()) if len(word) >= 3 else None


def _closest_year(month: int, day: int, near: date) -> date:
    """'Nov 9' with no year: the Nov 9 closest to `near` (a trip's start)."""
    best: date | None = None
    for year in (near.year - 1, near.year, near.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((candidate - near).days) < abs((best - near).days):
            best = candidate
    if best is None:
        raise ParseError(f"{month}/{day} isn't a real date.")
    return best


def parse_date(text: str, near: date | None = None) -> date:
    """2026-11-09 · Nov 9 · 9 Nov · Nov 9 2026 · 11/9 (month first)."""
    raw = " ".join(text.replace(",", " ").split())
    near = near or date.today()
    if not raw:
        raise ParseError("The date is empty.")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        pass

    parts = raw.split(" ")
    try:
        if len(parts) in (2, 3):
            # "Nov 9 [2026]" or "9 Nov [2026]"
            if _month(parts[0]) and parts[1].isdigit():
                month, day = _month(parts[0]), int(parts[1])
            elif parts[0].isdigit() and _month(parts[1]):
                month, day = _month(parts[1]), int(parts[0])
            else:
                raise ParseError
            if len(parts) == 3:
                return date(int(parts[2]), month, day)  # type: ignore[arg-type]
            return _closest_year(month, day, near)  # type: ignore[arg-type]
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", raw)
        if m:
            month, day = int(m[1]), int(m[2])
            if m[3]:
                year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
                return date(year, month, day)
            return _closest_year(month, day, near)
    except (ParseError, ValueError):
        pass
    raise ParseError(f"I couldn't read “{text}” as a date. Try 2026-11-09 or Nov 9.")


def parse_time(text: str) -> time:
    """8 · 8am · 8:30pm · 20:00 · 0830."""
    raw = text.strip().lower().replace(" ", "").replace(".", "")
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?(am|pm|a|p)?", raw)
    if m:
        hour, minute, ampm = int(m[1]), int(m[2] or 0), m[3]
        if ampm:
            if not 1 <= hour <= 12:
                raise ParseError(f"“{text}”: with am/pm the hour must be 1–12.")
            hour = hour % 12 + (12 if ampm.startswith("p") else 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return time(hour, minute)
    raise ParseError(f"I couldn't read “{text}” as a time. Try 8:30pm or 20:30.")


def parse_when(text: str, near: date | None = None) -> datetime:
    """A date and a time in one option: 'Nov 9 8:30pm', '2026-11-09 20:30'."""
    raw = " ".join(text.replace(",", " ").replace("T", " ").split())
    if " at " in raw:
        raw = raw.replace(" at ", " ")
    parts = raw.split(" ")
    # Try the longest date prefix that parses, with the rest as the time.
    for cut in (3, 2, 1):
        if len(parts) <= cut:
            continue
        try:
            day = parse_date(" ".join(parts[:cut]), near)
        except ParseError:
            continue
        return datetime.combine(day, parse_time("".join(parts[cut:])))
    raise ParseError(f"I couldn't read “{text}”. Give a date and a time, like Nov 9 8:30pm.")


def parse_duration(text: str) -> int:
    """'3h', '90m', '1h30m', '2d', '1d 6h', or a bare number of minutes -> minutes."""
    raw = text.strip().lower().replace(" ", "")
    if raw.isdigit():
        minutes = int(raw)
    else:
        units = {"d": 1440, "h": 60, "m": 1}
        parts = re.findall(r"(\d+)(d|h|m)(?:[a-z]*)", raw)
        if not parts or "".join(re.findall(r"\d+[dhm][a-z]*", raw)) != raw:
            raise ParseError(f"I couldn't read “{text}” as a duration. Try 3h, 90m or 1d.")
        minutes = sum(int(n) * units[u] for n, u in parts)
    if not 0 <= minutes <= MAX_OFFSET_MINUTES:
        raise ParseError("Reminders can count back at most 30 days.")
    return minutes


def parse_tags(text: str | None) -> list[str]:
    """'late night, ramen' -> ['late night', 'ramen'] (the model lowercases and dedupes)."""
    if not text:
        return []
    return [t for t in (part.strip() for part in text.split(",")) if t]


def format_minutes(minutes: int) -> str:
    """180 -> '3h', 90 -> '1h 30m', 1440 -> '1d'."""
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    out = [f"{n}{u}" for n, u in ((days, "d"), (hours, "h"), (mins, "m")) if n]
    return " ".join(out) or "0m"
