import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, TextIO, cast

from pydantic import Field, StrictStr

from kora.protocols.common import BoundaryModel
from scripts.ci.lane_plan import (
    ARTIFACT,
    CHILDREN,
    EXTRA_RUNTIME_LANE,
    LOCAL_RUNTIME_LAUNCH_LANES,
    MACOS_EXTRA_LAUNCH_LANE,
    MACOS_LAUNCH_CHECKS_LANE,
    MACOS_ONLY_LAUNCH_LANES,
    MACOS_PI_INSTALLATION_LANE,
    MACOS_PI_SEQUENCE_LANE,
    MACOS_PI_TOOLS_LANE,
    SPECIAL_LANES,
    SPLIT_STORAGE_ENVIRONMENTS,
    STORAGE_EXTRA_INSTALLED_LANE,
    STORAGE_SOURCE_LANE,
    TABLE,
    TARGET_MILLISECONDS,
    UBUNTU_PYTHON_FLOOR,
    WORKER_GRAPH_LANE,
    Child,
    Durations,
    Plan,
    PlanFailure,
    Table,
    assign,
    estimates,
    general_lane_limit,
    general_lanes,
    identity,
    junit_milliseconds,
    load_table,
    local_runtime_launch_lanes,
    minimum_plan,
    module_of,
    projected_lanes,
    recorded_table,
    table_text,
    unrecorded_rate,
)
from tests.measurements.storage_evidence_common import (
    EvidenceFailure,
    junit_nodes,
    read_json,
    unique_object,
)

