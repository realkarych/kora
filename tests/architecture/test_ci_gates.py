import os
import subprocess
from pathlib import Path

import pytest

from scripts.ci.lane_limits import FALLBACK_LANES
from scripts.ci.lane_plan import (
    LOCAL_RUNTIME_LAUNCH_LANES,
    MACOS_ONLY_LAUNCH_LANES,
    local_runtime_launch_lanes,
)
from tests.support.workflows import table, workflow_document

ROOT = Path(__file__).resolve().parents[2]
GATES = ROOT / "scripts/ci/require_outcomes.sh"
OUTCOMES = ("success", "failure", "cancelled", "skipped", "true", "false", "")
REQUIREMENTS = {
    "FIRST_OUTCOME": "success",
    "SECOND_RESULT": "success",
    "PROOF_VERIFIED": "true",
    "WORKFLOW_CANCELLED": "false",
}
COMPLETION_FIELDS = (
    "DEPENDENCIES_OUTCOME",
    "PREPARATION_OUTCOME",
    "TEARDOWN_OUTCOME",
    "FRONTEND_OUTCOME",
    "STATIC_OUTCOME",
    "TESTS_OUTCOME",
    "UPLOAD_OUTCOME",
    "DISTRIBUTIONS_OUTCOME",
    "FINAL_SYNC_OUTCOME",
    "PI_SDK_STAGE_OUTCOME",
)
WITHOUT_FIXTURES = {"PREPARATION_OUTCOME": "skipped", "TEARDOWN_OUTCOME": "skipped"}
WITHOUT_STATIC_CHECKS = {"STATIC_OUTCOME": "skipped"}
TESTS_ONLY = {**WITHOUT_FIXTURES, **WITHOUT_STATIC_CHECKS}
WITHOUT_TESTS = {"TESTS_OUTCOME": "skipped", "UPLOAD_OUTCOME": "skipped"}
LINUX = "ubuntu-24.04"
MACOS = "macos-15"
LANE_OUTCOMES = {
    "general-1": TESTS_ONLY,
    "general-8": TESTS_ONLY,
    "general-10": TESTS_ONLY,
    "general-20": TESTS_ONLY,
    f"general-{FALLBACK_LANES}": TESTS_ONLY,
    "storage": TESTS_ONLY,
    "storage-source": TESTS_ONLY,
    "storage-installed-2": TESTS_ONLY,
    "worker-graphs": TESTS_ONLY,
    "local-runtime": WITHOUT_STATIC_CHECKS,
    "local-runtime-2": WITHOUT_STATIC_CHECKS,
    **dict.fromkeys(local_runtime_launch_lanes(MACOS), TESTS_ONLY),
    "static-checks": {**WITHOUT_FIXTURES, **WITHOUT_TESTS},
    "type-checks": {**WITHOUT_FIXTURES, **WITHOUT_TESTS, **WITHOUT_STATIC_CHECKS},
}
PLATFORM_LANES = tuple(
    (platform, lane)
    for platform in (LINUX, MACOS)
    for lane in LANE_OUTCOMES
    if lane
    not in (
        *MACOS_ONLY_LAUNCH_LANES,
        "storage-installed-2",
        "storage-source",
        "type-checks",
    )
    or platform == MACOS
)
UNPLANNED_LANES = (
    "general-0",
    f"general-{FALLBACK_LANES + 1}",
    "general-01",
    "general-",
    "conformance",
    "static",
    "static-checks-1",
    "local-runtime-launch",
    "local-runtime-launch-6",
    "local-runtime-pi",
    "worker-graphs-2",
)
SCAFFOLD_JOIN_FIELDS = (
    "PLAN_RESULT",
    "LANES_RESULT",
    "MACOS_STORAGE_PREPARATION_RESULT",
    "MACOS_LANES_RESULT",
    "MACOS_GENERAL_LANES_RESULT",
    "DEPENDENCIES_OUTCOME",
    "DOWNLOAD_OUTCOME",
    "VERIFICATION_OUTCOME",
)
SCAFFOLD_REVISION = "1" * 40
SCAFFOLD_REQUESTED_REVISION = "2" * 40
SCAFFOLD_IDENTITY = {
    "KORA_SCAFFOLD_RUN": "123",
    "KORA_SCAFFOLD_ATTEMPT": "2",
    "KORA_WORKFLOW_REVISION": SCAFFOLD_REVISION,
    "KORA_REQUESTED_REVISION": SCAFFOLD_REQUESTED_REVISION,
}
MACOS_OFFLINE_BUILD = f"123:2:{SCAFFOLD_REVISION}:{SCAFFOLD_REQUESTED_REVISION}"
SCOPE = {"SCOPE_RESULT": "success", "SCOPE_VERIFIED": "true"}
SCAFFOLD_SUCCESS = {
    **SCOPE,
    **SCAFFOLD_IDENTITY,
    **dict.fromkeys(SCAFFOLD_JOIN_FIELDS, "success"),
    "FOCUSED_OUTCOME": "skipped",
    "MACOS_OFFLINE_BUILD": MACOS_OFFLINE_BUILD,
    "MACOS_TYPE_CHECKS": f"pyright:{MACOS_OFFLINE_BUILD}",
    "WORKFLOW_CANCELLED": "false",
    "FULL_SCOPE": "true",
    "EVENT_NAME": "schedule",
}
CEL_SUCCESS = {
    **SCOPE,
    "FULL_SCOPE": "true",
    "SCAFFOLD_RESULT": "success",
    "SCAFFOLD_VERIFIED": "true",
    "CEL_RESULT": "success",
    "CEL_VERIFIED": "true",
    "SOURCE_REVISION_OUTCOME": "success",
    "CEL_LIFETIME_DOWNLOAD_OUTCOME": "success",
    "CEL_COST_DOWNLOAD_OUTCOME": "success",
    "CEL_INVENTORY_OUTCOME": "success",
    "WORKFLOW_CANCELLED": "false",
}
EDITORIAL_INPUTS = {
    "scaffold-evidence": (
        *SCOPE,
        "FULL_SCOPE",
        *SCAFFOLD_JOIN_FIELDS,
        "WORKFLOW_CANCELLED",
    ),
    "cel-measurements": tuple(CEL_SUCCESS),
    "browser": (
        *SCOPE,
        "FULL_SCOPE",
        "BROWSER_PNPM_RESULT",
        "BROWSER_RESULT",
        "CANCELLED",
    ),
}
GateCase = tuple[str | None, str | None, dict[str, str | None]]


