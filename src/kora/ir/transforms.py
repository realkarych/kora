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
        for expression in spec.values():
            paths = references(expression)
            names = {path.split(".")[0] for path in paths}
            if not names.issubset(ports) or len(names) != len(paths):
                raise InvalidTransform("Use distinct declared input ports.")
        return
    if op in ("scatter", "collect", "rank"):
        limit = spec.get("limit")
        if type(limit) is not int or not 1 <= limit <= 64:
            raise InvalidTransform("Use a limit from 1 to 64.")
        if op == "rank":
            if ports != ["items"] or spec.keys() - {
                "limit",
                "score",
                "dedup_by",
                "flatten",
            }:
                raise InvalidTransform("Declare one list to rank.")
            for key in spec.keys() - {"limit"}:
                path_text(spec[key])
            return
        if op == "collect":
            if (
                not (
                    {"limit", "skip_failures"}
                    <= spec.keys()
                    <= {"limit", "skip_failures", "include_indices"}
                )
                or type(spec["skip_failures"]) is not bool
                or ("include_indices" in spec and spec["include_indices"] is not True)
                or ports != ["batch", *(f"item{i}" for i in range(limit))]
            ):
                raise InvalidTransform("Collect the complete mapped batch.")
            return
        if (
            ports != ["items"]
            or not (
                {"limit", "wrapper", "parallel", "skip_failures", "state_key", "key"}
                <= spec.keys()
                <= {
                    "limit",
                    "wrapper",
                    "parallel",
                    "skip_failures",
                    "state_key",
                    "key",
                    "commit_on",
                }
            )
            or (
                "commit_on" in spec
                and (spec["commit_on"] != "run_success" or spec["state_key"] is None)
            )
        ):
            raise InvalidTransform("Use one mapped input and bounded fan out.")
        parallel = spec["parallel"]
        if (
            type(parallel) is not int
            or not 1 <= parallel <= 8
            or type(spec["skip_failures"]) is not bool
        ):
            raise InvalidTransform(
                "Use 1 to 8 concurrent items and a boolean failure policy."
            )
        for key in ("wrapper", "key", "state_key"):
            if key == "state_key" and spec[key] is None:
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", path_text(spec[key])):
                raise InvalidTransform("Declare a bounded field name.")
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


def _batch(op: str, spec: Object, inputs: Object) -> Object:
    limit = cast(int, spec["limit"])
    if op == "collect":
        batch = inputs.get("batch")
        if not isinstance(batch, dict) or len(batch) > limit:
            raise InvalidTransform("invalid_batch")
        results: list[Value] = []
        indices: list[Value] = []
        for i in range(len(batch)):
            slot = f"item{i}"
            if slot in inputs:
                results.append(inputs[slot])
                indices.append(i)
        if len(results) != len(batch) and (not spec["skip_failures"] or not results):
            raise InvalidTransform("item_failure")
        if spec.get("include_indices") is True:
            return {"items": results, "indices": indices}
        return {"items": results}
    rows = _rows(inputs.get("items"))
    if op == "scatter":
        if len(rows) > limit:
            raise InvalidTransform("fan_out_overflow")
        if spec["state_key"] is not None:
            key = path_text(spec["key"])
            if any(
                len(value) > 256 or not value.isprintable()
                for value in _unique(rows, key)
            ):
                raise InvalidTransform("invalid_id")
        return {f"item{i}": row for i, row in enumerate(rows)}
    if "flatten" in spec:
        rows = [
            row
            for group in rows
            for row in _rows(project(group, path_text(spec["flatten"])))
        ]

    def score(row: Value) -> float:
        value = project(row, path_text(spec["score"]))
        if type(value) not in (int, float) or not math.isfinite(cast(float, value)):
            raise InvalidTransform("invalid_score")
        return cast(float, value)

    if "score" in spec:
        rows = sorted(rows, key=score, reverse=True)
    if "dedup_by" in spec:
        dedup: Object = {}
        for item in rows:
            dedup.setdefault(_id(item, path_text(spec["dedup_by"])), item)
        rows = list(dedup.values())
    return {"items": rows[:limit]}


def transform(op: str, spec: Object, ports: list[str], inputs: Object) -> Object:
    validate_spec(op, spec, ports)
    if op in ("scatter", "collect", "rank"):
        return _batch(op, spec, inputs)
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
        if len(output) > (MAX_BYTES if op == "collect" else MAX_OUTPUT):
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
