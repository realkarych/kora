import re
from typing import Literal, NoReturn

from pydantic import TypeAdapter, ValidationError

from kora.cli.output import invalid_argument
from kora.client.documents import NAMESPACE
from kora.client.run_filters import EXPECTED


def reject_filter(field: str, as_json: bool) -> NoReturn:
    option = "--since and --until" if field == "interval" else f"--{field}"
    expected = EXPECTED[field]
    invalid_argument(
        f"invalid {option} (expected {expected})",
        as_json,
        details={"field_path": field, "rule": f"invalid_{field}", "expected": expected},
    )


def check_path_id(
    field: Literal["run_id", "artifact_id"], value: str, as_json: bool
) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,255}", value):
        expected = "1-255 ASCII letters, digits, underscores or hyphens"
        invalid_argument(
            f"invalid {field} (expected {expected})",
            as_json,
            details={
                "field_path": field,
                "rule": f"invalid_{field}",
                "expected": expected,
            },
        )


def check_namespace(namespace: str | None, as_json: bool) -> None:
    if namespace is not None and not NAMESPACE.fullmatch(namespace):
        reject_filter("namespace", as_json)


def check_page(
    namespace: str | None,
    cursor: str | None,
    as_json: bool,
    *,
    cursor_type: TypeAdapter[str],
) -> None:
    check_namespace(namespace, as_json)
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
