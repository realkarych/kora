import re
from typing import NoReturn

from pydantic import TypeAdapter, ValidationError

from kora.cli.output import invalid_argument
from kora.client.documents import NAMESPACE
from kora.client.run_filters import EXPECTED
from kora.models.run_events import EventCursor

EVENT_CURSOR = TypeAdapter(EventCursor)


def reject_filter(field: str, as_json: bool) -> NoReturn:
    option = "--since and --until" if field == "interval" else f"--{field}"
    expected = EXPECTED[field]
    invalid_argument(
        f"invalid {option} (expected {expected})",
        as_json,
        details={"field_path": field, "rule": f"invalid_{field}", "expected": expected},
    )


def check_namespace(namespace: str | None, as_json: bool) -> None:
    if namespace is not None and not NAMESPACE.fullmatch(namespace):
        reject_filter("namespace", as_json)


def check_page(
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
    *,
    cursor_type: TypeAdapter[str] = EVENT_CURSOR,
) -> None:
    check_namespace(namespace, as_json)
    if limit is not None and not re.fullmatch(r"[1-9][0-9]?|100", limit):
        reject_filter("limit", as_json)
    if cursor is not None:
        try:
            cursor_type.validate_python(cursor)
        except ValidationError:
            reject_filter("cursor", as_json)


def invalid_version(as_json: bool) -> NoReturn:
    invalid_argument(
        "invalid --graph-version (expected a gv_... version ID "
        "from deploy or launchable-graphs)",
        as_json,
        details={
            "field_path": "graph_version",
            "rule": "invalid_version",
            "expected": "gv_... version ID",
        },
    )