def run_gate(
    arguments: list[str], values: dict[str, str | None], output: Path
) -> subprocess.CompletedProcess[bytes]:
    environment = {
        name: value for name, value in os.environ.items() if name not in values
    }
    environment.update(
        {name: value for name, value in values.items() if value is not None}
    )
    environment["GITHUB_OUTPUT"] = str(output)
    environment["GITHUB_STEP_SUMMARY"] = str(output.with_suffix(".md"))
    return subprocess.run(
        ["/bin/bash", str(GATES), *arguments],
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )


def recorded(output: Path) -> str:
    return output.read_text() if output.exists() else ""


def requirement_arguments() -> list[str]:
    return [f"{name}={value}" for name, value in REQUIREMENTS.items()]


@pytest.mark.parametrize("mode", ["check", "verify"])
def test_outcome_gate_accepts_complete_success(tmp_path: Path, mode: str) -> None:
    output = tmp_path / "output"

    result = run_gate([mode, *requirement_arguments()], {**REQUIREMENTS}, output)

    assert result.returncode == 0, result.stderr
    assert recorded(output) == ("verified=true\n" if mode == "verify" else "")


@pytest.mark.parametrize("mode", ["check", "verify"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        (field, value)
        for field, expected in REQUIREMENTS.items()
        for value in (*OUTCOMES, None)
        if value != expected
    ],
)
def test_outcome_gate_refuses_every_other_or_missing_outcome(
    tmp_path: Path, mode: str, field: str, value: str | None
) -> None:
    output = tmp_path / "output"

    result = run_gate(
        [mode, *requirement_arguments()], {**REQUIREMENTS, field: value}, output
    )

    assert result.returncode != 0
    assert recorded(output) == ""


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["check"],
        ["verify"],
        ["check", "FIRST_OUTCOME"],
        ["check", "=success"],
        ["check", "first_outcome=success"],
        ["check", "FIRST-OUTCOME=success"],
        ["require", "FIRST_OUTCOME=success"],
        ["browser", "FIRST_OUTCOME=success"],
    ],
)
def test_outcome_gate_refuses_malformed_requirements(
    tmp_path: Path, arguments: list[str]
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **REQUIREMENTS,
        "first_outcome": "success",
        "BROWSER_PNPM_RESULT": "success",
        "BROWSER_RESULT": "success",
        "FULL_SCOPE": "true",
        "CANCELLED": "false",
        **SCOPE,
    }

    result = run_gate(arguments, values, output)

    assert result.returncode != 0
    assert recorded(output) == ""


