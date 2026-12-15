import json
import re
from dataclasses import dataclass, field
from typing import Never, cast

from kora.db.admission_reason_v1 import (
    LIMIT_NAMES,
    MAX_OBSERVED_COUNT,
    MAX_REASON_NATIVE_UNITS,
)
from kora.db.graph_physical_work import PhysicalWorkRejected
from kora.db.identifiers import is_identifier
from kora.db.known_run_queries import run_time


def _invalid(_: str) -> Never:
    raise ValueError


def _positive(text: str) -> int:
    if len(text) > 19 or not 0 < (value := int(text)) <= MAX_OBSERVED_COUNT:
        raise ValueError
    return value


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _fields(value: object, names: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != names:
        raise PhysicalWorkRejected()
    return cast(dict[str, object], value)


JSON_SYMBOL = re.compile(r"\\u[0-9a-fA-F]{4}|\\.|.", re.DOTALL)
VALUE_UNITS = 32 + 64 + 2 * len(str(MAX_OBSERVED_COUNT))


def check_reason_shape(data: str) -> None:
    if not data.isascii():
        raise ValueError
    remaining: list[int] = []
    units = VALUE_UNITS
    quoted = False
    width = 0
    for match in JSON_SYMBOL.finditer(data):
        symbol = match[0]
        if symbol == '"':
            quoted = not quoted
            width = 0
        elif quoted:
            width += 1
            if width > 255 or (len(symbol) == 6 and int(symbol[2:], 16) > 127):
                raise ValueError
            units += 12
        elif symbol in ("]", "}"):
            if not remaining:
                raise ValueError
            remaining.pop()
        elif symbol in ("{", "[", ":", ","):
            units += VALUE_UNITS
            if symbol == ",":
                if not remaining or remaining[-1] <= 1:
                    raise ValueError
                remaining[-1] -= 1
            elif symbol in ("{", "["):
                if len(remaining) == 3:
                    raise ValueError
                remaining.append(8 if symbol == "{" else 20)
        if units > MAX_REASON_NATIVE_UNITS:
            raise ValueError


def _decode(raw: bytes, encoding: str) -> object:
    try:
        data = raw.decode(encoding)
        check_reason_shape(data)
        return json.loads(
            data,
            parse_int=_positive,
            parse_float=_invalid,
            parse_constant=_invalid,
            object_pairs_hook=_unique,
        )
    except ValueError:
        pass
    raise PhysicalWorkRejected()


def _valid_sample(value: object) -> bool:
    blockers = _fields(value, {"ids", "count", "truncated"})
    count = blockers["count"]
    ids = blockers["ids"]
    if type(count) is not int or not isinstance(ids, list):
        return False
    values = cast(list[object], ids)
    if len(values) != min(count, 20) or blockers["truncated"] is not (count > 20):
        return False
    previous = ""
    for key in values:
        if not isinstance(key, str) or not is_identifier(key) or key <= previous:
            return False
        previous = key
    return True


def _sqlite_fields(raw: bytes, encoding: str) -> tuple[object, ...]:
    value = _decode(raw, encoding)
    if not isinstance(value, dict):
        raise PhysicalWorkRejected()
    row = cast(dict[str, object], value)
    if type(row.get("version")) is not int or row["version"] != 1:
        raise PhysicalWorkRejected()
    common = {"kind", "observed_at", "version"}
    if row.get("kind") == "execution_recovery":
        _fields(row, common | {"blockers"})
        if not _valid_sample(row["blockers"]):
            raise PhysicalWorkRejected()
        return row["observed_at"], "execution_recovery", None, None
    _fields(
        row,
        common | {"scope", "limit_name", "limit", "used", "source_graph_version_id"},
    )
    limit, used = row["limit"], row["used"]
    if (
        row["kind"] != "concurrency_limit"
        or type(limit) is not int
        or type(used) is not int
        or limit > used
    ):
        raise PhysicalWorkRejected()
    scope = _fields(row["scope"], {"kind", "id"})
    kind, owner = scope["kind"], scope["id"]
    if not isinstance(kind, str) or kind not in LIMIT_NAMES:
        raise PhysicalWorkRejected()
    source = row["source_graph_version_id"]
    if kind == "graph":
        if not isinstance(source, str) or not is_identifier(source):
            raise PhysicalWorkRejected()
    elif source is not None:
        raise PhysicalWorkRejected()
    if kind == "runtime":
        if not isinstance(owner, str) or not re.fullmatch(r"[\x21-\x7e]{1,255}", owner):
            raise PhysicalWorkRejected()
        owner = None
    return row["observed_at"], kind, row["limit_name"], owner


def _empty() -> dict[str, int]:
    return dict.fromkeys(
        (
            "execution_recovery",
            *(
                f"{kind}.{name}"
                for kind, names in LIMIT_NAMES.items()
                for name in names
            ),
        ),
        0,
    )


@dataclass(slots=True)
class AdmissionReasons:
    namespace_id: str
    graph_id: str
    counts: dict[str, int] = field(default_factory=_empty)

    def record(self, value: object, encoding: str) -> None:
        if isinstance(value, bytes):
            observed, kind, name, owner = _sqlite_fields(value, encoding)
        elif isinstance(value, list):
            observed, kind, name, owner = cast(list[object], value)
        else:
            raise PhysicalWorkRejected()
        run_time(observed, encoding)
        if kind == "execution_recovery" and name is None:
            self.counts["execution_recovery"] += 1
            return
        if (
            not isinstance(kind, str)
            or not isinstance(name, str)
            or name not in LIMIT_NAMES.get(kind, ())
        ):
            raise PhysicalWorkRejected()
        expected = {"namespace": self.namespace_id, "graph": self.graph_id}.get(kind)
        if owner != expected:
            raise PhysicalWorkRejected()
        self.counts[f"{kind}.{name}"] += 1
