import hashlib
import json
import re
import stat
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, TextIO, cast

from pydantic import Field, StrictStr

from kora.protocols.common import BoundaryModel
from scripts.ci.lane_plan import (
    CHILDREN,
    EXTRA_RUNTIME_LANE,
    MACOS_EXTRA_LAUNCH_LANE,
    MACOS_ONLY_LAUNCH_LANES,
    MACOS_PI_SEQUENCE_LANE,
    MACOS_PI_TOOLS_LANE,
    MANAGED_SQLITE_LANE,
    MAXIMUM_LANES,
    SPECIAL_LANES,
    STORAGE_EXTRA_INSTALLED_LANE,
    STORAGE_SOURCE_LANE,
    TABLE,
    UBUNTU_PYTHON_FLOOR,
    UBUNTU_PYTHON_FLOOR_MAXIMUM_LANES,
    Child,
    Durations,
    Table,
    assign,
    identity,
    junit_milliseconds,
    lane_count,
    load_table,
    local_runtime_launch_lanes,
    module_of,
    recorded_table,
    table_text,
)
from tests.measurements.storage_evidence_common import (
    EvidenceFailure,
    junit_nodes,
    read_json,
    unique_object,
)
from tests.support.run_event_predecessor import (
    PREDECESSOR_SELECTION,
    predecessor_selection,
)

