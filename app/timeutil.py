"""Время. В базе — UTC строкой `YYYY-MM-DDTHH:MM:SS`, людям — в поясе из настроек."""

import re
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

DB_FMT = "%Y-%m-%dT%H:%M:%S"


def now() -> datetime:
    return datetime.now(UTC)


def to_db(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(DB_FMT)


def from_db(s: str) -> datetime:
    return datetime.strptime(s, DB_FMT).replace(tzinfo=UTC)


def fmt(s: str | None, tz: ZoneInfo, *, current: datetime | None = None) -> str:
    """«15.10 14:30», с годом — если он не текущий."""
    if not s:
        return "—"
    local = from_db(s).astimezone(tz)
    year = (current or now()).astimezone(tz).year
    return local.strftime("%d.%m %H:%M" if local.year == year else "%d.%m.%Y %H:%M")


def parse_hhmm(s: str) -> time | None:
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", s)
    if not m:
        return None
    h, mi = int(m[1]), int(m[2])
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


def local_dt(d: date, t: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, t, tzinfo=tz)


def in_quiet(local: time, start: time, end: time) -> bool:
    """Попадает ли время в тихие часы; интервал может переходить через полночь."""
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end