def lane_gate(platform: str | None, lane: str | None) -> str:
    if (
        platform == MACOS
        and lane
        and (lane.startswith("general-") or lane == "worker-graphs")
    ):
        return "macos-general"
    return "scaffold-lane"


def expected_lane_outcomes(platform: str, lane: str) -> dict[str, str]:
    if lane_gate(platform, lane) == "macos-general":
        return {
            "DEPENDENCIES_OUTCOME": "success",
            "FRONTEND_OUTCOME": "success",
            "TESTS_OUTCOME": "success",
            "PRESERVE_OUTCOME": "skipped" if lane == "worker-graphs" else "success",
            "UPLOAD_OUTCOME": "success",
            "FINAL_SYNC_OUTCOME": "success",
            "WORKFLOW_CANCELLED": "false",
        }
    return {
        **dict.fromkeys(COMPLETION_FIELDS, "success"),
        **LANE_OUTCOMES[lane],
        **(
            {
                "SOURCE_OUTCOME": "success" if lane == "static-checks" else "skipped",
                "PRESERVE_OUTCOME": "success"
                if lane.startswith("general-")
                else "skipped",
            }
            if platform == LINUX
            else {
                "TYPE_CHECKS_OUTCOME": "success" if lane == "type-checks" else "skipped"
            }
        ),
        "FRONTEND_OUTCOME": (
            "skipped"
            if platform == MACOS
            and lane
            in ("local-runtime", "local-runtime-2", "storage-source", "type-checks")
            else "success"
        ),
        **(
            {"FRONTEND_PREPARATION_OUTCOME": "success"}
            if platform == MACOS and lane in ("storage", "storage-installed-2")
            else {}
        ),
        "DISTRIBUTIONS_OUTCOME": "success" if lane == "static-checks" else "skipped",
        "PI_SDK_STAGE_OUTCOME": (
            "success" if lane in local_runtime_launch_lanes(platform) else "skipped"
        ),
        "WORKFLOW_CANCELLED": "false",
    }


def lane_completion_cases() -> dict[str, GateCase]:
    cases: dict[str, GateCase] = {}
    for platform, lane in PLATFORM_LANES:
        complete = expected_lane_outcomes(platform, lane)
        for field, expected in complete.items():
            outcomes = (
                ("true", "", None)
                if field == "WORKFLOW_CANCELLED"
                else ("success", "failure", "cancelled", "skipped", "", None)
            )
            for outcome in outcomes:
                if outcome != expected:
                    label = repr(outcome)
                    cases[f"{platform}-{lane}-{field}-{label}"] = (
                        platform,
                        lane,
                        {**complete, field: outcome},
                    )
    for lane in (*UNPLANNED_LANES, "", None):
        cases[f"unplanned-{lane}-profile"] = (
            LINUX,
            lane,
            {**expected_lane_outcomes(LINUX, "general-1")},
        )
    for platform in ("unknown", "", None):
        cases[f"unplanned-{platform}-platform"] = (
            platform,
            LOCAL_RUNTIME_LAUNCH_LANES[1],
            {**expected_lane_outcomes(MACOS, LOCAL_RUNTIME_LAUNCH_LANES[1])},
        )
    return cases


LANE_COMPLETION_CASES = lane_completion_cases()


