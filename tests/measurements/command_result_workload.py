from collections.abc import Callable
from functools import partial

from kora.ir import (
    CommandResultValidationError,
    canonical_command_result,
    command_result_digest,
    parse_command_result,
    parse_command_result_json,
    summarize_command_result,
    verify_command_result_captures,
)
from tests.ir.command_result_cases import (
    dense,
    fixture,
    fixture_bytes,
    forged,
    with_stream,
)
from tests.measurements.artifact_validation_lifetime import run_lifecycle
from tests.measurements.diagnostic_workload import Case


def exercise(case: Case) -> bool:
    try:
        case.action()
    except CommandResultValidationError:
        assert not case.accepted, case.name
        return False
    assert case.accepted, case.name
    return True


def cases() -> tuple[list[Case], dict[str, dict[str, int]]]:
    actions: list[Case] = []
    manifest: dict[str, dict[str, int]] = {}
    for shape, source in (("minimal", fixture()), ("dense", dense())):
        value = parse_command_result(source)
        raw = canonical_command_result(value)
        phases: dict[str, Callable[[], object]] = {
            "native": partial(parse_command_result, source),
            "raw": partial(parse_command_result_json, raw),
            "canonical": partial(canonical_command_result, value),
            "digest": partial(command_result_digest, value),
            "summary": partial(summarize_command_result, value),
        }
        for phase, action in phases.items():
            name = f"command_{shape}_{phase}"
            actions.append(Case(name, action))
            manifest[name] = {"canonical_bytes": len(raw)}
    wire = fixture_bytes()
    raw_cases = (
        ("raw_at", wire + b" " * (1048576 - len(wire)), True),
        ("raw_over", b" " * 1048577, False),
        ("late_failure", wire + b" " * (1048575 - len(wire)) + b"!", False),
        ("depth_over", b"[" * 17 + b"]" * 17, False),
        ("duplicate", wire[:-1] + b',"exit_code":1}', False),
    )
    for label, raw, accepted in raw_cases:
        name = f"command_{label}"
        actions.append(Case(name, partial(parse_command_result_json, raw), accepted))
        manifest[name] = {"raw_bytes": len(raw), "accepted": int(accepted)}
    for label, candidate in (
        ("root_count", {str(index): None for index in range(10000)}),
        ("resources_over", {**fixture(), "resources": [None] * 10000}),
        ("paths_over", {**fixture(), "protected_paths": [None] * 10000}),
        ("repo_over", {**fixture(), "repo": "a" * 1048577}),
        ("count_over", {**fixture(), "duration_ms": 2**63}),
        ("float", {**fixture(), "duration_ms": 1.0}),
    ):
        name = f"command_{label}"
        actions.append(Case(name, partial(parse_command_result, candidate), False))
        manifest[name] = {"accepted": 0}
    unchecked = forged(wire + b"\n")
    actions.append(
        Case("command_forged", partial(canonical_command_result, unchecked), False)
    )
    manifest["command_forged"] = {"accepted": 0}
    for size in (0, 1, 4095, 4096, 4097, 67108864):
        payload = b"a" * size
        value = parse_command_result(with_stream(payload))
        name = f"command_capture_{size}"
        actions.append(
            Case(
                name,
                partial(
                    verify_command_result_captures, value, stdout=payload, stderr=b""
                ),
            )
        )
        manifest[name] = {"capture_bytes": size, "accepted": 1}
    value = parse_command_result(fixture())
    actions.append(
        Case(
            "command_capture_over",
            partial(
                verify_command_result_captures,
                value,
                stdout=b"",
                stderr=b"a" * 67108865,
            ),
            False,
        )
    )
    manifest["command_capture_over"] = {"capture_bytes": 67108865, "accepted": 0}
    return actions, manifest


def lifetime_cases() -> tuple[list[Case], list[Case], dict[str, dict[str, int]]]:
    source = fixture()
    raw = fixture_bytes()
    value = parse_command_result(source)
    successes = [
        Case("native", partial(parse_command_result, source)),
        Case("raw", partial(parse_command_result_json, raw)),
        Case("canonical", partial(canonical_command_result, value)),
        Case("digest", partial(command_result_digest, value)),
        Case("summary", partial(summarize_command_result, value)),
        Case(
            "capture",
            partial(verify_command_result_captures, value, stdout=b"", stderr=b""),
        ),
    ]
    refusals = [
        Case(
            "duplicate",
            partial(parse_command_result_json, raw[:-1] + b',"exit_code":1}'),
            False,
        ),
        Case("unicode", partial(parse_command_result_json, b'"\\ud800"'), False),
        Case(
            "native",
            partial(parse_command_result, {**source, "duration_ms": True}),
            False,
        ),
        Case("shape", partial(parse_command_result, {}), False),
        Case("forged", partial(command_result_digest, forged(raw + b"\n")), False),
        Case(
            "capture",
            partial(verify_command_result_captures, value, stdout=b"a", stderr=b""),
            False,
        ),
    ]
    common = [*successes, *successes, *refusals, *refusals]
    large = dense()
    capture = b"a" * 67108864
    captured = parse_command_result(with_stream(capture))
    stress = [
        Case("dense", partial(parse_command_result, large)),
        Case(
            "capture_cap",
            partial(
                verify_command_result_captures, captured, stdout=capture, stderr=b""
            ),
        ),
        Case(
            "native_over",
            partial(parse_command_result, {**source, "resources": [None] * 1048576}),
            False,
        ),
        Case(
            "late_failure",
            partial(
                parse_command_result_json, raw + b" " * (1048575 - len(raw)) + b"!"
            ),
            False,
        ),
        Case("depth", partial(parse_command_result_json, b"[" * 17 + b"]" * 17), False),
    ]
    manifest = {
        "common": {"successes": 12, "refusals": 12},
        "stress": {
            "dense_canonical_bytes": len(
                canonical_command_result(parse_command_result(large))
            ),
            "capture_bytes": len(capture),
        },
    }
    return common, stress, manifest


if __name__ == "__main__":
    run_lifecycle(lifetime_cases, exercise)
