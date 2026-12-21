import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kora.db.types import normalise_timestamp


class InvalidTimezone(ValueError):
    pass


def weekly_instant(
    after: datetime, weekday: int, local_time: str, timezone: str
) -> datetime:
    after = normalise_timestamp(after)
    if not 0 <= weekday <= 6 or not re.fullmatch(
        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", local_time
    ):
        raise ValueError("Invalid weekly schedule.")
    if (
        len(timezone) > 128
        or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", timezone)
        or timezone in {"localtime", "posixrules"}
        or timezone.startswith(("posix/", "right/"))
    ):
        raise InvalidTimezone("Invalid schedule timezone.")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, OSError, ValueError):
        raise InvalidTimezone("Invalid schedule timezone.") from None
    today = after.astimezone(zone).date()
    date = today + timedelta(days=(weekday - today.weekday()) % 7)
    wall = datetime.combine(date, time.fromisoformat(local_time), tzinfo=zone)
    for _ in range(3):
        instant = wall.astimezone(UTC)
        if instant > after and instant.astimezone(zone) == wall:
            return instant
        wall += timedelta(weeks=1)
    raise ValueError("No weekly occurrence could be resolved.")