@pytest.mark.parametrize(
    ("platform", "lane", "outcomes"),
    list(LANE_COMPLETION_CASES.values()),
    ids=list(LANE_COMPLETION_CASES),
)
def test_lane_completion_rejects_every_incomplete_outcome(
    tmp_path: Path,
    platform: str | None,
    lane: str | None,
    outcomes: dict[str, str | None],
) -> None:
    values: dict[str, str | None] = {
        **outcomes,
        "KORA_SCAFFOLD_OS": platform,
        "KORA_SCAFFOLD_PYTHON": (
            "3.11.18"
            if platform == MACOS
            or lane
            in (
                "local-runtime",
                "local-runtime-2",
                "worker-graphs",
                "storage-source",
                "storage-installed-2",
            )
            else None
        ),
        "KORA_SCAFFOLD_LANE": lane,
    }
    versions = (
        ("3.11.18", "3.15.3")
        if platform == LINUX
        and lane in ("local-runtime", "local-runtime-2", "worker-graphs")
        else (values["KORA_SCAFFOLD_PYTHON"],)
    )

    results = [
        run_gate(
            [lane_gate(platform, lane)],
            {**values, "KORA_SCAFFOLD_PYTHON": python},
            tmp_path / "output",
        )
        for python in versions
    ]

    assert all(result.returncode != 0 for result in results)


@pytest.mark.parametrize(
    ("system", "python", "admitted"),
    [
        (LINUX, "3.11.18", True),
        (LINUX, "3.15.3", True),
        (LINUX, "3.14.0", False),
        (LINUX, None, False),
        (MACOS, "3.11.18", True),
        (MACOS, "3.15.3", False),
        (MACOS, None, False),
    ],
)
@pytest.mark.parametrize("lane", ["local-runtime-2", "worker-graphs"])
def test_runtime_and_worker_lanes_require_a_supported_environment(
    tmp_path: Path, system: str, python: str | None, admitted: bool, lane: str
) -> None:
    values = {
        **expected_lane_outcomes(system, lane),
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": lane,
    }

    result = run_gate([lane_gate(system, lane)], values, tmp_path / "output")

    assert (result.returncode == 0) is admitted


@pytest.mark.parametrize("upload", ["success", "skipped"])
def test_penultimate_general_lane_requires_uploaded_evidence(
    tmp_path: Path, upload: str
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(LINUX, "general-1"),
        "KORA_SCAFFOLD_OS": LINUX,
        "KORA_SCAFFOLD_LANE": f"general-{FALLBACK_LANES - 1}",
        "UPLOAD_OUTCOME": upload,
    }

    result = run_gate(["scaffold-lane"], values, tmp_path / "output")

    assert (result.returncode == 0) is (upload == "success")


@pytest.mark.parametrize("upload", ["success", "skipped"])
@pytest.mark.parametrize("number", range(24, 46))
@pytest.mark.parametrize(
    ("system", "python", "limit"),
    [
        (LINUX, "3.11.18", 44),
        (LINUX, "3.15.3", 44),
        (LINUX, "3.14.0", 26),
        (MACOS, "3.11.18", 30),
    ],
)
def test_general_lane_requires_its_environment_limit_and_uploaded_evidence(
    tmp_path: Path, system: str, python: str, limit: int, number: int, upload: str
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(system, "general-1"),
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": f"general-{number}",
        "UPLOAD_OUTCOME": upload,
    }

    result = run_gate([lane_gate(system, "general-1")], values, tmp_path / "output")

    assert (result.returncode == 0) is (number <= limit and upload == "success")


@pytest.mark.parametrize(
    ("system", "python"),
    [(LINUX, "3.11.18"), (LINUX, "3.15.3"), (MACOS, "3.15.3"), (MACOS, "")],
)
@pytest.mark.parametrize("lane", ["storage-source", "type-checks"])
def test_only_macos_python_floor_has_the_separate_jobs(
    tmp_path: Path, system: str, python: str, lane: str
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(system, lane),
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": lane,
    }

    result = run_gate(["scaffold-lane"], values, tmp_path / "output")

    assert result.returncode != 0


