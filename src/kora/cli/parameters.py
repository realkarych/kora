import json
import math
from functools import partial

from kora.client.parameters import invalid_numeric_path, numeric_message
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import NumericParameterError as NumericLiteralError
from kora.ir.vcs_ref_json import (
    canonical_bytes,
    parameter_float,
    refuse_constant,
    unique_object,
)

MAX_BYTES = 4_194_304
MAX_DEPTH = 32


class ParameterSyntaxError(ValueError):
    def __init__(self, position: int, rule: str, expected: str, problem: str) -> None:
        self.position = position
        self.message = f"invalid --param #{position}: {problem}"
        self.details = {
            "field_path": f"param[{position}]",
            "rule": rule,
            "expected": expected,
        }
        super().__init__(self.message)


class NumericParameterError(ValueError):
    def __init__(self, path: str, error: NumericLiteralError) -> None:
        super().__init__(str(error))
        self.message = numeric_message(path, error.rule)
        self.details = {
            "field_path": path,
            "rule": error.rule.value,
            "expected": error.expected,
        }


def _integer(position: int, text: str) -> int:
    if len(text) <= 20 and -(2**63) <= (value := int(text)) < 2**63:
        return value
    raise ParameterSyntaxError(
        position,
        "integer_range",
        "signed 64-bit integer",
        "integer must fit in a signed 64-bit value",
    )


def _depth(value: JsonValue, depth: int) -> None:
    if isinstance(value, (dict, list)):
        if depth > MAX_DEPTH:
            raise RecursionError
        for child in value.values() if isinstance(value, dict) else value:
            _depth(child, depth + 1)


def _parameter(position: int, key: str, value: str) -> JsonObject:
    invalid: NumericLiteralError | None = None

    def number(token: str) -> float:
        nonlocal invalid
        try:
            return parameter_float(token)
        except NumericLiteralError as error:
            if invalid is None:
                invalid = error
            return math.nan

    parsed: JsonValue = json.loads(
        value,
        object_pairs_hook=unique_object,
        parse_int=partial(_integer, position),
        parse_float=number,
        parse_constant=refuse_constant,
    )
    _depth(parsed, 1)
    item: JsonObject = {key: parsed}
    if invalid is not None:
        path = invalid_numeric_path(item, "params")
        raise NumericParameterError(path or "params", invalid)
    return item


def trigger_parameters(arguments: tuple[str, ...]) -> JsonObject:
    document: JsonObject = {}
    total = 0
    canonical_size = 2
    for position, argument in enumerate(arguments, 1):
        try:
            total += len(argument.encode("utf-8"))
            if total > MAX_BYTES:
                raise _too_large(position)
            key, separator, value = argument.partition("=")
            if not separator:
                raise ParameterSyntaxError(
                    position,
                    "missing_separator",
                    "KEY=JSON",
                    "missing = (expected KEY=JSON)",
                )
            if not key:
                raise ParameterSyntaxError(
                    position, "empty_key", "nonempty key", "key must not be empty"
                )
            if key in document:
                raise ParameterSyntaxError(
                    position,
                    "duplicate_key",
                    "unique key",
                    "duplicate key (use each key once)",
                )
            item = _parameter(position, key, value)
            canonical_size += len(canonical_bytes(item)) - 2 + int(bool(document))
            if canonical_size > MAX_BYTES:
                raise _too_large(position)
            document.update(item)
        except (ParameterSyntaxError, NumericParameterError):
            raise
        except RecursionError:
            raise ParameterSyntaxError(
                position,
                "nesting_depth",
                "at most 32 levels",
                "nesting exceeds 32 levels",
            ) from None
        except ValueError as error:
            hint = "Check JSON delimiters, commas and brackets."
            if (
                isinstance(error, json.JSONDecodeError)
                and error.msg == "Expecting value"
                and not error.doc[: error.pos].strip()
                and error.doc[error.pos : error.pos + 1].isalpha()
            ):
                hint = "Quote strings like --param 'KEY=\"value\"'."
            raise ParameterSyntaxError(
                position,
                "invalid_json",
                "KEY=JSON value",
                f"value must be valid JSON (expected KEY=JSON). {hint}",
            ) from None
    return document


def _too_large(position: int) -> ParameterSyntaxError:
    return ParameterSyntaxError(
        position, "byte_limit", "at most 4 MiB", "combined parameters exceed 4 MiB"
    )
