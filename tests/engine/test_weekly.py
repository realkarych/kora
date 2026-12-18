from datetime import UTC, datetime

import pytest

from kora.engine.weekly import weekly_instant


@pytest.mark.parametrize(
    ("after", "zone", "weekday", "local", "expected"),
    [
        ("2026-12-17T23:59", "Europe/Moscow", 4, "09:00", "2026-12-18T06:00"),
        ("2026-12-18T06:00", "Europe/Moscow", 4, "09:00", "2026-12-25T06:00"),
        ("2026-12-31T17:00", "Asia/Kathmandu", 4, "00:00", "2026-12-31T18:15"),
        ("2026-03-01T07:30", "America/New_York", 6, "02:30", "2026-03-15T06:30"),
        ("2026-10-31T16:00", "America/New_York", 6, "01:30", "2026-11-01T05:30"),
        ("2026-11-01T05:30", "America/New_York", 6, "01:30", "2026-11-08T06:30"),
        ("2026-11-01T06:15", "America/New_York", 6, "01:30", "2026-11-08T06:30"),
    ],
)
def test_weekly_calendar(
    after: str, zone: str, weekday: int, local: str, expected: str
) -> None:
    now = datetime.fromisoformat(after).replace(tzinfo=UTC)

    result = weekly_instant(now, weekday, local, zone)

    assert result == datetime.fromisoformat(expected).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("weekday", "local", "zone"),
    [
        (7, "12:30", "UTC"),
        (0, "24:00", "UTC"),
        (0, "00:60", "UTC"),
        (0, "00:00:00", "UTC"),
        (0, "00:00", "Europe/Unknown"),
        (0, "00:00", "../localtime"),
        (0, "00:00", "localtime"),
    ],
)
def test_invalid_calendar(weekday: int, local: str, zone: str) -> None:
    now = datetime(2026, 12, 18, tzinfo=UTC)

    with pytest.raises(ValueError, match="Invalid"):
        weekly_instant(now, weekday, local, zone)