@pytest.mark.parametrize(
    ("system", "python"),
    [(LINUX, "3.11.18"), (MACOS, "3.15.3"), (MACOS, "")],
)
@pytest.mark.parametrize("lane", MACOS_ONLY_LAUNCH_LANES)
def test_macos_launcher_guard_refuses_every_other_environment(
    tmp_path: Path, system: str, python: str, lane: str
) -> None:
    result = run_gate(
        ["scaffold-lane"],
        {
            **expected_lane_outcomes(MACOS, lane),
            "KORA_SCAFFOLD_OS": system,
            "KORA_SCAFFOLD_PYTHON": python,
            "KORA_SCAFFOLD_LANE": lane,
        },
        tmp_path / "output",
    )

    assert result.returncode != 0


@pytest.mark.parametrize("tests", ["success", "skipped", "failure", "cancelled"])
@pytest.mark.parametrize("upload", ["success", "skipped", "failure", "cancelled"])
@pytest.mark.parametrize(
    ("system", "python", "expected"),
    [
        (LINUX, "3.11.18", "success"),
        (LINUX, "3.15.3", "skipped"),
        (MACOS, "3.11.18", "skipped"),
    ],
)
def test_static_checks_require_storage_tests_and_upload_only_on_linux_python_floor(
    tmp_path: Path, system: str, python: str, expected: str, tests: str, upload: str
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(system, "static-checks"),
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": "static-checks",
        "TESTS_OUTCOME": tests,
        "UPLOAD_OUTCOME": upload,
    }

    result = run_gate(["scaffold-lane"], values, tmp_path / "output")

    assert (result.returncode == 0) is (tests == upload == expected)


@pytest.mark.parametrize(
    ("system", "python", "admitted"),
    [
        (LINUX, "3.11.18", True),
        (LINUX, "3.15.3", False),
        (MACOS, "3.11.18", True),
        (MACOS, "3.15.3", False),
    ],
)
def test_extra_installed_storage_guard_requires_python_floor(
    tmp_path: Path, system: str, python: str, admitted: bool
) -> None:
    result = run_gate(
        ["scaffold-lane"],
        {
            **expected_lane_outcomes(system, "storage-installed-2"),
            "KORA_SCAFFOLD_OS": system,
            "KORA_SCAFFOLD_PYTHON": python,
            "KORA_SCAFFOLD_LANE": "storage-installed-2",
        },
        tmp_path / "output",
    )

    assert (result.returncode == 0) is admitted


@pytest.mark.parametrize(("platform", "lane"), PLATFORM_LANES)
def test_lane_completion_accepts_exact_platform_and_lane_outcomes(
    tmp_path: Path, platform: str, lane: str
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(platform, lane),
        "KORA_SCAFFOLD_OS": platform,
        "KORA_SCAFFOLD_PYTHON": "3.15.3" if platform == LINUX else "3.11.18",
        "KORA_SCAFFOLD_LANE": lane,
    }

    result = run_gate([lane_gate(platform, lane)], values, tmp_path / "output")

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("lane", ["general-1", "worker-graphs"])
def test_specialized_macos_gate_rejects_general_lanes(
    tmp_path: Path, lane: str
) -> None:
    values: dict[str, str | None] = {
        **dict.fromkeys(COMPLETION_FIELDS, "success"),
        **TESTS_ONLY,
        "DISTRIBUTIONS_OUTCOME": "skipped",
        "PI_SDK_STAGE_OUTCOME": "skipped",
        "WORKFLOW_CANCELLED": "false",
        "KORA_SCAFFOLD_OS": MACOS,
        "KORA_SCAFFOLD_PYTHON": "3.11.18",
        "KORA_SCAFFOLD_LANE": lane,
        "TYPE_CHECKS_OUTCOME": "skipped",
    }

    result = run_gate(["scaffold-lane"], values, tmp_path / "output")

    assert result.returncode != 0


