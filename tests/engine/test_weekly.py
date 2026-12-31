from datetime import UTC, datetime

import pytest

from kora.engine.cron_expr import next_instant
from kora.engine.weekly import InvalidTimezone


@pytest.mark.parametrize(
    ("after", "zone", "expr", "expected"),
    [
        ("2026-12-17T23:59", "Europe/Moscow", "0 9 * * FRI", "2026-12-18T06:00"),
        ("2026-12-18T06:00", "Europe/Moscow", "0 9 * * FRI", "2026-12-25T06:00"),
        ("2026-12-31T17:00", "Asia/Kathmandu", "0 0 * * 5", "2026-12-31T18:15"),
        ("2026-03-01T07:30", "America/New_York", "30 2 * * SUN", "2026-03-15T06:30"),
        ("2026-10-31T16:00", "America/New_York", "30 1 * * 7", "2026-11-01T05:30"),
        ("2026-11-01T05:30", "America/New_York", "30 1 * * 7", "2026-11-08T06:30"),
        ("2026-11-01T06:15", "America/New_York", "30 1 * * 7", "2026-11-08T06:30"),
    ],
)
def test_weekly_calendar(after: str, zone: str, expr: str, expected: str) -> None:
    now = datetime.fromisoformat(after).replace(tzinfo=UTC)

    result = next_instant(now, expr, zone)

    assert result == datetime.fromisoformat(expected).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    "zone",
    [
        "Europe/Unknown",
        "../localtime",
        "localtime",
        "posixrules",
        "posix/UTC",
        "right/UTC",
        "a" * 129,
    ],
)
def test_invalid_timezone(zone: str) -> None:
    now = datetime(2026, 12, 18, tzinfo=UTC)

    with pytest.raises(InvalidTimezone, match="Invalid"):
        next_instant(now, "@daily", zone)
