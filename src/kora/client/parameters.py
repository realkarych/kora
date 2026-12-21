import re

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