ENVIRONMENTS: tuple[tuple[str, str, str], ...] = (
    ("ubuntu-24.04", "3.11.18", "sqlite,postgresql"),
    ("ubuntu-24.04", "3.15.3", "sqlite,postgresql"),
    ("macos-15", "3.11.18", "sqlite"),
)
CHILD_NAMES = tuple(f"child-{index}" for index in range(1, CHILDREN + 1))
STORAGE_SOURCE_ARGUMENTS = (
    "tests/plugins/storage",
    "tests/conformance/test_artifact_storage_conformance.py",
)
INSTALLED_CONFORMANCE = "tests/conformance/test_installed_conformance.py"
STORAGE_ARGUMENTS = (*STORAGE_SOURCE_ARGUMENTS, INSTALLED_CONFORMANCE)
LOCAL_RUNTIME_PATH = "tests/plugins/runtime/local"
STATIC_CHECK_LANE = "static-checks"
MACOS_TYPE_CHECK_LANE = "type-checks"
NON_MEASUREMENT = ("-m", "not measurement")
TEAM_BRANCH_TEST = (
    "tests/team_authorization/test_team_local_worker.py"
    "::test_local_worker_executes_branch_over_tls"
)
PERSONAL_COVERAGE_TEST = (
    "tests/api/test_personal_dag_coverage.py"
    "::test_g42_language_checks_coverage_and_customer_totals"
)
WORKER_GRAPH_TESTS = (TEAM_BRANCH_TEST, PERSONAL_COVERAGE_TEST)
LAUNCHER_MODULE = f"{LOCAL_RUNTIME_PATH}/test_launcher.py"
BOUND_NATIVE_LAUNCH_MODULE = f"{LOCAL_RUNTIME_PATH}/test_bound_native_launch.py"
CLAUDE_LAUNCHER_MODULE = f"{LOCAL_RUNTIME_PATH}/test_claude_runtime_launcher.py"
PI_NATIVE_LAUNCH_MODULE = f"{LOCAL_RUNTIME_PATH}/test_pi_native_launch.py"
PI_NATIVE_TOOLS_MODULE = f"{LOCAL_RUNTIME_PATH}/test_pi_native_tools.py"
INSTALLED_PI_READ_MODULE = f"{LOCAL_RUNTIME_PATH}/test_pi_installed_read.py"
INSTALLED_PI_SEQUENCE_MODULE = f"{LOCAL_RUNTIME_PATH}/test_pi_installed_sequence.py"
PI_SUITE_MODULE = f"{LOCAL_RUNTIME_PATH}/test_pi_installed_suite.py"
INSTALLED_PI_SUITE = f"{PI_SUITE_MODULE}::test_installed_pi_harness_suite"
INSTALLED_PI_MODULES = (
    INSTALLED_PI_READ_MODULE,
    INSTALLED_PI_SEQUENCE_MODULE,
    PI_SUITE_MODULE,
)
LOCAL_RUNTIME_LAUNCH_MODULES = (
    LAUNCHER_MODULE,
    BOUND_NATIVE_LAUNCH_MODULE,
    CLAUDE_LAUNCHER_MODULE,
    PI_NATIVE_LAUNCH_MODULE,
    *INSTALLED_PI_MODULES,
    PI_NATIVE_TOOLS_MODULE,
)
MACOS = "macos-15"
EXTRA_RUNTIME_MODULES = (
    f"{LOCAL_RUNTIME_PATH}/test_accepted_socket.py",
    f"{LOCAL_RUNTIME_PATH}/test_agent_credentials.py",
    f"{LOCAL_RUNTIME_PATH}/test_agent_logging.py",
    f"{LOCAL_RUNTIME_PATH}/test_agent_output_sources.py",
    f"{LOCAL_RUNTIME_PATH}/test_agent_session.py",
    f"{LOCAL_RUNTIME_PATH}/test_bound_checkout.py",
    f"{LOCAL_RUNTIME_PATH}/test_bound_environment.py",
    f"{LOCAL_RUNTIME_PATH}/test_bound_role_configuration.py",
    f"{LOCAL_RUNTIME_PATH}/test_bound_slots.py",
    f"{LOCAL_RUNTIME_PATH}/test_child_owner.py",
    f"{LOCAL_RUNTIME_PATH}/test_command.py",
    f"{LOCAL_RUNTIME_PATH}/test_command_observation.py",
    f"{LOCAL_RUNTIME_PATH}/test_command_workspace.py",
    f"{LOCAL_RUNTIME_PATH}/test_completion.py",
    f"{LOCAL_RUNTIME_PATH}/test_configuration.py",
    f"{LOCAL_RUNTIME_PATH}/test_conformance_lifetime.py",
    f"{LOCAL_RUNTIME_PATH}/test_control_channel.py",
    f"{LOCAL_RUNTIME_PATH}/test_control_frames.py",
    f"{LOCAL_RUNTIME_PATH}/test_control_logging.py",
    f"{LOCAL_RUNTIME_PATH}/test_delivery.py",
    f"{LOCAL_RUNTIME_PATH}/test_environment.py",
    f"{LOCAL_RUNTIME_PATH}/test_exact_seed_checkout.py",
    f"{LOCAL_RUNTIME_PATH}/test_fake_harness_reads_only_its_script.py",
    f"{LOCAL_RUNTIME_PATH}/test_first_agent.py",
    f"{LOCAL_RUNTIME_PATH}/test_first_grant.py",
    f"{LOCAL_RUNTIME_PATH}/test_gated_framed_stdio.py",
    f"{LOCAL_RUNTIME_PATH}/test_heartbeat_runtime_evidence.py",
    f"{LOCAL_RUNTIME_PATH}/test_installation.py",
)
INSTALLED_PI_READ = (
    f"{INSTALLED_PI_READ_MODULE}"
    "::test_installed_pi_read_closes_the_original_sdk_and_file_helper"
)
PI_LAUNCH_EXCEPTIONS = frozenset(
    {
        "test_pi_installation_refuses_changed_entry",
        "test_staged_pi_intent_needs_current_registration_and_live_admission",
    }
)
PI_INSTALLATION_TESTS = (
    "test_ordinary_installed_doctor_verifies_pi_without_a_key",
    "test_ordinary_installed_production_pi_rejects_wrong_pin_before_key",
    "test_ordinary_installed_pi_stop_owns_original_key_read",
    "test_ordinary_installed_doctor_refuses_substituted_members",
    "test_ordinary_installed_pi_retries_only_unresolved_closure",
)
PI_SUPERVISOR_TEST = "test_pi_ordinary_installed_supervisor_uses_qualified_kit"
PI_SUPERVISOR_HTTP_AND_POLICY = frozenset(
    f"{PI_NATIVE_LAUNCH_MODULE}::{PI_SUPERVISOR_TEST}[{case}]"
    for case in ("http-401", "http-429", "http-500", "error", "timeout", "invalid")
)
SELECTION_FILE = "selection.txt"
SELECTION_ARGUMENT = f"@{SELECTION_FILE}"
INSTALLED_STORAGE_LANES = ("storage", STORAGE_EXTRA_INSTALLED_LANE)
EXTRA_INSTALLED_TESTS = frozenset(
    {
        "test_installed_storage_stops_blocked_native_work_before_tree_release",
        "test_installed_fixture_preserves_unowned_or_unsettled_store",
        "test_installed_vcs_retains_root_until_cancelled_native_work_finishes",
        "test_installed_storage_preserves_parent_stop_after_report_channel_failure",
        "test_installed_conformance_keeps_imports_isolated",
        "test_installed_conformance_reads_only_bounded_regular_input_files",
        "test_launching_drain_closes_inherited_pipes",
        "test_installed_fixture_exit_observes_exact_journal",
        "test_installed_harness_uses_case_context",
        "test_installed_local_runtime_parent_confirms_closure",
        "test_installed_harness_releases_every_ending",
    }
)
SPECIAL_PATHS = (*STORAGE_ARGUMENTS, LOCAL_RUNTIME_PATH)
SPECIAL_MATRIX_ARGUMENTS = {
    WORKER_GRAPH_LANE: WORKER_GRAPH_TESTS,
    "storage": STORAGE_ARGUMENTS,
    "local-runtime": (
        *(
            f"--ignore={path}"
            for path in (*LOCAL_RUNTIME_LAUNCH_MODULES, *EXTRA_RUNTIME_MODULES)
        ),
        LOCAL_RUNTIME_PATH,
    ),
    EXTRA_RUNTIME_LANE: EXTRA_RUNTIME_MODULES,
    **dict.fromkeys(local_runtime_launch_lanes(MACOS), (SELECTION_ARGUMENT,)),
}
SINGLE_REPORT_LANES = (
    *SPECIAL_LANES,
    WORKER_GRAPH_LANE,
    *MACOS_ONLY_LAUNCH_LANES,
    STORAGE_SOURCE_LANE,
    STORAGE_EXTRA_INSTALLED_LANE,
)
COLLECTION_FILES = frozenset({"complete.txt", "complete.stderr", "complete.exit"})
MAXIMUM_EVIDENCE_BYTES = 16777216
SCHEDULED_LIFETIME_MODULES = (
    "tests/conformance/test_lifetime_cleanup_controls.py",
    "tests/conformance/test_lifetime_direct_inputs.py",
    "tests/conformance/test_lifetime_helper_phases.py",
    "tests/conformance/test_lifetime_io_helper.py",
    "tests/conformance/test_lifetime_journal_recovery.py",
    "tests/conformance/test_lifetime_measurement_cohorts.py",
    "tests/conformance/test_lifetime_measurement_observer.py",
    "tests/conformance/test_lifetime_parent_exit.py",
    "tests/conformance/test_lifetime_pending_helpers.py",
    "tests/conformance/test_lifetime_recovery_claim.py",
    "tests/conformance/test_lifetime_recovery_ownership.py",
    "tests/conformance/test_lifetime_resume.py",
    "tests/conformance/test_lifetime_rpc_concurrency.py",
    "tests/conformance/test_lifetime_services.py",
    "tests/conformance/test_lifetime_transport.py",
)
SCHEDULED_MACOS_STORAGE_MODULES = (
    "tests/plugins/storage/test_pressure_controller.py",
    "tests/plugins/storage/test_pressure_image_creation.py",
    "tests/plugins/storage/test_pressure_native_release.py",
)
SCHEDULED_LANES: dict[tuple[str, str], tuple[str, ...]] = {
    ("ubuntu-24.04", "lifetime"): SCHEDULED_LIFETIME_MODULES,
    ("macos-15", "lifetime"): SCHEDULED_LIFETIME_MODULES,
    ("macos-15", "storage"): SCHEDULED_MACOS_STORAGE_MODULES,
}
LOCAL_RUNTIME_MODULE = "tests.plugins.runtime.local"
LOCAL_RUNTIME_CONTRACTS = (
    "test_state_root.test_state_root_and_socket_dir_refuse_unsafe_ownership",
    "test_registry.test_registry_states_and_release",
    "test_lock.test_registry_lock_is_bounded",
    "test_lock.test_local_runtime_releases_resources",
    "test_platform.test_platform_mechanisms",
)
LOCAL_CAPTURE_FIXTURE = "test_command_capture.test_command_capture_on_full_disk"
COUNT = re.compile(r"[1-9][0-9]*")
PLATFORM_MACOS_EVENTS = frozenset({"pull_request", "push"})
COMPLETE_MACOS_EVENTS = frozenset({"schedule", "workflow_dispatch"})
EVENTS = PLATFORM_MACOS_EVENTS | COMPLETE_MACOS_EVENTS
MatrixRow = dict[str, str | int]


def scheduled_modules(operating_system: str) -> tuple[str, ...]:
    return tuple(
        module
        for (system, _), modules in SCHEDULED_LANES.items()
        if system == operating_system
        for module in modules
    )


def environment_key(operating_system: str, python: str) -> str:
    return f"{operating_system}-{python}"


def artifact_name(
    run_attempt: str, operating_system: str, python: str, lane: str
) -> str:
    if COUNT.fullmatch(run_attempt) is None:
        raise EvidenceFailure("scaffold run attempt is invalid")
    return f"scaffold-tests-attempt-{run_attempt}-{operating_system}-{python}-{lane}"