@pytest.mark.parametrize(
    ("system", "python", "lane", "admitted"),
    [
        (MACOS, "3.11.18", "general-30", True),
        (MACOS, "3.11.18", "general-31", False),
        (MACOS, "3.11.18", "worker-graphs", True),
        (MACOS, "3.15.3", "worker-graphs", False),
        (LINUX, "3.11.18", "worker-graphs", False),
        (MACOS, "3.11.18", "storage", False),
        (MACOS, "3.11.18", "static-checks", False),
        (MACOS, "3.15.3", "general-1", False),
        (LINUX, "3.11.18", "general-1", False),
    ],
)
def test_macos_general_gate_only_admits_the_scheduled_matrix(
    tmp_path: Path, system: str, python: str, lane: str, admitted: bool
) -> None:
    values: dict[str, str | None] = {
        **expected_lane_outcomes(
            MACOS, "worker-graphs" if lane == "worker-graphs" else "general-1"
        ),
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": lane,
    }

    result = run_gate(["macos-general"], values, tmp_path / "output")

    assert (result.returncode == 0) is admitted


def test_scaffold_failure_summary_separates_upstream_and_evidence(
    tmp_path: Path,
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        "LANES_RESULT": "failure",
        "MACOS_LANES_RESULT": "cancelled",
        "VERIFICATION_OUTCOME": "failure",
        "DOWNLOAD_OUTCOME": "private value",
    }

    result = run_gate(["scaffold-evidence"], values, output)

    summary = output.with_suffix(".md").read_text()
    assert result.returncode != 0
    assert not recorded(output)
    assert "LANES_RESULT failure" in summary
    assert summary.index("MACOS_LANES_RESULT cancelled") < summary.index("Evidence job")
    assert "VERIFICATION_OUTCOME failure" in summary
    assert "private value" not in summary


@pytest.mark.parametrize(
    ("field", "outcome"),
    [("WORKFLOW_CANCELLED", "false")]
    + [
        (field, outcome)
        for field in SCAFFOLD_JOIN_FIELDS
        for outcome in ("failure", "cancelled", "skipped", "")
    ]
    + [("WORKFLOW_CANCELLED", outcome) for outcome in ("true", "")],
)
def test_scaffold_join_refuses_failed_cancelled_skipped_or_missing_evidence(
    tmp_path: Path, field: str, outcome: str
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        field: outcome,
    }

    result = run_gate(["scaffold-evidence"], values, output)

    passes = field == "WORKFLOW_CANCELLED" and outcome == "false"
    assert (result.returncode == 0) is passes
    assert recorded(output) == ("verified=true\n" if passes else "")


@pytest.mark.parametrize(
    ("event", "general", "passes"),
    [
        ("pull_request", "skipped", True),
        ("pull_request", "success", False),
        ("pull_request", "failure", False),
        ("pull_request", "cancelled", False),
        ("pull_request", "", False),
        ("push", "success", False),
        ("push", "skipped", True),
        ("push", "failure", False),
        ("push", "cancelled", False),
        ("push", "", False),
        ("pull_request_target", "skipped", False),
        ("", "success", False),
        (None, "skipped", False),
    ]
    + [
        ("workflow_dispatch", result, result == "success")
        for result in ("success", "skipped", "failure", "cancelled", "")
    ],
)
def test_scaffold_join_requires_the_general_macos_lanes_by_event(
    tmp_path: Path, event: str | None, general: str, passes: bool
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        "EVENT_NAME": event,
        "MACOS_GENERAL_LANES_RESULT": general,
    }

    result = run_gate(["scaffold-evidence"], values, output)

    assert (result.returncode == 0) is passes
    assert recorded(output) == ("verified=true\n" if passes else "")


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        "",
        f"122:2:{SCAFFOLD_REVISION}:{SCAFFOLD_REQUESTED_REVISION}",
        f"123:1:{SCAFFOLD_REVISION}:{SCAFFOLD_REQUESTED_REVISION}",
        f"123:2:{SCAFFOLD_REQUESTED_REVISION}:{SCAFFOLD_REQUESTED_REVISION}",
        f"123:2:{SCAFFOLD_REVISION}:{SCAFFOLD_REVISION}",
    ],
    ids=[
        "missing",
        "empty",
        "other-run",
        "stale-attempt",
        "wrong-checkout",
        "wrong-head",
    ],
)
@pytest.mark.parametrize("field", ["MACOS_OFFLINE_BUILD", "MACOS_TYPE_CHECKS"])
def test_scaffold_join_requires_current_macos_checks(
    tmp_path: Path, receipt: str | None, field: str
) -> None:
    output = tmp_path / "output"
    if receipt and field == "MACOS_TYPE_CHECKS":
        receipt = f"pyright:{receipt}"
    values: dict[str, str | None] = {**SCAFFOLD_SUCCESS, field: receipt}

    result = run_gate(["scaffold-evidence"], values, output)

    assert result.returncode != 0
    assert recorded(output) == ""


