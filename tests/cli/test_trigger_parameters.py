import json
import math
from typing import cast

import pytest

from kora.cli.parameters import (
    MAX_BYTES,
    NumericParameterError,
    ParameterSyntaxError,
    trigger_parameters,
)
from tests.cli.process import kora


def test_trigger_parameter_grammar_preserves_original_values() -> None:
    arguments = (
        'literal.key={"text":"a=b\\u0000é","values":[1,1.0,-0.0,true,null]}',
        "integer=9007199254740993",
        "numbers=[0.1,1.5,9007199254740992.0,9.007199254740994e15]",
    )

    result = trigger_parameters(arguments)

    nested = cast(dict[str, object], result["literal.key"])
    values = cast(list[object], nested["values"])
    assert nested["text"] == "a=b\x00é"
    assert type(values[0]) is int
    assert type(values[1]) is float
    assert math.copysign(1, cast(float, values[2])) == -1
    assert values[3:] == [True, None]
    assert result["integer"] == 9_007_199_254_740_993
    assert type(result["integer"]) is int
    numbers = result["numbers"]
    assert numbers == [0.1, 1.5, 9_007_199_254_740_992.0, 9_007_199_254_740_994.0]
    assert isinstance(numbers, list)
    assert all(type(n) is float for n in numbers)


@pytest.mark.parametrize(
    "arguments",
    [
        ("=1",),
        ("x",),
        ("x=hello",),
        ("x=1", "x=2"),
        ('x={"a":1,"a":2}',),
        ("x=NaN",),
        ("x=1e999",),
        ("x=9007199254740993.0",),
        ("x=-9007199254740993.0",),
        ("x=9007199254740992.5",),
        ('x={"counts":[9.007199254740993e15]}',),
        ("x=1e25",),
        ("x=1.0000000000000001",),
        ("x=1e-400",),
        ("x=9223372036854775808",),
        ('x="\\ud800"',),
        ("x=" + "[" * 33 + "0" + "]" * 33,),
    ],
)
def test_trigger_parameter_grammar_refuses_before_transport(
    arguments: tuple[str, ...],
) -> None:
    with pytest.raises((ValueError, RecursionError)):
        trigger_parameters(arguments)


def test_float_token_limit_and_extreme_exponents_preserve_exact_zero() -> None:
    maximum = "1." + "0" * 1022
    exponent = "9" * 1000

    parsed = trigger_parameters(("count=" + maximum, "zero=-0e+" + exponent))
    with pytest.raises(ValueError, match="too long"):
        trigger_parameters(("count=" + maximum + "0",))
    with pytest.raises(ValueError, match="underflows"):
        trigger_parameters(("tiny=1e-" + exponent,))

    assert parsed["count"] == 1.0
    assert type(parsed["count"]) is float
    assert math.copysign(1, cast(float, parsed["zero"])) == -1


@pytest.mark.asyncio
async def test_lossy_trigger_and_schedule_arguments_fail_before_client_setup() -> None:
    common = [
        "--namespace",
        "default",
        "--json",
        "--param",
        "ledger=9007199254740993.0",
    ]
    schedule = [
        "schedule",
        "set",
        "report",
        "--graph-version",
        "gv_" + "0" * 26,
        "--day",
        "fri",
        "--time",
        "09:00",
        "--timezone",
        "UTC",
    ]

    trigger = await kora(["trigger", "report", *common], {})
    scheduled = await kora([*schedule, *common], {})

    for result in (trigger, scheduled):
        assert (result.code, result.stderr) == (2, b"")
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "API003"
        assert error["details"] == {
            "field_path": "params.ledger",
            "rule": "number_precision",
            "expected": "number preserving integer precision",
        }
        assert "params.ledger" in error["message"]
        assert "precision" in error["message"]
        assert "9007199254740993" not in str(error)


@pytest.mark.asyncio
async def test_overflow_names_only_a_safe_parameter() -> None:
    args = ["trigger", "report", "--param"]

    named = await kora([*args, "ledger=1e400"], {})
    unsafe = await kora([*args, "private\x1b[31m=1e400"], {})
    machine = await kora([*args, "private\x1b[31m=1e400", "--json"], {})

    assert named.code == unsafe.code == machine.code == 2
    assert b"params.ledger" in named.stderr
    assert b"number_range" in named.stderr
    assert b"finite float range" in named.stderr
    assert b"exact integer" in named.stderr
    assert b"1e400" not in named.stderr + unsafe.stderr
    assert b"private" not in unsafe.stderr
    assert machine.stderr == b""
    assert json.loads(machine.stdout)["error"]["details"] == {
        "field_path": "params",
        "rule": "number_range",
        "expected": "finite number within double range",
    }
    assert b"private" not in machine.stdout
    assert b"1e400" not in machine.stdout


