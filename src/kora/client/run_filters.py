from collections.abc import Mapping
from datetime import datetime

from pydantic import ValidationError

NAME = "1-64 lowercase ASCII letters, digits or underscores, starting with a letter"
TIMESTAMP = "a UTC RFC 3339 timestamp such as 2026-11-05T00:00:00Z"
EXPECTED = {
    "namespace": NAME,
    "graph": NAME,
    "target": "a target key up to 256 characters, such as repo:orders/123",
    "status": "pending, running, succeeded, failed or cancelled",
    "since": TIMESTAMP,
    "until": TIMESTAMP,
    "limit": "an integer from 1 to 100",
    "cursor": "a cursor from the previous page with the same limit and filters",
    "interval": "since < until",
}


def invalid_filter(
    error: ValidationError, arguments: Mapping[str, object]
) -> str | None:
    for issue in error.errors(include_input=False, include_context=False):
        location = issue["loc"]
        if location:
            field = location[0]
            if isinstance(field, str) and field in EXPECTED and field != "interval":
                return field
        else:
            for field in ("since", "until"):
                value = arguments.get(field)
                if isinstance(value, str):
                    try:
                        datetime.fromisoformat(value)
                    except ValueError:
                        return field
            return "interval"
    return None