@pytest.mark.parametrize(
    ("target", "other"),
    [
        ("MACOS_TYPE_CHECKS", "MACOS_OFFLINE_BUILD"),
        ("MACOS_OFFLINE_BUILD", "MACOS_TYPE_CHECKS"),
    ],
)
def test_scaffold_join_refuses_evidence_from_the_other_macos_job(
    tmp_path: Path, target: str, other: str
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        target: SCAFFOLD_SUCCESS[other],
    }

    result = run_gate(["scaffold-evidence"], values, output)

    assert result.returncode != 0
    assert recorded(output) == ""


@pytest.mark.parametrize("field", ["MACOS_OFFLINE_BUILD", "MACOS_TYPE_CHECKS"])
def test_editorial_scaffold_refuses_unexpected_macos_evidence(
    tmp_path: Path, field: str
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        **dict.fromkeys(SCAFFOLD_JOIN_FIELDS, "skipped"),
        "MACOS_OFFLINE_BUILD": "",
        "MACOS_TYPE_CHECKS": "",
        field: SCAFFOLD_SUCCESS[field],
        "FOCUSED_OUTCOME": "success",
        "EVENT_NAME": "pull_request",
        "FULL_SCOPE": "false",
    }

    result = run_gate(["scaffold-evidence"], values, output)

    assert result.returncode != 0
    assert recorded(output) == ""


@pytest.mark.parametrize("gate", list(EDITORIAL_INPUTS))
@pytest.mark.parametrize(
    ("field", "value", "passes"),
    [
        ("SCOPE_RESULT", "success", True),
        ("SCOPE_RESULT", "failure", False),
        ("SCOPE_RESULT", "cancelled", False),
        ("SCOPE_RESULT", "skipped", False),
        ("SCOPE_RESULT", "", False),
        ("SCOPE_VERIFIED", "false", False),
        ("SCOPE_VERIFIED", "", False),
        ("FULL_SCOPE", "", False),
    ],
)
def test_editorial_statuses_require_verified_classification(
    tmp_path: Path, gate: str, field: str, value: str, passes: bool
) -> None:
    output = tmp_path / "output"
    values: dict[str, str | None] = {
        **dict.fromkeys(EDITORIAL_INPUTS[gate], "skipped"),
        "FOCUSED_OUTCOME": "success",
        "EVENT_NAME": "pull_request",
        **SCOPE,
        "FULL_SCOPE": "false",
        "MACOS_OFFLINE_BUILD": "",
        "MACOS_TYPE_CHECKS": "",
        "WORKFLOW_CANCELLED": "false",
        "CANCELLED": "false",
        "SCAFFOLD_RESULT": "success",
        "SCAFFOLD_VERIFIED": "true",
        field: value,
    }

    result = run_gate([gate], values, output)

    assert (result.returncode == 0) is passes
    assert recorded(output) == (
        "verified=true\n" if passes and gate == "scaffold-evidence" else ""
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SCAFFOLD_RESULT", "failure"),
        ("SCAFFOLD_RESULT", "cancelled"),
        ("SCAFFOLD_RESULT", "skipped"),
        ("SCAFFOLD_RESULT", ""),
        ("SCAFFOLD_RESULT", None),
        ("SCAFFOLD_VERIFIED", "false"),
        ("SCAFFOLD_VERIFIED", ""),
        ("SCAFFOLD_VERIFIED", None),
    ],
)
def test_editorial_cel_refuses_missing_or_unsuccessful_shared_proof(
    tmp_path: Path, field: str, value: str | None
) -> None:
    values: dict[str, str | None] = {
        **dict.fromkeys(EDITORIAL_INPUTS["cel-measurements"], "skipped"),
        **SCOPE,
        "FULL_SCOPE": "false",
        "WORKFLOW_CANCELLED": "false",
        "SCAFFOLD_RESULT": "success",
        "SCAFFOLD_VERIFIED": "true",
        field: value,
    }

    result = run_gate(["cel-measurements"], values, tmp_path / "output")

    assert result.returncode != 0


