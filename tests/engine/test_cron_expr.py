from datetime import UTC, datetime, timedelta

import pytest

from kora.engine.cron_expr import InvalidCron, latest_missed_instant, next_instant

FRIDAY = datetime(2026, 12, 18, 9, tzinfo=UTC)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("* * * * *", "2026-12-18T09:01"),
        ("*/15 9-17 * * Mon-FRI", "2026-12-18T09:15"),
        ("0,5-30/10 9,12 1,18 jan,Dec *", "2026-12-18T09:05"),
        ("0 9-17/2 * nov-Dec FRI-SAT", "2026-12-18T11:00"),
        ("0 0 * * 0", "2026-12-20T00:00"),
        ("0 0 * * 7", "2026-12-20T00:00"),
        ("0 0 * * 6-7", "2026-12-19T00:00"),
        ("0 0 19 * MON", "2026-12-19T00:00"),
        ("0 0 25 * MON", "2026-12-21T00:00"),
        ("0 0 31 apr,may *", "2027-05-31T00:00"),
        ("@hourly", "2026-12-18T10:00"),
        ("@daily", "2026-12-19T00:00"),
        ("@weekly", "2026-12-20T00:00"),
        ("@monthly", "2027-01-01T00:00"),
        ("@yearly", "2027-01-01T00:00"),
        ("@annually", "2027-01-01T00:00"),
    ],
)
def test_calendar_matches_strictly_after_and_latest_inclusive(
    expr: str, expected: str
) -> None:
    due = datetime.fromisoformat(expected).replace(tzinfo=UTC)

    upcoming = next_instant(FRIDAY, expr, "UTC")
    latest = latest_missed_instant(FRIDAY, due, expr, "UTC")

    assert upcoming == latest == due


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "@reboot",
        "0 0 L * *",
        "0 0 15W * *",
        "0 0 * * 1#2",
        "0 0 ? * *",
        "60 * * * *",
        "0 24 * * *",
        "0 0 0 * *",
        "0 0 32 * *",
        "0 0 * 13 *",
        "0 0 * * 8",
        "0 0 * Mon *",
        "0 0 * * Jan",
        "*/0 * * * *",
        "0-10/0 * * * *",
        "1/2 * * * *",
        "9-1 * * * *",
        "0,,2 * * * *",
        "0 * * * *-2",
        "0 0 30 FEB *",
        "0 0 31 2 *",
        "0 0 31 Apr *",
        "0 0 * * *\n",
        "０ 0 * * *",
    ],
)
def test_invalid_cron(expr: str) -> None:
    now = FRIDAY

    with pytest.raises(InvalidCron):
        next_instant(now, expr, "UTC")


def test_leap_day_across_non_leap_century() -> None:
    due = datetime(2096, 2, 29, tzinfo=UTC)
    following = datetime(2104, 2, 29, tzinfo=UTC)
    expr = "0 0 29 FEB *"

    upcoming = next_instant(due, expr, "UTC")
    latest = latest_missed_instant(due, following - timedelta(seconds=1), expr, "UTC")

    assert upcoming == following
    assert latest == due


def test_latest_missed_skips_the_repeated_hour_and_respects_lower_bound() -> None:
    now = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    expr = "30 1 * * *"
    zone = "America/New_York"

    latest = latest_missed_instant(first, now, expr, zone)

    assert latest == first
    with pytest.raises(ValueError, match="No scheduled occurrence"):
        latest_missed_instant(first + timedelta(seconds=1), now, expr, zone)
