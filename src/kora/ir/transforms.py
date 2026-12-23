import json
import math
import os
import re
import sys
from collections import Counter
from typing import TypeAlias, cast

Value: TypeAlias = None | str | bool | int | float | list["Value"] | dict[str, "Value"]
Object: TypeAlias = dict[str, Value]
PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
MAX_BYTES = 1024 * 1024
MAX_OUTPUT = 256 * 1024


class InvalidTransform(ValueError):
    pass


class InvalidProjectField(InvalidTransform):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def path_text(value: Value) -> str:
    if not isinstance(value, str) or len(value) > 4096 or not PATH.fullmatch(value):
        raise InvalidTransform("Use a dotted object path.")
    return value


def project(value: Value, path: str) -> Value:
    for key in path_text(path).split("."):
        if not isinstance(value, dict) or key not in value:
            raise InvalidTransform("missing_field")
        value = value[key]
    return value


def strings(value: Value) -> list[str]:
    if not isinstance(value, list) or not value:
        raise InvalidTransform("Expected a nonempty list of paths.")
    return [path_text(item) for item in value]


def references(expression: Value) -> list[str]:
    if isinstance(expression, str):
        return [path_text(expression)]
    if isinstance(expression, dict):
        if expression.keys() == {"literal"}:
            return []
        if expression.keys() == {"coalesce"}:
            return strings(expression["coalesce"])
    raise InvalidTransform("Use a port path, literal or coalesce expression.")


def validate_spec(op: str, spec: Object, ports: list[str]) -> None:
    if not ports or len(ports) != len(set(ports)):
        raise InvalidTransform("Declare distinct input ports.")
    if op == "project":
        if not spec or len(spec) > 128:
            raise InvalidTransform("Declare 1 to 128 project fields.")
        for field, expression in spec.items():
            try:
                paths = references(expression)
            except InvalidTransform as error:
                raise InvalidProjectField(field, str(error)) from None
            names = {path.split(".")[0] for path in paths}
            if not names.issubset(ports) or len(names) != len(paths):
                raise InvalidProjectField(field, "Use distinct declared input ports.")
        return
    mode = spec.get("mode")
    if op == "merge":
        keys = {"field", "dedup_by", "coverage", "id", "group_count", "distinct_count"}
        if mode not in ("concat", "union", "intersect"):
            raise InvalidTransform("Choose concat, union or intersect.")
        if "coverage" in spec and (spec["coverage"] not in ports or len(ports) < 2):
            raise InvalidTransform("Coverage needs a separate reference list port.")
        if "id" in spec and "coverage" not in spec:
            raise InvalidTransform("Use id with coverage.")
        if spec.get("field", "items") in ("group_count", "distinct_count"):
            raise InvalidTransform("Use a distinct list field.")
    elif op == "compare" and mode == "sets" and len(ports) == 2:
        keys = {"id"}
    elif op == "compare" and mode == "winner" and len(ports) >= 2:
        keys = {"score"}
    else:
        raise InvalidTransform("Use project, merge or compare (sets or winner).")
    if not spec.keys() <= keys | {"mode"}:
        raise InvalidTransform("Unsupported operation option.")
    for name in spec.keys() - {"mode"}:
        path_text(spec[name])


def _id(value: Value, key: str) -> str:
    if isinstance(value, dict):
        value = project(value, key)
    if not isinstance(value, str) or not value:
        raise InvalidTransform("invalid_id")
    return value


def _rows(value: Value) -> list[Value]:
    if not isinstance(value, list):
        raise InvalidTransform("expected_list")
    return value


def _unique(rows: list[Value], key: str) -> set[str]:
    ids = {_id(item, key) for item in rows}
    if len(ids) != len(rows):
        raise InvalidTransform("duplicate_id")
    return ids


