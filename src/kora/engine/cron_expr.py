import re
from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta

from kora.db.types import normalise_timestamp
from kora.engine.weekly import schedule_zone

_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
_WEEKDAYS = "SUN MON TUE WED THU FRI SAT".split()
_PART = re.compile(r"(\*|[0-9]+|[A-Z]{3})(?:-([0-9]+|[A-Z]{3}))?(?:/([0-9]+))?")


class InvalidCron(ValueError):
    pass


def _field(field: str, low: int, high: int, names: Sequence[str] = ()) -> set[int]:
    def number(token: str) -> int:
        if names and token in names:
            return low + names.index(token)
        if token.isdecimal():
            return int(token)
        raise InvalidCron("Invalid cron field value.")

    values: set[int] = set()
    for part in field.upper().split(","):
        match = _PART.fullmatch(part)
        if match is None:
            raise InvalidCron("Invalid cron syntax.")
        start, end, stride = match.groups()
        if start == "*" and end is None:
            first, last = low, high
        elif end is not None:
            first, last = number(start), number(end)
        elif stride is None:
            first = last = number(start)
        else:
            raise InvalidCron("A cron step requires a range or wildcard.")
        step = int(stride or "1")
        if not low <= first <= last <= high or step == 0:
            raise InvalidCron("Invalid cron range or step.")
        values.update(range(first, last + 1, step))
    return values


def _search(
    reference: datetime, expr: str, timezone: str, *, backwards: bool
) -> datetime:
    if len(expr) > 1024 or not re.fullmatch(r"[ -~\t]+", expr):
        raise InvalidCron("Invalid cron expression.")
    expr = expr.strip()
    fields = _MACROS.get(expr, expr).split()
    if len(fields) != 5:
        raise InvalidCron("Expected five cron fields.")
    minute, hour, dom, month, dow = fields
    minutes = sorted(_field(minute, 0, 59), reverse=backwards)
    hours = sorted(_field(hour, 0, 23), reverse=backwards)
    days = _field(dom, 1, 31)
    months = _field(month, 1, 12, _MONTHS)
    weekdays = {day % 7 for day in _field(dow, 0, 7, _WEEKDAYS)}
    zone = schedule_zone(timezone)
    local = reference.astimezone(zone)
    direction = -1 if backwards else 1
    for offset in range(8 * 366 + 1):
        day = local.date() + timedelta(days=direction * offset)
        if day.month not in months:
            continue
        by_date = day.day in days
        by_weekday = day.isoweekday() % 7 in weekdays
        if dom == "*" or dow == "*":
            matches = by_date and by_weekday
        else:
            matches = by_date or by_weekday
        if not matches:
            continue
        for h in hours:
            if offset == 0 and local.fold == 0:
                if h > local.hour if backwards else h < local.hour:
                    continue
            for m in minutes:
                wall = datetime.combine(day, time(h, m), tzinfo=zone)
                instant = wall.astimezone(UTC)
                in_window = instant <= reference if backwards else instant > reference
                if in_window and instant.astimezone(zone) == wall:
                    return instant
    raise InvalidCron("No valid calendar occurrence within eight years.")


def next_instant(after: datetime, expr: str, timezone: str) -> datetime:
    return _search(normalise_timestamp(after), expr, timezone, backwards=False)


def latest_missed_instant(
    from_instant: datetime, now: datetime, expr: str, timezone: str
) -> datetime:
    instant = _search(normalise_timestamp(now), expr, timezone, backwards=True)
    if instant < normalise_timestamp(from_instant):
        raise ValueError("No scheduled occurrence in the interval.")
    return instant