Environment = tuple[str, str, str]
MANAGED_SQLITE_ENVIRONMENT: Environment = ("macos-15", "3.11.17", "sqlite")
ENVIRONMENTS: tuple[Environment, ...] = (
    ("ubuntu-24.04", "3.11.17", "sqlite,postgresql"),
    ("ubuntu-24.04", "3.15.0", "sqlite,postgresql"),
    MANAGED_SQLITE_ENVIRONMENT,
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
MANAGED_SQLITE_NODE = (
    "tests/db/run_event_maintenance_installed_fixture.py"
    "::test_installed_sqlite_managed_transition"
)
LOCAL_RUNTIME_SELECTION = ("-m", "not measurement")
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
    f"{LOCAL_RUNTIME_PATH}/test_launcher.py",
    f"{LOCAL_RUNTIME_PATH}/test_bound_native_launch.py",
    f"{LOCAL_RUNTIME_PATH}/test_claude_runtime_launcher.py",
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
MACOS_LAUNCH_POSITIONS = (0, 0, 1, 1, 2)
SELECTION_FILE = "selection.txt"
SELECTION_ARGUMENT = f"@{SELECTION_FILE}"
FLOOR_INSTALLED_LANES = ("storage", STORAGE_EXTRA_INSTALLED_LANE)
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
    MANAGED_SQLITE_LANE: (MANAGED_SQLITE_NODE,),
}
SINGLE_REPORT_LANES = (
    *SPECIAL_LANES,
    *MACOS_ONLY_LAUNCH_LANES,
    STORAGE_SOURCE_LANE,
    STORAGE_EXTRA_INSTALLED_LANE,
    MANAGED_SQLITE_LANE,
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


def general_lane_limit(key: str) -> int:
    if key == UBUNTU_PYTHON_FLOOR:
        return UBUNTU_PYTHON_FLOOR_MAXIMUM_LANES
    return MAXIMUM_LANES


def artifact_name(
    run_attempt: str, operating_system: str, python: str, lane: str
) -> str:
    if COUNT.fullmatch(run_attempt) is None:
        raise EvidenceFailure("scaffold run attempt is invalid")
    return f"scaffold-tests-attempt-{run_attempt}-{operating_system}-{python}-{lane}"


def general_lanes(count: int) -> tuple[str, ...]:
    return tuple(f"general-{index}" for index in range(1, count + 1))


def special_lanes(operating_system: str, python: str) -> tuple[str, ...]:
    if (operating_system, python) == MANAGED_SQLITE_ENVIRONMENT[:2]:
        return (*SPECIAL_LANES, *MACOS_ONLY_LAUNCH_LANES, MANAGED_SQLITE_LANE)
    if environment_key(operating_system, python) == UBUNTU_PYTHON_FLOOR:
        return (*SPECIAL_LANES, STORAGE_EXTRA_INSTALLED_LANE)
    return SPECIAL_LANES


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
    source_owner = operating_system == MACOS or (
        environment_key(operating_system, python) == UBUNTU_PYTHON_FLOOR
    )
    return (
        *special_lanes(operating_system, python),
        *((STORAGE_SOURCE_LANE,) if source_owner else ()),
        *evidenced_general_lanes(operating_system, count, event),
    )


def matrix_arguments(operating_system: str, python: str, lane: str) -> tuple[str, ...]:
    if operating_system == MACOS:
        if lane == "storage":
            return (INSTALLED_CONFORMANCE,)
        if lane == STATIC_CHECK_LANE:
            return STORAGE_SOURCE_ARGUMENTS
    if environment_key(operating_system, python) == UBUNTU_PYTHON_FLOOR:
        if lane in FLOOR_INSTALLED_LANES:
            return (SELECTION_ARGUMENT,)
        if lane == STATIC_CHECK_LANE:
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
        "local-runtime",
        EXTRA_RUNTIME_LANE,
        *local_runtime_launch_lanes(operating_system),
    ):
        return (*LOCAL_RUNTIME_SELECTION, *arguments)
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
            r"|local-runtime(?:-2|-launch-[12345])?|managed-sqlite)$"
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
    python: Literal["3.11.17", "3.15.0"]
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
    lanes = local_runtime_launch_lanes(operating_system)
    ordered = sorted(launch_nodes)
    positions = (0, 1)
    if INSTALLED_PI_SUITE not in ordered:
        raise EvidenceFailure("launcher collection lacks the installed Pi suite")
    owners = {node: 1 for node in ordered if module_of(node) == PI_SUITE_MODULE}
    ordered = [node for node in ordered if node not in owners]
    if operating_system == MACOS:
        if INSTALLED_PI_READ not in ordered:
            raise EvidenceFailure(
                "macOS launcher collection lacks the installed Pi Read test"
            )
        owners[INSTALLED_PI_READ] = lanes.index(MACOS_EXTRA_LAUNCH_LANE)
        tools_lane = lanes.index(MACOS_PI_TOOLS_LANE)
        tools = (node for node in ordered if module_of(node) == PI_NATIVE_TOOLS_MODULE)
        for position, node in enumerate(tools, start=1):
            owners[node] = 0 if position % 5 == 0 else tools_lane
        ordered = [node for node in ordered if node not in owners]
        positions = MACOS_LAUNCH_POSITIONS
    owners.update(
        (node, positions[index % len(positions)]) for index, node in enumerate(ordered)
    )
    if operating_system == MACOS:
        second_native = (
            node
            for node in ordered
            if owners[node] == 1 and module_of(node) == PI_NATIVE_LAUNCH_MODULE
        )
        for position, node in enumerate(second_native, start=1):
            if position % 2:
                owners[node] = lanes.index(MACOS_EXTRA_LAUNCH_LANE)
        sequence_lane = lanes.index(MACOS_PI_SEQUENCE_LANE)
        for node in ordered:
            if module_of(node) == INSTALLED_PI_SEQUENCE_MODULE:
                owners[node] = sequence_lane
    for index, lane in enumerate(lanes):
        partition[lane] = tuple(node for node in launch_nodes if owners[node] == index)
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
        environment_key(operating_system, python) != UBUNTU_PYTHON_FLOOR
        or lane not in FLOOR_INSTALLED_LANES
    ):
        raise EvidenceFailure("unknown native installed Storage environment or lane")
    selected = installed_storage_partition(validated_collection(complete))[lane]
    return write_native_selection(
        complete, runner_temp, selection_bytes(selected), "kora-storage."
    )


