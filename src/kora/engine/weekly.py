import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class InvalidTimezone(ValueError):
    pass


def schedule_zone(timezone: str) -> ZoneInfo:
    if (
        len(timezone) > 128
        or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", timezone)
        or timezone in {"localtime", "posixrules"}
        or timezone.startswith(("posix/", "right/"))
    ):
        raise InvalidTimezone("Invalid schedule timezone.")
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, OSError, ValueError):
        raise InvalidTimezone("Invalid schedule timezone.") from None
