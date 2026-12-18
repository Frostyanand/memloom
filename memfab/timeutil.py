"""UTC time helpers, overridable clock, relative-date parser (plan sections 8.1, 14.2, R12)."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Callable, Optional

_clock: Optional[Callable[[], datetime]] = None


def set_clock(fn: Optional[Callable[[], datetime]]) -> None:
    global _clock
    _clock = fn


def now() -> datetime:
    return _clock() if _clock else datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def now_iso() -> str:
    return iso(now())


def parse_iso(s: str) -> datetime:
    s = s.strip()
    if len(s) == 10:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def try_parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return parse_iso(s)
    except (ValueError, TypeError):
        return None


def get_tz(name: str = "auto") -> tzinfo:
    if name in ("UTC", "utc", "Z"):
        return timezone.utc
    if name == "auto":
        try:
            import tzlocal

            return tzlocal.get_localzone()
        except Exception:
            return datetime.now().astimezone().tzinfo or timezone.utc
    from zoneinfo import ZoneInfo

    return ZoneInfo(name)


def local_date(dt: datetime, tz: str | tzinfo = "auto") -> date:
    z = get_tz(tz) if isinstance(tz, str) else tz
    return dt.astimezone(z).date()


# --------------------------------------------------------------------------- relative dates
@dataclass(frozen=True)
class RelRange:
    start: date | None
    end: date | None
    phrase: str


_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
_MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
_MONTHS["sept"] = 9
_DAYS = {d.lower(): i for i, d in enumerate(calendar.day_name)}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAY_RE = "|".join(_DAYS)
_UNIT = r"(day|week|month|year)s?"
_NUMWORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10}
_NUM = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)"
_ISO = r"(\d{4}-\d{2}-\d{2})"


def _n(s: str) -> int:
    return int(s) if s.isdigit() else _NUMWORDS[s]


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _shift(d: date, n: int, unit: str) -> date:
    if unit == "day":
        return d - timedelta(days=n)
    if unit == "week":
        return d - timedelta(weeks=n)
    if unit == "month":
        return _add_months(d, -n)
    return _add_months(d, -12 * n)


def _month_range(y: int, m: int) -> tuple[date, date]:
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def parse_relative(text: str, now_dt: datetime, tz: str | tzinfo = "auto") -> RelRange | None:
    """Rule-based parser for the phrases listed in plan 14.2. Returns None when no time phrase is found."""
    t = text.lower()
    today = local_date(now_dt, tz)

    def R(s, e, ph):
        return RelRange(s, e, ph)

    # explicit ISO dates (with since/before/after)
    m = re.search(rf"\bsince\s+{_ISO}", t)
    if m:
        return R(date.fromisoformat(m.group(1)), today, m.group(0))
    m = re.search(rf"\bbefore\s+{_ISO}", t)
    if m:
        return R(None, date.fromisoformat(m.group(1)) - timedelta(days=1), m.group(0))
    m = re.search(rf"\bafter\s+{_ISO}", t)
    if m:
        return R(date.fromisoformat(m.group(1)) + timedelta(days=1), None, m.group(0))
    m = re.search(_ISO, t)
    if m:
        d = date.fromisoformat(m.group(1))
        return R(d, d, m.group(0))

    # rolling windows: past/last N units
    m = re.search(rf"\b(?:in the |over the )?(?:past|last)\s+{_NUM}\s+{_UNIT}\b", t)
    if m:
        return R(_shift(today, _n(m.group(1)), m.group(2)), today, m.group(0))

    # N units ago
    m = re.search(rf"\b{_NUM}\s+{_UNIT}\s+ago\b", t)
    if m:
        d = _shift(today, _n(m.group(1)), m.group(2))
        return R(d, d, m.group(0))

    # single words
    if re.search(r"\blast night\b", t):
        d = today - timedelta(days=1)
        return R(d, d, "last night")
    if re.search(r"\byesterday\b", t):
        d = today - timedelta(days=1)
        return R(d, d, "yesterday")
    if re.search(r"\btomorrow\b", t):
        d = today + timedelta(days=1)
        return R(d, d, "tomorrow")
    if re.search(r"\b(today|tonight|this (morning|afternoon|evening))\b", t):
        return R(today, today, "today")

    # this/last/next week|month|year
    m = re.search(r"\b(this|last|next)\s+(week|month|year)\b", t)
    if m:
        which, unit = m.group(1), m.group(2)
        k = {"this": 0, "last": -1, "next": 1}[which]
        if unit == "week":
            monday = today - timedelta(days=today.weekday()) + timedelta(weeks=k)
            return R(monday, monday + timedelta(days=6), m.group(0))
        if unit == "month":
            first = _add_months(today.replace(day=1), k)
            return R(*_month_range(first.year, first.month), m.group(0))
        y = today.year + k
        return R(date(y, 1, 1), date(y, 12, 31), m.group(0))

    # last/next <weekday>
    m = re.search(rf"\b(last|next)\s+({_DAY_RE})\b", t)
    if m:
        wd = _DAYS[m.group(2)]
        if m.group(1) == "last":
            delta = (today.weekday() - wd) % 7 or 7
            d = today - timedelta(days=delta)
        else:
            delta = (wd - today.weekday()) % 7 or 7
            d = today + timedelta(days=delta)
        return R(d, d, m.group(0))
    m = re.search(rf"\bon\s+({_DAY_RE})\b", t)
    if m:
        wd = _DAYS[m.group(1)]
        d = today - timedelta(days=(today.weekday() - wd) % 7)
        return R(d, d, m.group(0))

    # month [year]
    m = re.search(rf"\b(?:in|during|back in|since|of)\s+({_MONTH_RE})(?:\s+(\d{{4}}))?\b", t)
    if m:
        mon = _MONTHS[m.group(1)]
        if m.group(2):
            y = int(m.group(2))
        else:
            y = today.year if mon <= today.month else today.year - 1
        return R(*_month_range(y, mon), m.group(0))
    m = re.search(r"\b(?:in|during|back in)\s+(\d{4})\b", t)
    if m:
        y = int(m.group(1))
        return R(date(y, 1, 1), date(y, 12, 31), m.group(0))
    return None


_REPEAT = re.compile(r"\b(again|still|as usual|every time|once more|yet again|always)\b", re.I)


def has_repeat_cue(text: str) -> bool:
    return bool(_REPEAT.search(text))