def is_general(node: str) -> bool:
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
            environment_key(operating_system, python) == UBUNTU_PYTHON_FLOOR
            and lane in FLOOR_INSTALLED_LANES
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
        if receipt.lane not in SINGLE_REPORT_LANES:
            junit_milliseconds(report)
        reports[name] = nodes
    if receipt.lane == "local-runtime":
        validate_local_runtime(receipt.operating_system, reports["junit"])
    if receipt.lane == MANAGED_SQLITE_LANE and reports["junit"] != frozenset(
        {identity(MANAGED_SQLITE_NODE)}
    ):
        raise EvidenceFailure("managed SQLite evidence has different JUnit identities")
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
    environment = (operating_system, python, databases)
    limit = general_lane_limit(environment_key(operating_system, python))
    if environment not in ENVIRONMENTS or (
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


def environment_counts(
    collections: Mapping[str, tuple[str, ...]], table: Table
) -> dict[str, int]:
    return {
        key: lane_count(
            general_nodes(collections[key]),
            environment_durations(table, key),
            maximum_lanes=general_lane_limit(key),
        )
        for key in (
            environment_key(system, python) for system, python, _ in ENVIRONMENTS
        )
    }


def matrix_rows(counts: Mapping[str, int]) -> dict[str, list[MatrixRow]]:
    rows: dict[str, list[MatrixRow]] = {"linux": [], "macos": [], "macos_general": []}
    for environment in ENVIRONMENTS:
        system, python, databases = environment
        count = counts[environment_key(system, python)]
        for lane in (
            STATIC_CHECK_LANE,
            *special_lanes(system, python),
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
    return rows


def matrix_of(operating_system: str, python: str, lane: str) -> str:
    if operating_system != MACOS:
        return "linux"
    if lane in special_lanes(operating_system, python) or lane == STATIC_CHECK_LANE:
        return "macos"
    return "macos_general"


def compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def plan_outputs(linux: Path, macos: Path, table: Table) -> dict[str, str]:
    collections = {
        environment_key(system, python): validated_collection(
            macos if system == "macos-15" else linux
        )
        for system, python, _ in ENVIRONMENTS
    }
    counts = environment_counts(collections, table)
    rows = matrix_rows(counts)
    for key, count in counts.items():
        nodes = general_nodes(collections[key])
        plan = assign(
            nodes,
            environment_durations(table, key),
            count,
            maximum_lanes=general_lane_limit(key),
        )
        largest = max(child.milliseconds for lane in plan for child in lane)
        planned = sum(child.milliseconds for lane in plan for child in lane)
        sys.stderr.write(
            f"{key}: {len(nodes)} general tests, {planned / 1000:.1f} s planned in "
            f"{count} lanes, largest child {largest / 1000:.1f} s\n"
        )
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
    directory: Path, key: str, lane: str, count: int, table: Table
) -> list[ChildTiming]:
    nodes = general_nodes(validated_collection(directory / "complete.txt"))
    plan = assign(
        nodes,
        environment_durations(table, key),
        count,
        maximum_lanes=general_lane_limit(key),
    )
    return [
        ChildTiming(
            key,
            lane,
            name,
            child.milliseconds,
            sum(junit_milliseconds(directory / f"{name}.xml").values()),
        )
        for name, child in zip(
            CHILD_NAMES, plan[general_lanes(count).index(lane)], strict=True
        )
    ]


def observed_timings(
    root: Path, run_attempt: str, counts: Mapping[str, int], table: Table, event: str
) -> Iterator[list[ChildTiming]]:
    for system, python, _ in ENVIRONMENTS:
        key = environment_key(system, python)
        for lane in evidenced_general_lanes(system, counts[key], event):
            directory = root / artifact_name(run_attempt, system, python, lane)
            yield lane_timings(directory, key, lane, counts[key], table)


def report_timings(
    root: Path,
    run_attempt: str,
    counts: Mapping[str, int],
    table: Table,
    event: str,
    output: TextIO,
) -> None:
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
    collections = [
        frozenset(
            validated_collection(
                root
                / artifact_name(run_attempt, operating_system, python, lane)
                / "complete.txt"
            )
        )
        for lane in general_lanes(count)
    ]
    if any(nodes != collections[0] for nodes in collections):
        raise EvidenceFailure("general lanes collected different tests")
    ordered = sorted(collections[0])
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


def verify_macos_storage(
    directory: Path, reports: Mapping[str, Mapping[str, frozenset[str]]]
) -> None:
    source, installed = storage_inventory(
        directory / "complete.txt", SCHEDULED_MACOS_STORAGE_MODULES
    )
    if reports[STORAGE_SOURCE_LANE]["junit"] != identities(source) or (
        reports["storage"]["junit"] != identities(installed)
    ):
        raise EvidenceFailure(
            "macOS storage results differ from their collection partition"
        )


def verify_linux_floor_storage(
    root: Path,
    run_attempt: str,
    operating_system: str,
    python: str,
    reports: Mapping[str, Mapping[str, frozenset[str]]],
) -> None:
    source_directory = root / artifact_name(
        run_attempt, operating_system, python, STORAGE_SOURCE_LANE
    )
    source, installed = storage_inventory(source_directory / "complete.txt")
    if reports[STORAGE_SOURCE_LANE]["junit"] != identities(source):
        raise EvidenceFailure("Linux source Storage differs from its collection")
    inventory = frozenset(installed)
    for lane in FLOOR_INSTALLED_LANES:
        directory = root / artifact_name(run_attempt, operating_system, python, lane)
        collected = validated_collection(directory / "complete.txt")
        if frozenset(collected) != inventory:
            raise EvidenceFailure("Linux installed Storage collections differ")
        selected = installed_storage_partition(collected)[lane]
        if evidence_bytes(directory / SELECTION_FILE) != selection_bytes(selected):
            raise EvidenceFailure(
                "Linux installed Storage selection is not its assignment"
            )
        if reports[lane]["junit"] != identities(selected):
            raise EvidenceFailure(
                "Linux installed Storage results are not its assignment"
            )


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
    for environment in ENVIRONMENTS:
        system, python, databases = environment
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
        if system == MACOS:
            verify_macos_storage(
                root / artifact_name(run_attempt, system, python, STORAGE_SOURCE_LANE),
                reports,
            )
        elif environment_key(system, python) == UBUNTU_PYTHON_FLOOR:
            verify_linux_floor_storage(root, run_attempt, system, python, reports)
        if evidenced_general_lanes(system, count, event):
            complete = verify_general_lanes(
                root, run_attempt, system, python, count, table, reports
            )
            auxiliary = reports.get(MANAGED_SQLITE_LANE, {}).get("junit", frozenset())
            if combined - auxiliary != complete:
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


def validate_managed_sqlite_timing_lane(
    directory: Path, run_id: str, attempt: str, revision: str
) -> None:
    system, python, _ = MANAGED_SQLITE_ENVIRONMENT
    if directory.name != artifact_name(attempt, system, python, MANAGED_SQLITE_LANE):
        raise EvidenceFailure(
            "managed SQLite timing lane has a mismatched artifact name"
        )
    receipt = lane_receipt(
        directory,
        (
            run_id,
            attempt,
            revision,
            revision,
            *MANAGED_SQLITE_ENVIRONMENT,
            MANAGED_SQLITE_LANE,
        ),
    )
    validate_lane(directory, receipt)


def refresh_durations(artifacts: Path) -> Table:
    table = recorded_table(
        artifacts,
        validated_collection,
        frozenset(
            environment_key(system, python) for system, python, _ in ENVIRONMENTS
        ),
        validate_managed_sqlite_timing_lane,
    )
    TABLE.write_text(table_text(table))
    return table


def main(arguments: list[str]) -> None:
    match arguments:
        case ["scheduled", report, operating_system, lane]:
            result = verify_scheduled(Path(report), operating_system, lane)
            sys.stdout.write(json.dumps(result) + "\n")
        case ["matrix", linux, macos]:
            outputs = plan_outputs(Path(linux), Path(macos), load_table())
            sys.stdout.write(
                "".join(f"{name}={value}\n" for name, value in outputs.items())
            )
        case [
            ("assign" | "assign-for-ci") as operation,
            complete,
            operating_system,
            python,
            lane,
            lanes,
            output,
        ]:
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
            if operation == "assign-for-ci":
                selection = predecessor_selection(
                    node for child in children for node in child.nodes
                )
                (Path(output) / PREDECESSOR_SELECTION).write_text(f"{selection}\n")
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
            report_timings(
                Path(directory),
                attempt,
                planned_counts(lanes),
                load_table(),
                event,
                sys.stdout,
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
