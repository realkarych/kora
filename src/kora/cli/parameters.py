import json
from functools import partial
from typing import cast

from kora.client.parameters import numeric_message, parameter_path
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import NumericParameterError as NumericLiteralError
from kora.ir.vcs_ref_json import (
    canonical_bytes,
    parameter_float,
    refuse_constant,
    unique_object,
)

MAX_BYTES = 4_194_304
MAX_DEPTH = 32


class NumericParameterError(ValueError):
    def __init__(self, key: str, error: NumericLiteralError) -> None:
        super().__init__(str(error))
        path = parameter_path("params", key)
        self.message = numeric_message(path, error.rule)
        self.details = {
            "field_path": path,
            "rule": error.rule.value,
            "expected": error.expected,
        }


def _float(key: str, token: str) -> float:
    try:
        return parameter_float(token)
    except NumericLiteralError as error:
        raise NumericParameterError(key, error) from None


def _integer(text: str) -> int:
    if len(text) > 20:
        raise ValueError("parameter integer exceeds its domain")
    value = int(text)
    if not -(2**63) <= value < 2**63:
        raise ValueError("parameter integer exceeds its domain")
    return value


def _depth(value: object, depth: int) -> None:
    if type(value) in (dict, list):
        if depth > MAX_DEPTH:
            raise ValueError("parameter nesting exceeds its domain")
        children = (
            cast(dict[str, object], value).values()
            if type(value) is dict
            else cast(list[object], value)
        )
        for child in children:
            _depth(child, depth + 1)


def trigger_parameters(arguments: tuple[str, ...]) -> JsonObject:
    document: dict[str, object] = {}
    total = 0
    for argument in arguments:
        total += len(argument.encode("utf-8"))
        if total > MAX_BYTES:
            raise ValueError("parameter arguments exceed their domain")
        key, separator, value = argument.partition("=")
        if not separator or not key or key in document:
            raise ValueError("parameter arguments require unique nonempty keys")
        document[key] = json.loads(
            value,
            object_pairs_hook=unique_object,
            parse_int=_integer,
            parse_float=partial(_float, key),
            parse_constant=refuse_constant,
        )
    _depth(document, 0)
    if len(canonical_bytes(cast(JsonObject, document))) > MAX_BYTES:
        raise ValueError("parameters exceed their canonical domain")
    return cast(JsonObject, document)
