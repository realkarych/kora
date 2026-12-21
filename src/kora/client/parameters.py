import math
import re

from kora.ir.json import JsonValue
from kora.ir.parameter_issue import ParameterRule

PARAMETER_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def numeric_message(path: str, rule: ParameterRule | None = None) -> str:
    if rule is ParameterRule.NUMBER_PRECISION:
        reason = f"{rule}: numeric literal loses integer precision"
    elif rule is ParameterRule.NUMBER_RANGE:
        reason = f"{rule}: number exceeds the token limit or finite float range"
    else:
        reason = "numeric literal loses precision or exceeds finite float range"
    return (
        f"{path}: {reason}. Pass an exact integer without a decimal point "
        "or an exact IEEE-754 double-precision number."
    )


def parameter_path(parent: str, key: str) -> str:
    if PARAMETER_KEY.fullmatch(key) and len(parent) + len(key) < 256:
        return f"{parent}.{key}"
    return parent


def invalid_numeric_path(value: JsonValue, path: str) -> str | None:
    if isinstance(value, float) and math.isnan(value):
        return path
    if isinstance(value, dict):
        for key, child in value.items():
            next_path = parameter_path(path, key)
            found = invalid_numeric_path(child, next_path)
            if found is not None:
                return path if next_path == path else found
    if isinstance(value, list):
        for index, child in enumerate(value):
            indexed = f"{path}[{index}]"
            bounded = index <= 999999 and len(indexed) <= 256
            found = invalid_numeric_path(child, indexed if bounded else path)
            if found is not None:
                return found if bounded else path
    return None