def special_lanes(operating_system: str, python: str) -> tuple[str, ...]:
    lanes = SPECIAL_LANES
    if operating_system == MACOS:
        lanes = (*lanes, *MACOS_ONLY_LAUNCH_LANES)
    if environment_key(operating_system, python) in SPLIT_STORAGE_ENVIRONMENTS:
        lanes = (*lanes, STORAGE_EXTRA_INSTALLED_LANE)
        if operating_system == MACOS:
            return (*lanes, STORAGE_SOURCE_LANE)
    return lanes


def evidenced_general_lanes(
    operating_system: str, count: int, event: str
) -> tuple[str, ...]:
    if event not in EVENTS:
        raise EvidenceFailure("scaffold evidence has an unknown event")
    if operating_system == MACOS and event in PLATFORM_MACOS_EVENTS:
        return ()
    return general_lanes(count)


def evidenced_lanes(
    operating_system: str, python: str, count: int, event: str
) -> tuple[str, ...]:
    static_runs_storage = (
        environment_key(operating_system, python) == UBUNTU_PYTHON_FLOOR
    )
    general = evidenced_general_lanes(operating_system, count, event)
    return (
        *special_lanes(operating_system, python),
        *((STORAGE_SOURCE_LANE,) if static_runs_storage else ()),
        *((WORKER_GRAPH_LANE,) if general else ()),
        *general,
    )


def matrix_arguments(operating_system: str, python: str, lane: str) -> tuple[str, ...]:
    key = environment_key(operating_system, python)
    if key in SPLIT_STORAGE_ENVIRONMENTS:
        if lane in INSTALLED_STORAGE_LANES:
            return (SELECTION_ARGUMENT,)
        source_lane = (
            STATIC_CHECK_LANE if key == UBUNTU_PYTHON_FLOOR else STORAGE_SOURCE_LANE
        )
        if lane == source_lane:
            return STORAGE_SOURCE_ARGUMENTS
    return SPECIAL_MATRIX_ARGUMENTS.get(lane, ())


def lane_arguments(operating_system: str, python: str, lane: str) -> tuple[str, ...]:
    if lane == STORAGE_SOURCE_LANE:
        ignored = (
            tuple(f"--ignore={path}" for path in SCHEDULED_MACOS_STORAGE_MODULES)
            if operating_system == MACOS
            else ()
        )
        return (*ignored, *STORAGE_SOURCE_ARGUMENTS)
    arguments = matrix_arguments(operating_system, python, lane)
    if lane in (
        WORKER_GRAPH_LANE,
        "local-runtime",
        EXTRA_RUNTIME_LANE,
        *local_runtime_launch_lanes(operating_system),
    ):
        return (*NON_MEASUREMENT, *arguments)
    return arguments