def _merge(inputs: Object, spec: Object, ports: list[str]) -> Object:
    coverage = spec.get("coverage")
    groups = [_rows(inputs[name]) for name in ports if name != coverage]
    rows = [row for group in groups for row in group]
    if isinstance(coverage, str):
        key = path_text(spec.get("id", "id"))
        expected = _unique(_rows(inputs[coverage]), key)
        actual = _unique(rows, key)
        if actual - expected:
            raise InvalidTransform("unknown_id")
        if expected - actual:
            raise InvalidTransform("missing_id")
    key = spec.get("dedup_by")

    def identity(row: Value) -> str:
        if isinstance(key, str):
            return _id(row, key)
        return json.dumps(row, sort_keys=True, allow_nan=False)

    if spec["mode"] != "concat" or key is not None:
        unique: dict[str, Value] = {}
        for row in rows:
            unique.setdefault(identity(row), row)
        if spec["mode"] == "intersect":
            common = set(unique)
            for group in groups:
                common.intersection_update(map(identity, group))
            rows = [row for name, row in unique.items() if name in common]
        else:
            rows = list(unique.values())
    result: Object = {path_text(spec.get("field", "items")): rows}
    if "distinct_count" in spec:
        key = path_text(spec["distinct_count"])
        result["distinct_count"] = len({_id(row, key) for row in rows})
    if "group_count" in spec:
        key = path_text(spec["group_count"])
        counts = Counter(_id(row, key) for row in rows)
        result["group_count"] = {name: count for name, count in counts.items()}
    return result


def transform(op: str, spec: Object, ports: list[str], inputs: Object) -> Object:
    validate_spec(op, spec, ports)
    if not inputs.keys() <= set(ports):
        raise InvalidTransform("unknown_input")
    if op == "project":
        result: Object = {}
        remaining = MAX_OUTPUT
        for key, expression in spec.items():
            paths = references(expression)
            if isinstance(expression, dict) and "literal" in expression:
                result[key] = expression["literal"]
                continue
            active = [path for path in paths if path.split(".")[0] in inputs]
            if len(active) != 1:
                raise InvalidTransform("expected_one_active_input")
            value = project(inputs, active[0])
            remaining -= len(
                json.dumps(
                    value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode()
            )
            if remaining < 0:
                raise InvalidTransform("output_too_large")
            result[key] = value
        return result
    if inputs.keys() != set(ports):
        raise InvalidTransform("missing_input")
    if op == "merge":
        return _merge(inputs, spec, ports)
    if spec["mode"] == "winner":
        scores: dict[str, int | float] = {}
        for port in ports:
            value = inputs[port]
            if isinstance(value, dict):
                value = project(value, path_text(spec.get("score", "score")))
            if (
                not isinstance(value, int | float)
                or isinstance(value, bool)
                or (isinstance(value, float) and not math.isfinite(value))
            ):
                raise InvalidTransform("expected_score")
            scores[port] = value
        winner = max(ports, key=scores.__getitem__)
        return {"winner": winner, "score": scores[winner]}
    key = path_text(spec.get("id", "id"))
    left, right = (_unique(_rows(inputs[port]), key) for port in ports)
    return {
        "both": [*sorted(left & right)],
        "left_only": [*sorted(left - right)],
        "right_only": [*sorted(right - left)],
        "conflicts": [
            {"id": name, "source": ports[0] if name in left else ports[1]}
            for name in sorted(left ^ right)
        ],
    }


def _main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return 65
        request = cast(Object, json.loads(raw))
        op, spec, inputs = request["op"], request["spec"], request["inputs"]
        if (
            not isinstance(op, str)
            or not isinstance(spec, dict)
            or not isinstance(inputs, dict)
        ):
            return 65
        result = transform(op, spec, strings(request["ports"]), inputs)
        output = json.dumps(
            result,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(output) > MAX_OUTPUT:
            return 65
    except InvalidTransform as error:
        return {"missing_id": 69, "duplicate_id": 68, "unknown_id": 67}.get(
            str(error), 65
        )
    except (ValueError, TypeError, KeyError, RecursionError):
        return 65
    os.umask(0o077)
    with open("report.json", "xb") as stream:
        stream.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
