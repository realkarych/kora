from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class PilotTask:
    accepted: bool | None
    person_minutes: tuple[int | None, ...]


@dataclass(frozen=True)
class PilotEffort:
    assigned: int
    accepted: int
    unknown_acceptance: int
    human_minutes: int | None
    minutes_per_accepted: Fraction | None


def human_minutes(entries: Iterable[int | None]) -> int | None:
    total = 0
    known = False
    missing = False
    for entry in entries:
        if entry is None:
            missing = True
        elif type(entry) is not int or entry < 0:
            raise ValueError("invalid human minutes")
        else:
            total += entry
            known = True
    return total if known and not missing else None


def pilot_effort(
    assigned: Mapping[str, PilotTask], *, overhead_minutes: int | None
) -> PilotEffort:
    """Count each assigned task once, charging shared setup and maintenance once."""
    accepted = sum(task.accepted is True for task in assigned.values())
    unknown = sum(task.accepted is None for task in assigned.values())
    efforts = [human_minutes(task.person_minutes) for task in assigned.values()]
    minutes = human_minutes([overhead_minutes, *efforts])
    ratio = (
        Fraction(minutes, accepted)
        if minutes is not None and accepted and not unknown
        else None
    )
    return PilotEffort(len(assigned), accepted, unknown, minutes, ratio)