def test_parameter_syntax_reports_position_without_disclosing_input() -> None:
    cases = [
        ("private", "missing_separator"),
        ('private=["value"', "invalid_json"),
        ('private={"value":1', "invalid_json"),
        ("=private", "empty_key"),
        ("first=1", "duplicate_key"),
        ("private=9223372036854775808", "integer_range"),
        ("private=" + "[" * 33 + "]" * 33, "nesting_depth"),
        ("private=" + "x" * MAX_BYTES, "byte_limit"),
    ]
    failures: list[ParameterSyntaxError] = []

    for argument, _ in cases:
        with pytest.raises(ParameterSyntaxError) as caught:
            trigger_parameters(("first=1", argument))
        failures.append(caught.value)

    for (_, rule), failure in zip(cases, failures, strict=True):
        assert failure.position == 2
        assert failure.details["field_path"] == "param[2]"
        assert failure.details["rule"] == rule
        assert "private" not in failure.message
        assert "first" not in failure.message
        if rule == "invalid_json":
            assert "brackets" in failure.message
            assert "quote" not in failure.message.lower()


def test_numeric_paths_stop_at_unsafe_and_overlong_keys() -> None:
    number = "9007199254740993.0"
    inputs = [
        'incidents=[{"incident_id":1},{"incident_id":' + number + "}]",
        'incidents=[{"unsafe-key":{"private":' + number + "}}]",
        'incidents=[{"' + "x" * 65 + '":{"private":' + number + "}}]",
    ]
    errors: list[NumericParameterError] = []

    for argument in inputs:
        with pytest.raises(NumericParameterError) as caught:
            trigger_parameters((argument,))
        errors.append(caught.value)

    assert [error.details["field_path"] for error in errors] == [
        "params.incidents[1].incident_id",
        "params.incidents[0]",
        "params.incidents[0]",
    ]
    for error in errors:
        assert "private" not in error.message
        assert number not in error.message


@pytest.mark.asyncio
async def test_trigger_and_schedule_report_safe_json_usage_errors() -> None:
    schedule = [
        "schedule",
        "set",
        "report",
        "--namespace",
        "default",
        "--graph-version",
        "gv_" + "0" * 26,
        "--day",
        "fri",
        "--time",
        "09:00",
        "--json",
    ]
    timezones = ("Europe/Nowhere", "", "private" + "x" * 122)
    params = ["--param", "first=1", "--param", "private=unquoted"]

    trigger = await kora(["trigger", "report", *params, "--json"], {})
    scheduled = await kora([*schedule, "--timezone", "Europe/Nowhere", *params], {})
    zones = [await kora([*schedule, "--timezone", zone], {}) for zone in timezones]
    version = await kora(
        ["trigger", "report", "--graph-version", "private", "--json"], {}
    )

    for result in (trigger, scheduled, *zones, version):
        assert (result.code, result.stderr) == (2, b"")
        assert json.loads(result.stdout)["error"]["code"] == "API003"
        for secret in (b"private", b"unquoted", b"Nowhere"):
            assert secret not in result.stdout
    for result in (trigger, scheduled):
        error = json.loads(result.stdout)["error"]
        assert error["details"] == {
            "field_path": "param[2]",
            "rule": "invalid_json",
            "expected": "KEY=JSON value",
        }
        assert "--param #2" in error["message"]
        assert """--param 'KEY="value"'""" in error["message"]
    for result in zones:
        assert json.loads(result.stdout)["error"]["details"] == {
            "field_path": "timezone",
            "rule": "invalid_timezone",
            "expected": "valid IANA timezone",
        }
    assert json.loads(version.stdout)["error"]["details"]["rule"] == "invalid_version"


@pytest.mark.asyncio
async def test_nested_duplicate_names_identify_the_parameter_without_its_contents() -> (
    None
):
    command = [
        "trigger",
        "report",
        "--param",
        'items=[{"a":1},{"a":2}]',
        "--param",
        r'private={"list":[{"secret":"canary","secr\u0065t":2}]}',
    ]

    human = await kora(command, {})
    machine = await kora([*command, "--json"], {})

    assert human.code == machine.code == 2
    assert human.stdout == machine.stderr == b""
    assert b"--param #2" in human.stderr
    assert b"duplicate key" in human.stderr
    assert b"once per JSON object" in human.stderr
    error = json.loads(machine.stdout)["error"]
    assert error["code"] == "API003"
    assert error["details"] == {
        "field_path": "param[2]",
        "rule": "duplicate_key",
        "expected": "unique keys within each JSON object",
    }
    for marker in (b"private", b"secret", b"canary"):
        assert marker not in human.stderr + machine.stdout