@pytest.mark.parametrize(
    ("field", "outcome"),
    [("WORKFLOW_CANCELLED", "false")]
    + [
        (field, outcome)
        for field in CEL_SUCCESS
        if field != "WORKFLOW_CANCELLED"
        for outcome in ("failure", "cancelled", "skipped", "", "false")
    ]
    + [
        ("WORKFLOW_CANCELLED", "true"),
        ("WORKFLOW_CANCELLED", ""),
        ("SCAFFOLD_RESULT", None),
        ("SCAFFOLD_VERIFIED", None),
    ],
)
def test_required_measurement_gate_fails_closed(
    tmp_path: Path, field: str, outcome: str | None
) -> None:
    values: dict[str, str | None] = {**CEL_SUCCESS, field: outcome}

    result = run_gate(["cel-measurements"], values, tmp_path / "output")

    assert (result.returncode == 0) is (outcome == CEL_SUCCESS[field])


@pytest.mark.parametrize(
    ("full_scope", "pnpm", "browser", "cancelled", "passes"),
    [
        ("true", "success", "success", "false", True),
        ("true", "success", "failure", "false", False),
        ("true", "success", "skipped", "false", False),
        ("true", "success", "cancelled", "false", False),
        ("true", "success", "success", "true", False),
        ("true", "failure", "success", "false", False),
        ("true", "cancelled", "success", "false", False),
        ("true", "skipped", "success", "false", False),
        ("true", None, "success", "false", False),
        ("false", "skipped", "skipped", "false", True),
        ("false", "skipped", "success", "false", False),
        ("false", "skipped", "skipped", "true", False),
        ("false", "success", "skipped", "false", False),
        ("false", "failure", "skipped", "false", False),
        ("false", "cancelled", "skipped", "false", False),
        ("false", None, "skipped", "false", False),
    ],
)
def test_browser_status_requires_its_checks_or_editorial_skip(
    tmp_path: Path,
    full_scope: str,
    pnpm: str | None,
    browser: str,
    cancelled: str,
    passes: bool,
) -> None:
    values: dict[str, str | None] = {
        **SCOPE,
        "FULL_SCOPE": full_scope,
        "BROWSER_PNPM_RESULT": pnpm,
        "BROWSER_RESULT": browser,
        "CANCELLED": cancelled,
    }

    result = run_gate(["browser"], values, tmp_path / "output")

    assert (result.returncode == 0) is passes


def test_ci_has_a_daily_schedule_and_input_free_manual_dispatch() -> None:
    workflow = workflow_document("ci.yml")

    triggers = table(workflow["on"])

    assert triggers["schedule"] == [{"cron": "17 2 * * *"}]
    assert "workflow_dispatch" in triggers
    assert triggers["workflow_dispatch"] is None


@pytest.mark.parametrize(
    ("event", "outcome"),
    [
        ("push", "success"),
        ("schedule", "success"),
        ("pull_request", "failure"),
        ("pull_request", "skipped"),
        ("pull_request", "cancelled"),
        ("pull_request", ""),
    ],
)
def test_focused_checks_require_success_on_a_pull_request(
    tmp_path: Path, event: str, outcome: str
) -> None:
    output = tmp_path / "proof"
    values: dict[str, str | None] = {
        **SCAFFOLD_SUCCESS,
        **dict.fromkeys(SCAFFOLD_JOIN_FIELDS, "skipped"),
        "FULL_SCOPE": "false",
        "FOCUSED_OUTCOME": outcome,
        "MACOS_OFFLINE_BUILD": "",
        "MACOS_TYPE_CHECKS": "",
        "EVENT_NAME": event,
    }

    result = run_gate(["scaffold-evidence"], values, output)

    assert result.returncode != 0
    assert not output.exists()