def module_identity(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def scheduled_owner(node: str, modules: tuple[str, ...]) -> str | None:
    return next(
        (
            module
            for module in modules
            if node.startswith(f"{module_identity(module)}.")
        ),
        None,
    )


def verify_scheduled(report: Path, operating_system: str, lane: str) -> dict[str, int]:
    modules = SCHEDULED_LANES.get((operating_system, lane))
    if modules is None:
        raise EvidenceFailure("scheduled execution has an unknown environment or lane")
    nodes = junit_nodes(report, 16777216)
    owners = [scheduled_owner(node, modules) for node in nodes]
    if None in owners:
        raise EvidenceFailure("scheduled lane ran tests outside its modules")
    if frozenset(owners) != frozenset(modules):
        raise EvidenceFailure("scheduled lane lacks a module")
    return {"modules": len(modules), "tests": len(nodes)}


def required_host_fixtures(operating_system: str) -> frozenset[str]:
    ownership = ["foreign_owner", "foreign_ancestor"]
    platform = ["other_uid_member", "setuid_carrier_is_not_owned"]
    if operating_system == "ubuntu-24.04":
        ownership.append("network_filesystem")
        platform.append("child_namespace_member")
    owned = (
        f"{LOCAL_RUNTIME_MODULE}.{LOCAL_RUNTIME_CONTRACTS[0]}[{leg}-{target}]"
        for leg in ownership
        for target in ("runtime", "socket_directory")
    )
    prepared = (
        f"{LOCAL_RUNTIME_MODULE}.{LOCAL_RUNTIME_CONTRACTS[4]}[{leg}]"
        for leg in platform
    )
    full = f"{LOCAL_RUNTIME_MODULE}.{LOCAL_RUNTIME_CONTRACTS[1]}"
    capture = f"{LOCAL_RUNTIME_MODULE}.{LOCAL_CAPTURE_FIXTURE}"
    return frozenset(
        [*owned, *prepared, f"{full}[failed_writes_leave_no_temporaries]", capture]
    )


def validate_local_runtime(operating_system: str, selected: frozenset[str]) -> None:
    if not required_host_fixtures(operating_system) <= selected:
        raise EvidenceFailure("local runtime lane lacks its host fixture tests")
    for contract in LOCAL_RUNTIME_CONTRACTS:
        prefix = f"{LOCAL_RUNTIME_MODULE}.{contract}"
        if not any(
            node == prefix or node.startswith(f"{prefix}[") for node in selected
        ):
            raise EvidenceFailure("local runtime lane lacks a contract test")
    if any(not node.startswith(f"{LOCAL_RUNTIME_MODULE}.") for node in selected):
        raise EvidenceFailure("local runtime lane selected tests outside its path")


Digest = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Revision = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{40}$")]
Identifier = Annotated[StrictStr, Field(pattern=r"^[1-9][0-9]*$")]
Lane = Annotated[
    StrictStr,
    Field(
        pattern=(
            r"^(?:general-[1-9][0-9]*|storage(?:-source|-installed-2)?"
            r"|local-runtime(?:-2|-launch-[1234567])?|worker-graphs)$"
        )
    ),
]


class LaneReceipt(BoundaryModel):
    version: Literal[2]
    run_id: Identifier
    run_attempt: Identifier
    checkout_revision: Revision
    requested_revision: Revision
    operating_system: Literal["ubuntu-24.04", "macos-15"]
    python: Literal["3.11.18", "3.15.3"]
    databases: Literal["sqlite", "sqlite,postgresql"]
    lane: Lane
    arguments: tuple[StrictStr, ...]
    files: dict[StrictStr, Digest]


@dataclass(frozen=True)
class ChildTiming:
    environment: str
    lane: str
    child: str
    planned: int
    recorded: int


@dataclass(frozen=True)
class Verification:
    environments: int
    lanes: int
    tests: int


def evidence_bytes(path: Path, maximum: int = MAXIMUM_EVIDENCE_BYTES) -> bytes:
    information = path.lstat()
    if not stat.S_ISREG(information.st_mode) or information.st_size > maximum:
        raise EvidenceFailure("scaffold evidence is not a bounded regular file")
    with path.open("rb") as stream:
        encoded = stream.read(maximum + 1)
    if len(encoded) > maximum:
        raise EvidenceFailure("scaffold evidence grew beyond its input bound")
    return encoded


def collection_order(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        raise ValueError("missing ordinary collection")
    lines = [line for line in evidence_bytes(path).decode("utf-8").splitlines() if line]
    if not lines:
        raise ValueError("empty ordinary collection")
    summary = re.fullmatch(
        r"([1-9][0-9]*)(?:/([1-9][0-9]*))? tests? collected"
        r"(?: \(([1-9][0-9]*) deselected\))? in [0-9]+\.[0-9]+s"
        r"(?: \([0-9]+:[0-5][0-9]:[0-5][0-9]\))?",
        lines[-1],
    )
    if summary is None:
        raise ValueError("incomplete ordinary collection summary")
    selected = int(summary[1])
    total = int(summary[2]) if summary[2] is not None else selected
    deselected = int(summary[3]) if summary[3] is not None else 0
    nodes = tuple(lines[:-1])
    if (
        total != selected + deselected
        or (summary[2] is None) != (summary[3] is None)
        or len(nodes) != selected
        or any(
            re.fullmatch(r"tests/[^\r\n]+\.py::[^\r\n]+", node) is None
            for node in nodes
        )
        or len(frozenset(nodes)) != selected
    ):
        raise ValueError("invalid ordinary collection inventory")
    return nodes


def collection(path: Path) -> frozenset[str]:
    return frozenset(collection_order(path))


def identities(nodes: Iterable[str]) -> frozenset[str]:
    result: set[str] = set()
    for node in nodes:
        named = identity(node)
        if named in result:
            raise EvidenceFailure("scaffold collection contains duplicate tests")
        result.add(named)
    if not result:
        raise EvidenceFailure("scaffold collection is empty")
    return frozenset(result)


def validated_collection(path: Path) -> tuple[str, ...]:
    try:
        return collection_order(path)
    except ValueError:
        raise EvidenceFailure("scaffold collection is incomplete") from None


def collection_nodes(path: Path) -> frozenset[str]:
    return identities(validated_collection(path))


def local_runtime_partition(
    nodes: tuple[str, ...], operating_system: str
) -> dict[str, tuple[str, ...]]:
    launch_nodes: list[str] = []
    broad_nodes: list[str] = []
    for node in nodes:
        module = module_of(node)
        if not module.startswith(f"{LOCAL_RUNTIME_PATH}/") or {"", ".", ".."} & set(
            module.split("/")
        ):
            raise EvidenceFailure("local-runtime collection contains a foreign path")
        (
            launch_nodes if module in LOCAL_RUNTIME_LAUNCH_MODULES else broad_nodes
        ).append(node)
    if {module_of(node) for node in launch_nodes} != set(LOCAL_RUNTIME_LAUNCH_MODULES):
        raise EvidenceFailure("local-runtime collection lacks a launcher module")
    extra = frozenset(EXTRA_RUNTIME_MODULES)
    partition = {
        "local-runtime": tuple(
            node for node in broad_nodes if module_of(node) not in extra
        ),
        EXTRA_RUNTIME_LANE: tuple(
            node for node in broad_nodes if module_of(node) in extra
        ),
    }
    macos = operating_system == MACOS
    if INSTALLED_PI_SUITE not in launch_nodes:
        raise EvidenceFailure("launcher collection lacks the installed Pi suite")
    if macos and INSTALLED_PI_READ not in launch_nodes:
        raise EvidenceFailure(
            "macOS launcher collection lacks the installed Pi Read test"
        )
    first, second = LOCAL_RUNTIME_LAUNCH_LANES
    extra_lane = MACOS_EXTRA_LAUNCH_LANE if macos else second
    checks_lane = MACOS_LAUNCH_CHECKS_LANE if macos else second
    module_lanes = {
        LAUNCHER_MODULE: extra_lane,
        BOUND_NATIVE_LAUNCH_MODULE: extra_lane,
        CLAUDE_LAUNCHER_MODULE: checks_lane,
        PI_NATIVE_LAUNCH_MODULE: first,
        INSTALLED_PI_READ_MODULE: extra_lane,
        INSTALLED_PI_SEQUENCE_MODULE: MACOS_PI_SEQUENCE_LANE if macos else second,
        PI_SUITE_MODULE: second,
        PI_NATIVE_TOOLS_MODULE: MACOS_PI_TOOLS_LANE if macos else first,
    }
    pi_launch_lanes = dict.fromkeys(PI_LAUNCH_EXCEPTIONS, checks_lane)
    if macos:
        pi_launch_lanes.update(
            {
                "test_pi_sdk_rechecks_installation_before_activation": checks_lane,
                "test_pi_sdk_rechecks_staged_authority_before_key": checks_lane,
                PI_SUPERVISOR_TEST: MACOS_PI_SEQUENCE_LANE,
                **dict.fromkeys(PI_INSTALLATION_TESTS, MACOS_PI_INSTALLATION_LANE),
            }
        )
    missing = set(PI_LAUNCH_EXCEPTIONS)
    assigned: dict[str, list[str]] = {
        lane: [] for lane in local_runtime_launch_lanes(operating_system)
    }
    for node in launch_nodes:
        module = module_of(node)
        name = selection_test_name(node, LOCAL_RUNTIME_LAUNCH_MODULES)
        lane = module_lanes[module]
        if macos and node in PI_SUPERVISOR_HTTP_AND_POLICY:
            lane = first
        elif (
            macos
            and module == PI_NATIVE_TOOLS_MODULE
            and name.startswith("test_pi_mcp_")
        ):
            lane = checks_lane
        elif module == PI_NATIVE_LAUNCH_MODULE and name in pi_launch_lanes:
            lane = pi_launch_lanes[name]
            missing.discard(name)
        assigned[lane].append(node)
    if missing:
        raise EvidenceFailure("launcher collection lacks a required native Pi test")
    partition.update((lane, tuple(selected)) for lane, selected in assigned.items())
    return partition


def selection_test_name(node: str, modules: tuple[str, ...]) -> str:
    module, _, selector = node.partition("::")
    name, bracket, parameter = selector.partition("[")
    if (
        module not in modules
        or not node.isprintable()
        or not all(part.isidentifier() for part in name.split("::"))
        or (bracket and not parameter.endswith("]"))
    ):
        raise EvidenceFailure("native selection contains an invalid node ID")
    return name


def selection_bytes(nodes: tuple[str, ...]) -> bytes:
    encoded = "".join(f"{node}\n" for node in nodes).encode("utf-8")
    if not encoded or len(encoded) > MAXIMUM_EVIDENCE_BYTES:
        raise EvidenceFailure("native selection is empty or exceeds its input bound")
    return encoded


def launch_selection_bytes(nodes: tuple[str, ...]) -> bytes:
    for node in nodes:
        selection_test_name(node, LOCAL_RUNTIME_LAUNCH_MODULES)
    return selection_bytes(nodes)


def installed_storage_partition(nodes: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    first: list[str] = []
    second: list[str] = []
    for node in nodes:
        name = selection_test_name(node, (INSTALLED_CONFORMANCE,))
        (second if name in EXTRA_INSTALLED_TESTS else first).append(node)
    return {"storage": tuple(first), STORAGE_EXTRA_INSTALLED_LANE: tuple(second)}


def write_native_selection(
    complete: Path, runner_temp: Path, encoded: bytes, prefix: str
) -> Path:
    runner_temp = runner_temp.resolve(strict=True)
    if runner_temp.is_relative_to(Path.cwd().resolve()):
        raise EvidenceFailure("native selection directory is inside the checkout")
    output = Path(tempfile.mkdtemp(prefix=prefix, dir=runner_temp))
    selection = output / SELECTION_FILE
    for path in (selection, complete.with_name(SELECTION_FILE)):
        with path.open("xb") as stream:
            stream.write(encoded)
    return selection


def write_launch_selection(
    complete: Path, operating_system: str, python: str, lane: str, runner_temp: Path
) -> Path:
    if not any((operating_system, python) == leg[:2] for leg in ENVIRONMENTS) or (
        lane not in local_runtime_launch_lanes(operating_system)
    ):
        raise EvidenceFailure("unknown native launcher environment or lane")
    selected = local_runtime_partition(
        validated_collection(complete), operating_system
    )[lane]
    return write_native_selection(
        complete, runner_temp, launch_selection_bytes(selected), "kora-launch."
    )


def write_storage_selection(
    complete: Path, operating_system: str, python: str, lane: str, runner_temp: Path
) -> Path:
    if (
        environment_key(operating_system, python) not in SPLIT_STORAGE_ENVIRONMENTS
        or lane not in INSTALLED_STORAGE_LANES
    ):
        raise EvidenceFailure("unknown native installed Storage environment or lane")
    selected = installed_storage_partition(validated_collection(complete))[lane]
    return write_native_selection(
        complete, runner_temp, selection_bytes(selected), "kora-storage."
    )


def is_general(node: str) -> bool:
    if node.partition("[")[0] in WORKER_GRAPH_TESTS:
        return False
    module = module_of(node)
    return not any(
        module == path or module.startswith(f"{path}/") for path in SPECIAL_PATHS
    )


def general_nodes(nodes: Iterable[str]) -> tuple[str, ...]:
    return tuple(node for node in nodes if is_general(node))


def environment_durations(table: Table, key: str) -> Durations:
    durations = table.environments.get(key)
    if durations is None:
        raise EvidenceFailure("the lane duration table lacks an environment")
    return durations


def expected_files(operating_system: str, python: str, lane: str) -> frozenset[str]:
    files = {"tests.stdout", "tests.stderr", "tests.exit"}
    if lane in SINGLE_REPORT_LANES:
        files.add("junit.xml")
        selected = lane in local_runtime_launch_lanes(operating_system) or (
            environment_key(operating_system, python) in SPLIT_STORAGE_ENVIRONMENTS
            and lane in INSTALLED_STORAGE_LANES
        )
        if selected or lane == STORAGE_SOURCE_LANE:
            files.update(COLLECTION_FILES)
        if selected:
            files.add(SELECTION_FILE)
    else:
        files.update(COLLECTION_FILES)
        files.update(
            f"{name}.{suffix}"
            for name in CHILD_NAMES
            for suffix in ("log", "xml", "exit")
        )
    return frozenset(files)


def report_names(lane: str) -> tuple[str, ...]:
    return ("junit",) if lane in SINGLE_REPORT_LANES else CHILD_NAMES


def validate_lane(directory: Path, receipt: LaneReceipt) -> dict[str, frozenset[str]]:
    expected = expected_files(receipt.operating_system, receipt.python, receipt.lane)
    if receipt.files.keys() != expected:
        raise EvidenceFailure("scaffold receipt has unexpected file coverage")
    if frozenset(path.name for path in directory.iterdir()) != expected | {
        "receipt.json"
    }:
        raise EvidenceFailure("scaffold artifact has unexpected file coverage")
    if receipt.arguments != lane_arguments(
        receipt.operating_system, receipt.python, receipt.lane
    ):
        raise EvidenceFailure("scaffold receipt has different pytest arguments")
    for filename, digest in receipt.files.items():
        encoded = evidence_bytes(directory / filename)
        if hashlib.sha256(encoded).hexdigest() != digest:
            raise EvidenceFailure("scaffold evidence hash differs from its receipt")
        if filename.endswith(".exit") and encoded != b"0\n":
            raise EvidenceFailure("scaffold execution did not succeed")
    reports: dict[str, frozenset[str]] = {}
    for name in report_names(receipt.lane):
        report = directory / f"{name}.xml"
        nodes = junit_nodes(report, 16777216)
        if not nodes or any(nodes & other for other in reports.values()):
            raise EvidenceFailure("lane children overlap or are empty")
        if receipt.lane not in SINGLE_REPORT_LANES or receipt.lane == WORKER_GRAPH_LANE:
            junit_milliseconds(report)
        reports[name] = nodes
    if receipt.lane == "local-runtime":
        validate_local_runtime(receipt.operating_system, reports["junit"])
    if receipt.lane == WORKER_GRAPH_LANE:
        branches = (
            f"{TEAM_BRANCH_TEST}[{database}-branch-{harness}]"
            for database in receipt.databases.split(",")
            for harness in ("codex", "pi", "claude")
        )
        if reports["junit"] != identities((*branches, PERSONAL_COVERAGE_TEST)):
            raise EvidenceFailure("Worker graph results differ from the required cases")
    return reports


def record_lane(
    directory: Path,
    run_id: str,
    run_attempt: str,
    checkout_revision: str,
    requested_revision: str,
    operating_system: str,
    python: str,
    databases: str,
    lane: str,
    arguments: tuple[str, ...],
) -> LaneReceipt:
    limit = general_lane_limit(environment_key(operating_system, python))
    if (operating_system, python, databases) not in ENVIRONMENTS or (
        lane not in evidenced_lanes(operating_system, python, limit, "schedule")
    ):
        raise EvidenceFailure("scaffold execution has an unknown environment or lane")
    receipt = LaneReceipt.model_validate(
        {
            "version": 2,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "checkout_revision": checkout_revision,
            "requested_revision": requested_revision,
            "operating_system": operating_system,
            "python": python,
            "databases": databases,
            "lane": lane,
            "arguments": arguments,
            "files": {
                filename: hashlib.sha256(
                    evidence_bytes(directory / filename)
                ).hexdigest()
                for filename in expected_files(operating_system, python, lane)
            },
        }
    )
    (directory / "receipt.json").write_text(receipt.model_dump_json(indent=2))
    validate_lane(directory, receipt)
    return receipt


def planned_count(text: str, key: str) -> int:
    if COUNT.fullmatch(text) is None or int(text) > general_lane_limit(key):
        raise EvidenceFailure("the planned general lane count is invalid")
    return int(text)


def planned_counts(text: str) -> dict[str, int]:
    document: object = json.loads(text, object_pairs_hook=unique_object)
    if not isinstance(document, dict):
        raise EvidenceFailure("the planned lane counts are not an object")
    expected = {environment_key(system, python) for system, python, _ in ENVIRONMENTS}
    counts: dict[str, int] = {}
    for key, value in cast(dict[str, object], document).items():
        if key not in expected or type(value) is not int:
            raise EvidenceFailure("the planned lane counts are invalid")
        if not 1 <= value <= general_lane_limit(key):
            raise EvidenceFailure("the planned general lane count is invalid")
        counts[key] = value
    if counts.keys() != expected:
        raise EvidenceFailure("the planned lane counts lack an environment")
    return counts


def matrix_rows(counts: Mapping[str, int]) -> dict[str, list[MatrixRow]]:
    rows: dict[str, list[MatrixRow]] = {"linux": [], "macos": [], "macos_general": []}
    for system, python, databases in ENVIRONMENTS:
        count = counts[environment_key(system, python)]
        for lane in (
            *((MACOS_TYPE_CHECK_LANE,) if system == MACOS else ()),
            STATIC_CHECK_LANE,
            *special_lanes(system, python),
            WORKER_GRAPH_LANE,
            *general_lanes(count),
        ):
            rows[matrix_of(system, python, lane)].append(
                {
                    "os": system,
                    "python": python,
                    "databases": databases,
                    "lane": lane,
                    "lanes": count,
                    "pytest-arguments": " ".join(
                        matrix_arguments(system, python, lane)
                    ),
                }
            )
    rows["linux"].sort(key=lambda row: str(row["lane"]).startswith("general-"))
    rows["macos"].sort(
        key=lambda row: (
            row["lane"] == STORAGE_SOURCE_LANE,
            row["lane"] in INSTALLED_STORAGE_LANES,
            row["lane"]
            in (
                MACOS_PI_TOOLS_LANE,
                MACOS_PI_SEQUENCE_LANE,
                MACOS_PI_INSTALLATION_LANE,
                MACOS_LAUNCH_CHECKS_LANE,
            ),
            row["lane"] in ("local-runtime", EXTRA_RUNTIME_LANE),
        )
    )
    return rows


def matrix_of(operating_system: str, python: str, lane: str) -> str:
    if operating_system != MACOS:
        return "linux"
    if lane in special_lanes(operating_system, python) or lane in (
        STATIC_CHECK_LANE,
        MACOS_TYPE_CHECK_LANE,
    ):
        return "macos"
    return "macos_general"


def compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def capacity_line(
    key: str, nodes: Iterable[str], durations: Durations, plan: Plan
) -> str:
    estimated = estimates(nodes, durations)
    unknown = Counter(
        module_of(node) for node in estimated if module_of(node) not in durations
    )
    rate = unrecorded_rate(durations)
    limit = general_lane_limit(key)
    total = sum(estimated.values())
    remaining = limit * CHILDREN * TARGET_MILLISECONDS - total
    required = str(len(plan)) if plan else projected_lanes(estimated, durations)
    peak = (
        f"{max(child.milliseconds for lane in plan for child in lane) / 1000:.1f} s"
        if plan
        else "no admitted plan"
    )

    def additional(count: int) -> str:
        added = {f"<new module>::test[{i}]": rate for i in range(count)}
        return projected_lanes(estimated | added, durations)

    def module_label(module: str) -> str:
        if module not in durations:
            return "new module"
        name = module.rpartition("/")[2]
        return (
            name
            if re.fullmatch(r"test_[a-z0-9_]{1,80}\.py", name)
            else "recorded module"
        )

    slower = {node: (cost * 11 + 9) // 10 for node, cost in estimated.items()}
    outlier = estimated | {"<long test>::test": TARGET_MILLISECONDS * 2}
    costs: Counter[str] = Counter()
    for node, cost in estimated.items():
        costs[module_of(node)] += cost
    largest = ", ".join(
        f"{module_label(module)} {ms / 1000:.1f}" for module, ms in costs.most_common(3)
    )
    return (
        f"{key}: {len(estimated)} general tests, {total / 1000:.1f} s planned in "
        f"{required}/{limit} lanes, largest child {peak}. "
        f"Budget remaining {remaining / 1000:+.1f} s. "
        f"{unknown.total()} tests in {len(unknown)} new modules at {rate} ms each. "
        f"Largest modules (s): {largest}. "
        f"Projected lanes with 181 new tests: {additional(181)}, "
        f"with 500 new tests: {additional(500)}, "
        f"with 10% slower tests: {projected_lanes(slower, durations)}, "
        f"with one extra 420 s test: {projected_lanes(outlier, durations)}."
    )


def plan_outputs(
    linux: Path, macos: Path, table: Table, summary: TextIO | None = None
) -> dict[str, str]:
    collections = {
        "ubuntu-24.04": general_nodes(validated_collection(linux)),
        MACOS: general_nodes(validated_collection(macos)),
    }
    counts: dict[str, int] = {}
    failures: list[str] = []
    for system, python, _ in ENVIRONMENTS:
        key = environment_key(system, python)
        nodes = collections[system]
        durations = environment_durations(table, key)
        try:
            plan = minimum_plan(nodes, durations, maximum_lanes=general_lane_limit(key))
        except PlanFailure as error:
            failures.append(f"{key}: {error}")
            plan = ()
        else:
            counts[key] = len(plan)
        line = capacity_line(key, nodes, durations, plan)
        sys.stderr.write(line + "\n")
        if summary is not None:
            summary.write(f"- {line}\n")
    if failures:
        raise PlanFailure("; ".join(failures))
    rows = matrix_rows(counts)
    return {
        "linux": compact({"include": rows["linux"]}),
        "macos": compact({"include": rows["macos"]}),
        "macos_general": compact({"include": rows["macos_general"]}),
        "lanes": compact(counts),
    }


def write_assignment(
    complete: Path,
    operating_system: str,
    python: str,
    lane: str,
    lanes: str,
    output: Path,
    table: Table,
) -> tuple[Child, ...]:
    key = environment_key(operating_system, python)
    count = planned_count(lanes, key)
    if lane not in general_lanes(count):
        raise EvidenceFailure("the general lane is outside its planned count")
    if (operating_system, python) not in {(s, p) for s, p, _ in ENVIRONMENTS}:
        raise EvidenceFailure("scaffold execution has an unknown environment or lane")
    nodes = general_nodes(validated_collection(complete))
    durations = environment_durations(table, key)
    plan = assign(nodes, durations, count, maximum_lanes=general_lane_limit(key))
    children = plan[general_lanes(count).index(lane)]
    for name, child in zip(CHILD_NAMES, children, strict=True):
        (output / f"{name}.args").write_text(
            "".join(f"{node}\n" for node in nodes if node in child.nodes)
        )
    return children


def lane_receipt(directory: Path, provenance: tuple[str, ...]) -> LaneReceipt:
    if directory.is_symlink() or not directory.is_dir():
        raise EvidenceFailure("scaffold lane is not an owned directory")
    evidence_bytes(directory / "receipt.json", 16384)
    receipt = LaneReceipt.model_validate(read_json(directory / "receipt.json", 16384))
    actual = (
        receipt.run_id,
        receipt.run_attempt,
        receipt.checkout_revision,
        receipt.requested_revision,
        receipt.operating_system,
        receipt.python,
        receipt.databases,
        receipt.lane,
    )
    if actual != provenance:
        raise EvidenceFailure("scaffold receipt has mismatched provenance")
    return receipt


def require_assignment(
    children: tuple[Child, ...], reports: Mapping[str, frozenset[str]]
) -> None:
    for name, child in zip(CHILD_NAMES, children, strict=True):
        if reports[name] != frozenset(identity(node) for node in child.nodes):
            raise EvidenceFailure("a general lane child differs from its assignment")


def lane_timings(
    directory: Path, key: str, lane: str, children: tuple[Child, ...]
) -> list[ChildTiming]:
    return [
        ChildTiming(
            key,
            lane,
            name,
            child.milliseconds,
            sum(junit_milliseconds(directory / f"{name}.xml").values()),
        )
        for name, child in zip(CHILD_NAMES, children, strict=True)
    ]


def observed_timings(
    root: Path, run_attempt: str, counts: Mapping[str, int], table: Table, event: str
) -> Iterator[list[ChildTiming]]:
    for system, python, _ in ENVIRONMENTS:
        key = environment_key(system, python)
        reference: frozenset[str] | None = None
        plan: Plan = ()
        for index, lane in enumerate(
            evidenced_general_lanes(system, counts[key], event)
        ):
            directory = root / artifact_name(run_attempt, system, python, lane)
            collected = frozenset(validated_collection(directory / "complete.txt"))
            if reference is None:
                reference = collected
                plan = assign(
                    general_nodes(reference),
                    environment_durations(table, key),
                    counts[key],
                    maximum_lanes=general_lane_limit(key),
                )
            elif collected != reference:
                raise EvidenceFailure("general lanes collected different tests")
            yield lane_timings(directory, key, lane, plan[index])


def unavailable_evidence(
    root: Path, run_attempt: str, counts: Mapping[str, int], event: str
) -> Iterator[str]:
    for system, python, _ in ENVIRONMENTS:
        key = environment_key(system, python)
        for lane in evidenced_lanes(system, python, counts[key], event):
            directory = root / artifact_name(run_attempt, system, python, lane)
            missing: list[str] = []
            reports = (f"{name}.xml" for name in report_names(lane))
            for name in ("receipt.json", *reports):
                path = directory / name
                if (
                    directory.is_symlink()
                    or path.is_symlink()
                    or not path.is_file()
                    or not path.stat().st_size
                ):
                    missing.append(name)
            if missing:
                yield f"- {key} {lane} — {', '.join(missing)}\n"


def report_timings(
    root: Path,
    run_attempt: str,
    counts: Mapping[str, int],
    table: Table,
    event: str,
    output: TextIO,
    summary: TextIO,
) -> None:
    gaps = list(unavailable_evidence(root, run_attempt, counts, event))
    if gaps:
        summary.write("### Unavailable lane evidence\n\n")
        summary.writelines(gaps)
    for timings in observed_timings(root, run_attempt, counts, table, event):
        output.write("".join(map(timing_lines, timings)))
        output.flush()


def verify_general_lanes(
    root: Path,
    run_attempt: str,
    operating_system: str,
    python: str,
    count: int,
    table: Table,
    reports: Mapping[str, Mapping[str, frozenset[str]]],
) -> frozenset[str]:
    key = environment_key(operating_system, python)
    collections = (
        frozenset(
            validated_collection(
                root
                / artifact_name(run_attempt, operating_system, python, lane)
                / "complete.txt"
            )
        )
        for lane in general_lanes(count)
    )
    reference = next(collections)
    if any(nodes != reference for nodes in collections):
        raise EvidenceFailure("general lanes collected different tests")
    ordered = sorted(reference)
    complete = identities(ordered)
    scheduled = scheduled_modules(operating_system)
    if any(scheduled_owner(node, scheduled) for node in complete):
        raise EvidenceFailure("scaffold collection contains scheduled modules")
    plan = assign(
        general_nodes(ordered),
        environment_durations(table, key),
        count,
        maximum_lanes=general_lane_limit(key),
    )
    for lane, children in zip(general_lanes(count), plan, strict=True):
        require_assignment(children, reports[lane])
    return complete


def verify_local_runtime_lanes(
    root: Path,
    run_attempt: str,
    operating_system: str,
    python: str,
    reports: Mapping[str, Mapping[str, frozenset[str]]],
) -> None:
    collections: list[frozenset[str]] = []
    for lane in local_runtime_launch_lanes(operating_system):
        directory = root / artifact_name(run_attempt, operating_system, python, lane)
        nodes = validated_collection(directory / "complete.txt")
        collections.append(frozenset(nodes))
        partition = local_runtime_partition(nodes, operating_system)
        selection = evidence_bytes(directory / SELECTION_FILE)
        if selection != launch_selection_bytes(partition[lane]):
            raise EvidenceFailure(
                "launcher selection differs from its ordered assignment"
            )
        extra = partition[EXTRA_RUNTIME_LANE]
        if {module_of(node) for node in extra} != set(EXTRA_RUNTIME_MODULES):
            raise EvidenceFailure(
                "local-runtime collection lacks an assigned local-runtime module"
            )
        for owner in (lane, "local-runtime", EXTRA_RUNTIME_LANE):
            if reports[owner]["junit"] != identities(partition[owner]):
                raise EvidenceFailure(
                    "local-runtime lanes do not match their collection partition"
                )
    if any(nodes != collections[0] for nodes in collections[1:]):
        raise EvidenceFailure("launcher lanes collected different tests")


def storage_inventory(
    collected: Path, excluded: tuple[str, ...] = ()
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    source: list[str] = []
    installed: list[str] = []
    for node in validated_collection(collected):
        module = module_of(node)
        if module == INSTALLED_CONFORMANCE:
            installed.append(node)
        elif (
            module in STORAGE_SOURCE_ARGUMENTS
            or module.startswith(f"{STORAGE_SOURCE_ARGUMENTS[0]}/")
        ) and (module not in excluded and not {"", ".", ".."} & set(module.split("/"))):
            source.append(node)
        else:
            raise EvidenceFailure("Storage collection contains an unassigned path")
    return tuple(source), tuple(installed)


def verify_split_storage(
    root: Path,
    run_attempt: str,
    operating_system: str,
    python: str,
    reports: Mapping[str, Mapping[str, frozenset[str]]],
) -> None:
    source_directory = root / artifact_name(
        run_attempt, operating_system, python, STORAGE_SOURCE_LANE
    )
    excluded = SCHEDULED_MACOS_STORAGE_MODULES if operating_system == MACOS else ()
    source, installed = storage_inventory(source_directory / "complete.txt", excluded)
    if reports[STORAGE_SOURCE_LANE]["junit"] != identities(source):
        raise EvidenceFailure("Source Storage differs from its collection")
    inventory = frozenset(installed)
    for lane in INSTALLED_STORAGE_LANES:
        directory = root / artifact_name(run_attempt, operating_system, python, lane)
        collected = validated_collection(directory / "complete.txt")
        if frozenset(collected) != inventory:
            raise EvidenceFailure("Installed Storage collections differ")
        selected = installed_storage_partition(collected)[lane]
        if evidence_bytes(directory / SELECTION_FILE) != selection_bytes(selected):
            raise EvidenceFailure("Installed Storage selection is not its assignment")
        if reports[lane]["junit"] != identities(selected):
            raise EvidenceFailure("Installed Storage results are not its assignment")


def verify_scaffold(
    root: Path,
    run_id: str,
    run_attempt: str,
    checkout_revision: str,
    requested_revision: str,
    counts: Mapping[str, int],
    table: Table,
    event: str,
) -> Verification:
    expected = {
        artifact_name(run_attempt, system, python, lane)
        for system, python, _ in ENVIRONMENTS
        for lane in evidenced_lanes(
            system, python, counts[environment_key(system, python)], event
        )
    }
    if {path.name for path in root.iterdir()} != expected:
        raise EvidenceFailure(
            "scaffold evidence does not cover exactly the planned lanes"
        )
    total = 0
    for system, python, databases in ENVIRONMENTS:
        count = counts[environment_key(system, python)]
        reports: dict[str, dict[str, frozenset[str]]] = {}
        for lane in evidenced_lanes(system, python, count, event):
            directory = root / artifact_name(run_attempt, system, python, lane)
            provenance = (
                run_id,
                run_attempt,
                checkout_revision,
                requested_revision,
                system,
                python,
                databases,
                lane,
            )
            reports[lane] = validate_lane(
                directory, lane_receipt(directory, provenance)
            )
        inventories = [nodes for lane in reports.values() for nodes in lane.values()]
        combined = frozenset[str]().union(*inventories)
        if sum(len(nodes) for nodes in inventories) != len(combined):
            raise EvidenceFailure("scaffold lanes contain duplicate tests")
        verify_local_runtime_lanes(root, run_attempt, system, python, reports)
        if environment_key(system, python) in SPLIT_STORAGE_ENVIRONMENTS:
            verify_split_storage(root, run_attempt, system, python, reports)
        if evidenced_general_lanes(system, count, event):
            complete = verify_general_lanes(
                root, run_attempt, system, python, count, table, reports
            )
            if combined != complete:
                raise EvidenceFailure(
                    "scaffold lanes do not partition the complete suite"
                )
        total += len(combined)
    return Verification(len(ENVIRONMENTS), len(expected), total)


def timing_lines(timing: ChildTiming) -> str:
    planned = f"{timing.planned / 1000:.1f} s"
    recorded = f"{timing.recorded / 1000:.1f} s"
    child = f"{timing.environment} {timing.lane} {timing.child}"
    line = f"{child}: planned {planned}, recorded {recorded}\n"
    if timing.recorded * 4 > timing.planned * 5:
        line += (
            f"::notice title=Scaffold lane plan::{child} "
            f"recorded {recorded} against a plan of {planned}; "
            "refresh scripts/ci/lane_durations.json\n"
        )
    return line


def compare_durations(artifacts: Path, current: Table, candidate: Table) -> None:
    collections = {
        match["environment"]: directory / "complete.txt"
        for directory in artifacts.iterdir()
        if (match := ARTIFACT.fullmatch(directory.name))
        and match["lane"] == "general-1"
    }
    for system, python, _ in ENVIRONMENTS:
        key = environment_key(system, python)
        if key not in collections:
            raise PlanFailure(f"missing collection for {key}")
        nodes = general_nodes(validated_collection(collections[key]))
        for label, profile in (("Current", current), ("Candidate", candidate)):
            durations = environment_durations(profile, key)
            try:
                plan = minimum_plan(
                    nodes, durations, maximum_lanes=general_lane_limit(key)
                )
            except PlanFailure:
                plan = ()
            line = capacity_line(key, nodes, durations, plan)
            sys.stderr.write(f"{label} {line}\n")


def refresh_durations(artifacts: Path) -> Table:
    table = recorded_table(
        artifacts,
        validated_collection,
        frozenset(
            environment_key(system, python) for system, python, _ in ENVIRONMENTS
        ),
    )
    compare_durations(artifacts, load_table(), table)
    TABLE.write_text(table_text(table))
    return table


def step_summary() -> TextIO:
    return Path(os.environ.get("GITHUB_STEP_SUMMARY") or os.devnull).open(
        "a", encoding="utf-8"
    )


def main(arguments: list[str]) -> None:
    match arguments:
        case ["scheduled", report, operating_system, lane]:
            result = verify_scheduled(Path(report), operating_system, lane)
            sys.stdout.write(json.dumps(result) + "\n")
        case ["matrix", linux, macos]:
            with step_summary() as summary:
                outputs = plan_outputs(Path(linux), Path(macos), load_table(), summary)
            sys.stdout.write(
                "".join(f"{name}={value}\n" for name, value in outputs.items())
            )
        case ["assign", complete, operating_system, python, lane, lanes, output]:
            children = write_assignment(
                Path(complete),
                operating_system,
                python,
                lane,
                lanes,
                Path(output),
                load_table(),
            )
            for name, child in zip(CHILD_NAMES, children, strict=True):
                sys.stdout.write(
                    f"{lane} {name}: {len(child.nodes)} tests, "
                    f"{child.milliseconds / 1000:.1f} s planned\n"
                )
        case ["select-launch", complete, operating_system, python, lane, runner_temp]:
            selection_path = write_launch_selection(
                Path(complete), operating_system, python, lane, Path(runner_temp)
            )
            sys.stdout.write(f"{selection_path}\n")
        case ["select-storage", complete, operating_system, python, lane, runner_temp]:
            selection_path = write_storage_selection(
                Path(complete), operating_system, python, lane, Path(runner_temp)
            )
            sys.stdout.write(f"{selection_path}\n")
        case [
            "record",
            directory,
            run_id,
            attempt,
            checkout,
            requested,
            operating_system,
            python,
            databases,
            lane,
            *selection,
        ]:
            record_lane(
                Path(directory),
                run_id,
                attempt,
                checkout,
                requested,
                operating_system,
                python,
                databases,
                lane,
                tuple(selection),
            )
        case ["durations", artifacts]:
            table = refresh_durations(Path(artifacts))
            for key, durations in sorted(table.environments.items()):
                total = sum(record.milliseconds for record in durations.values())
                sys.stdout.write(
                    f"{key}: {len(durations)} modules, {total / 1000:.1f} s\n"
                )
        case ["timings", directory, attempt, lanes, event]:
            with step_summary() as summary:
                report_timings(
                    Path(directory),
                    attempt,
                    planned_counts(lanes),
                    load_table(),
                    event,
                    sys.stdout,
                    summary,
                )
        case ["verify", directory, run_id, attempt, checkout, requested, lanes, event]:
            verification = verify_scaffold(
                Path(directory),
                run_id,
                attempt,
                checkout,
                requested,
                planned_counts(lanes),
                load_table(),
                event,
            )
            summary = {
                "environments": verification.environments,
                "lanes": verification.lanes,
                "tests": verification.tests,
            }
            sys.stdout.write(json.dumps(summary) + "\n")
        case _:
            raise EvidenceFailure("unknown scaffold evidence operation")


if __name__ == "__main__":
    main(sys.argv[1:])
