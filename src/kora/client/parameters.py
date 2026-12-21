import re

PARAMETER_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
NUMBER_RULE = (
    "numeric literal loses precision or exceeds finite float range. "
    "Pass an exact integer without a decimal point or an exact IEEE-754 number."
)


def parameter_path(parent: str, key: str) -> str:
    if PARAMETER_KEY.fullmatch(key) and len(parent) + len(key) < 256:
        return f"{parent}.{key}"
    return parent
