import hashlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from xml.parsers.expat import ExpatError

import pytest
from pydantic import ValidationError

from kora.ir.json import JsonObject, parse_json_object
from scripts.ci.lane_plan import (
    LOCAL_RUNTIME_LAUNCH_LANES,
    MACOS_EXTRA_LAUNCH_LANE,
    MACOS_LAUNCH_CHECKS_LANE,
    MACOS_ONLY_LAUNCH_LANES,
    MACOS_PI_INSTALLATION_LANE,
    MACOS_PI_SEQUENCE_LANE,
    MACOS_PI_TOOLS_LANE,
    MAXIMUM_LANES,
    STORAGE_EXTRA_INSTALLED_LANE,
    STORAGE_SOURCE_LANE,
    TARGET_MILLISECONDS,
    Durations,
    PlanFailure,
    Record,
    Table,
    assign,
    identity,
    local_runtime_launch_lanes,
    module_of,
)
from tests.measurements.storage_evidence_common import EvidenceFailure
from tests.measurements.storage_evidence_fixture import write_junit
from tests.scaffold_evidence import (
    CHILD_NAMES,
    ENVIRONMENTS,
    INSTALLED_CONFORMANCE,
    INSTALLED_PI_READ,
    INSTALLED_PI_SUITE,
    PI_SUITE_MODULE,
    SCHEDULED_LANES,
    STORAGE_ARGUMENTS,
    STORAGE_SOURCE_ARGUMENTS,
    ChildTiming,
    Verification,
    capacity_line,
    collection_nodes,
    compare_durations,
    environment_key,
    evidenced_lanes,
    general_lanes,
    general_nodes,
    lane_arguments,
    launch_selection_bytes,
    local_runtime_partition,
    matrix_rows,
    observed_timings,
    plan_outputs,
    planned_counts,
    record_lane,
    refresh_durations,
    report_timings,
    required_host_fixtures,
    timing_lines,
    verify_scaffold,
    verify_scheduled,
    write_assignment,
    write_launch_selection,
    write_storage_selection,
)
from tests.support.workflows import job_of, step_list, table, workflow_document

ROOT = Path(__file__).resolve().parents[2]
REVISION = "a" * 40
REQUESTED = "b" * 40
ATTEMPT = "2"
UBUNTU_LANE_COUNTS = (
    ("3.11.18", 24),
    ("3.11.18", 26),
    ("3.11.18", 27),
    ("3.11.18", 30),
    ("3.11.18", 31),
    ("3.11.18", 38),
    ("3.11.18", 39),
    ("3.11.18", 44),
    ("3.11.18", 88),
    ("3.15.3", 24),
    ("3.15.3", 27),
    ("3.15.3", 28),
    ("3.15.3", 31),
    ("3.15.3", 32),
    ("3.15.3", 38),
    ("3.15.3", 39),
    ("3.15.3", 44),
    ("3.15.3", 88),
)
GENERAL_NODES = (
    "tests/test_general.py::TestCase::test_value[sqlite-a::b/c]",
    "tests/test_second.py::test_value",
    "tests/measurements/test_value.py::test_value",
    "tests/api/test_value.py::test_value[sqlite]",
    "tests/api_v2/test_other.py::test_value",
    "tests/engine/test_graph.py::test_value",
    "tests/test_third.py::test_value",
    "tests/test_engine.py::test_value",
    "tests/cli/test_surface.py::test_value",
)
TEAM_BRANCH_TEST = (
    "tests/team_authorization/test_team_local_worker.py"
    "::test_local_worker_executes_branch_over_tls"
)
PERSONAL_COVERAGE_TEST = (
    "tests/api/test_personal_dag_coverage.py"
    "::test_g42_language_checks_coverage_and_customer_totals"
)
STORAGE_NODES = ("tests/plugins/storage/test_value.py::test_value[sqlite]",)
INSTALLED_ASSIGNMENTS = {
    "storage": (f"{INSTALLED_CONFORMANCE}::test_value",),
    STORAGE_EXTRA_INSTALLED_LANE: (
        f"{INSTALLED_CONFORMANCE}::test_installed_fixture_exit_observes_exact_journal[success]",
        f"{INSTALLED_CONFORMANCE}::test_installed_fixture_exit_observes_exact_journal[error]",
    ),
}
INSTALLED_NODES = (
    *INSTALLED_ASSIGNMENTS["storage"],
    *INSTALLED_ASSIGNMENTS[STORAGE_EXTRA_INSTALLED_LANE],
)
SECOND_LOCAL_MODULES = (
    "tests/plugins/runtime/local/test_accepted_socket.py",
    "tests/plugins/runtime/local/test_agent_credentials.py",
    "tests/plugins/runtime/local/test_agent_logging.py",
    "tests/plugins/runtime/local/test_agent_output_sources.py",
    "tests/plugins/runtime/local/test_agent_session.py",
    "tests/plugins/runtime/local/test_bound_checkout.py",
    "tests/plugins/runtime/local/test_bound_environment.py",
    "tests/plugins/runtime/local/test_bound_role_configuration.py",
    "tests/plugins/runtime/local/test_bound_slots.py",
    "tests/plugins/runtime/local/test_child_owner.py",
    "tests/plugins/runtime/local/test_command.py",
    "tests/plugins/runtime/local/test_command_observation.py",
    "tests/plugins/runtime/local/test_command_workspace.py",
    "tests/plugins/runtime/local/test_completion.py",
    "tests/plugins/runtime/local/test_configuration.py",
    "tests/plugins/runtime/local/test_conformance_lifetime.py",
    "tests/plugins/runtime/local/test_control_channel.py",
    "tests/plugins/runtime/local/test_control_frames.py",
    "tests/plugins/runtime/local/test_control_logging.py",
    "tests/plugins/runtime/local/test_delivery.py",
    "tests/plugins/runtime/local/test_environment.py",
    "tests/plugins/runtime/local/test_exact_seed_checkout.py",
    "tests/plugins/runtime/local/test_fake_harness_reads_only_its_script.py",
    "tests/plugins/runtime/local/test_first_agent.py",
    "tests/plugins/runtime/local/test_first_grant.py",
    "tests/plugins/runtime/local/test_gated_framed_stdio.py",
    "tests/plugins/runtime/local/test_heartbeat_runtime_evidence.py",
    "tests/plugins/runtime/local/test_installation.py",
)
SECOND_LOCAL_NODES = (
    *(f"{path}::test_value" for path in SECOND_LOCAL_MODULES),
    f"{SECOND_LOCAL_MODULES[0]}::test_other",
)
LOCAL_CONTRACT_NODES = (
    "tests/plugins/runtime/local/test_lock.py::test_registry_lock_is_bounded",
    "tests/plugins/runtime/local/test_lock.py::"
    "test_local_runtime_releases_resources[lock_timeout]",
    "tests/plugins/runtime/local/test_launcher_neighbour.py::test_value",
)
LAUNCH_MODULES = (
    "tests/plugins/runtime/local/test_launcher.py",
    "tests/plugins/runtime/local/test_bound_native_launch.py",
    "tests/plugins/runtime/local/test_claude_runtime_launcher.py",
    "tests/plugins/runtime/local/test_pi_native_launch.py",
    "tests/plugins/runtime/local/test_pi_installed_read.py",
    "tests/plugins/runtime/local/test_pi_installed_sequence.py",
    PI_SUITE_MODULE,
    "tests/plugins/runtime/local/test_pi_native_tools.py",
)
INSTALLATION_CASES = (
    f"{LAUNCH_MODULES[3]}::test_pi_installation_refuses_changed_entry[symlink]",
    f"{LAUNCH_MODULES[3]}::test_pi_installation_refuses_changed_entry[new::mode]",
)
ADMISSION_CASES = tuple(
    f"{LAUNCH_MODULES[3]}::"
    f"test_staged_pi_intent_needs_current_registration_and_live_admission[{mode}]"
    for mode in ("stopped", "previous")
)
NATIVE_NEIGHBOURS = (
    f"{LAUNCH_MODULES[3]}::Case::test_pi_installation_refuses_changed_entry[changed]",
    f"{LAUNCH_MODULES[3]}::"
    "test_staged_pi_intent_needs_current_registration_and_live_admission_extra",
)
CLAUDE_NEIGHBOUR = (
    f"{LAUNCH_MODULES[2]}::test_pi_installation_refuses_changed_entry[changed]"
)
LAUNCH_NODES = (
    f"{LAUNCH_MODULES[0]}::Case::test_param[alpha::beta/gamma]",
    f"{LAUNCH_MODULES[0]}::test_other",
    f"{LAUNCH_MODULES[1]}::test_value",
    f"{LAUNCH_MODULES[2]}::test_value",
    f"{LAUNCH_MODULES[3]}::test_pi_sdk_uses_closed_session_and_reaps",
    f"{LAUNCH_MODULES[0]}::Case::test_param[zeta]",
    INSTALLED_PI_READ,
    f"{LAUNCH_MODULES[5]}::test_installed_pi_sequence_admits_after_original_settlement[success]",
    f"{LAUNCH_MODULES[-1]}::test_pi_bash_executes_exact_approved_call_once",
    INSTALLED_PI_SUITE,
    *INSTALLATION_CASES,
    *NATIVE_NEIGHBOURS,
    *ADMISSION_CASES,
    CLAUDE_NEIGHBOUR,
)
FIRST_LAUNCH, SECOND_LAUNCH = LOCAL_RUNTIME_LAUNCH_LANES
LINUX_LAUNCH_ASSIGNMENTS = {
    FIRST_LAUNCH: (
        LAUNCH_NODES[4],
        LAUNCH_NODES[8],
        *NATIVE_NEIGHBOURS,
    ),
    SECOND_LAUNCH: (
        *LAUNCH_NODES[:4],
        LAUNCH_NODES[5],
        INSTALLED_PI_READ,
        LAUNCH_NODES[7],
        INSTALLED_PI_SUITE,
        *INSTALLATION_CASES,
        *ADMISSION_CASES,
        CLAUDE_NEIGHBOUR,
    ),
}
MACOS_TOOL_CASES = tuple(
    f"{LAUNCH_MODULES[-1]}::test_file[{case:02d}]"
    for case in (10, 5, 1, 2, 3, 4, 6, 7, 8, 9)
)
MACOS_NATIVE_CASES = tuple(
    f"{LAUNCH_MODULES[3]}::test_pi_start[{case}]" for case in (6, 1, 2, 3, 5, 4)
)
MACOS_SEQUENCE_CASES = tuple(
    LAUNCH_NODES[7].replace("[success]", f"[{mode}]")
    for mode in (
        "success",
        "unknown",
        "stop",
        "scoped_stop",
        "publication_stop",
        "repeat",
        "ordinary",
    )
)
MACOS_INSTALLED_CASES = (
    f"{LAUNCH_MODULES[3]}::test_ordinary_installed_doctor_verifies_pi_without_a_key",
    f"{LAUNCH_MODULES[3]}::test_ordinary_installed_pi_stop_owns_original_key_read",
)
MACOS_LAUNCH_NODES = (
    *LAUNCH_NODES[:6],
    *MACOS_NATIVE_CASES,
    INSTALLED_PI_READ,
    *MACOS_SEQUENCE_CASES,
    *LAUNCH_NODES[8:],
    *MACOS_TOOL_CASES,
    *MACOS_INSTALLED_CASES,
)
MACOS_LAUNCH_ASSIGNMENTS = {
    FIRST_LAUNCH: (
        LAUNCH_NODES[4],
        *MACOS_NATIVE_CASES,
        *NATIVE_NEIGHBOURS,
    ),
    SECOND_LAUNCH: (INSTALLED_PI_SUITE,),
    MACOS_EXTRA_LAUNCH_LANE: (
        *LAUNCH_NODES[:3],
        LAUNCH_NODES[5],
        INSTALLED_PI_READ,
    ),
    MACOS_LAUNCH_CHECKS_LANE: (
        LAUNCH_NODES[3],
        *INSTALLATION_CASES,
        *ADMISSION_CASES,
        CLAUDE_NEIGHBOUR,
    ),
    MACOS_PI_INSTALLATION_LANE: MACOS_INSTALLED_CASES,
    MACOS_PI_TOOLS_LANE: (LAUNCH_NODES[8], *MACOS_TOOL_CASES),
    MACOS_PI_SEQUENCE_LANE: MACOS_SEQUENCE_CASES,
}
LANES = 2
COUNTS = {environment_key(system, python): LANES for system, python, _ in ENVIRONMENTS}
DURATIONS = {
    module_of(node): Record(100 * (index + 1), 1)
    for index, node in enumerate(GENERAL_NODES)
}
TABLE = Table("1", "c" * 40, dict.fromkeys(COUNTS, DURATIONS))


def node_of(named: str) -> str:
    name, _, parameter = named.partition("[")
    module, _, function = name.rpartition(".")
    suffix = f"[{parameter}" if parameter else ""
    return f"{module.replace('.', '/')}.py::{function}{suffix}"


def primary_local_nodes(operating_system: str) -> tuple[str, ...]:
    required = sorted(required_host_fixtures(operating_system))
    return (*(node_of(named) for named in required), *LOCAL_CONTRACT_NODES)


def local_nodes(operating_system: str) -> tuple[str, ...]:
    return (*primary_local_nodes(operating_system), *SECOND_LOCAL_NODES)


def identities(nodes: tuple[str, ...] | frozenset[str]) -> frozenset[str]:
    return frozenset(identity(node) for node in nodes)


def collection_text(nodes: tuple[str, ...]) -> str:
    return "\n".join(nodes) + f"\n\n{len(nodes)} tests collected in 0.01s\n"


def selection_text(nodes: tuple[str, ...]) -> str:
    return "".join(f"{node}\n" for node in nodes)


def launch_nodes(operating_system: str) -> tuple[str, ...]:
    return MACOS_LAUNCH_NODES if operating_system == "macos-15" else LAUNCH_NODES


def worker_nodes(operating_system: str) -> tuple[str, ...]:
    databases = (
        ("sqlite",) if operating_system == "macos-15" else ("sqlite", "postgresql")
    )
    branches = tuple(
        f"{TEAM_BRANCH_TEST}[{database}-branch-{harness}]"
        for database in databases
        for harness in ("codex", "pi", "claude")
    )
    return (*branches, PERSONAL_COVERAGE_TEST)


def complete_nodes(operating_system: str, *extra: str) -> tuple[str, ...]:
    return (
        *GENERAL_NODES,
        *worker_nodes(operating_system),
        *STORAGE_NODES,
        *INSTALLED_NODES,
        *extra,
        *local_nodes(operating_system),
        *launch_nodes(operating_system),
    )


def lane_directory(
    root: Path, operating_system: str, python: str, lane: str, attempt: str = ATTEMPT
) -> Path:
    return root / f"scaffold-tests-attempt-{attempt}-{operating_system}-{python}-{lane}"


def collection_files(directory: Path, collected: tuple[str, ...]) -> None:
    (directory / "complete.txt").write_text(collection_text(collected))
    (directory / "complete.stderr").write_text("")
    (directory / "complete.exit").write_text("0\n")


def general_files(
    directory: Path,
    lane: str,
    collected: tuple[str, ...],
    lanes: int = LANES,
    durations: Durations = DURATIONS,
) -> None:
    collection_files(directory, collected)
    plan = assign(general_nodes(collected), durations, lanes, maximum_lanes=lanes)
    children = plan[int(lane.removeprefix("general-")) - 1]
    for name, child in zip(CHILD_NAMES, children, strict=True):
        write_junit(directory / f"{name}.xml", identities(child.nodes))
        (directory / f"{name}.log").write_text("1 passed\n")
        (directory / f"{name}.exit").write_text("0\n")


def write_passed_lane_status(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / "tests.exit").write_text("0\n")
    (directory / "tests.stdout").write_text("1 passed\n")
    (directory / "tests.stderr").write_text("")


def lane_files(directory: Path, lane: str, operating_system: str, python: str) -> None:
    write_passed_lane_status(directory)
    if python == "3.11.18" and lane in INSTALLED_ASSIGNMENTS:
        collection_files(directory, INSTALLED_NODES)
        nodes = INSTALLED_ASSIGNMENTS[lane]
        (directory / "selection.txt").write_text(selection_text(nodes))
        write_junit(directory / "junit.xml", identities(nodes))
    elif lane == "storage":
        nodes = (*STORAGE_NODES, *INSTALLED_NODES)
        write_junit(directory / "junit.xml", identities(nodes))
    elif lane == STORAGE_SOURCE_LANE:
        collection_files(directory, (*STORAGE_NODES, *INSTALLED_NODES))
        write_junit(directory / "junit.xml", identities(STORAGE_NODES))
    elif lane == "local-runtime":
        write_junit(
            directory / "junit.xml", identities(primary_local_nodes(operating_system))
        )
    elif lane == "local-runtime-2":
        write_junit(directory / "junit.xml", identities(SECOND_LOCAL_NODES))
    elif lane == "worker-graphs":
        write_junit(directory / "junit.xml", identities(worker_nodes(operating_system)))
    elif lane in local_runtime_launch_lanes(operating_system):
        collection_files(
            directory, (*local_nodes(operating_system), *launch_nodes(operating_system))
        )
        assignments = (
            MACOS_LAUNCH_ASSIGNMENTS
            if operating_system == "macos-15"
            else LINUX_LAUNCH_ASSIGNMENTS
        )
        assigned = assignments[lane]
        (directory / "selection.txt").write_text(selection_text(assigned))
        write_junit(directory / "junit.xml", identities(assigned))
    else:
        general_files(directory, lane, complete_nodes(operating_system))


def complete_evidence(root: Path) -> None:
    for operating_system, python, databases in ENVIRONMENTS:
        for lane in evidenced_lanes(operating_system, python, LANES, "schedule"):
            directory = lane_directory(root, operating_system, python, lane)
            lane_files(directory, lane, operating_system, python)
            record_lane(
                directory,
                "123",
                ATTEMPT,
                REVISION,
                REQUESTED,
                operating_system,
                python,
                databases,
                lane,
                lane_arguments(operating_system, python, lane),
            )


def rehash(directory: Path, changed: list[str]) -> None:
    receipt = directory / "receipt.json"
    data = parse_json_object(json.loads(receipt.read_text()))
    files = parse_json_object(data["files"])
    for name in changed:
        files[name] = hashlib.sha256((directory / name).read_bytes()).hexdigest()
    data["files"] = files
    receipt.write_text(json.dumps(data))


def recollect(root: Path, operating_system: str, python: str, *extra: str) -> None:
    for lane in general_lanes(LANES):
        directory = lane_directory(root, operating_system, python, lane)
        collected = complete_nodes(operating_system, *extra)
        (directory / "complete.txt").write_text(collection_text(collected))
        rehash(directory, ["complete.txt"])


def verify(
    root: Path, counts: dict[str, int] = COUNTS, event: str = "schedule"
) -> Verification:
    return verify_scaffold(
        root, "123", ATTEMPT, REVISION, REQUESTED, counts, TABLE, event
    )


def pull_request_evidence(root: Path) -> None:
    complete_evidence(root)
    for lane in ("worker-graphs", *general_lanes(LANES)):
        shutil.rmtree(lane_directory(root, "macos-15", "3.11.18", lane))


def event_evidence(root: Path, event: str) -> None:
    if event in {"pull_request", "push"}:
        pull_request_evidence(root)
    else:
        complete_evidence(root)


def complete_total() -> int:
    return sum(len(complete_nodes(system)) for system, _, _ in ENVIRONMENTS)


@pytest.mark.parametrize("lane", local_runtime_launch_lanes("macos-15"))
def test_scaffold_download_selects_the_current_attempt_when_artifacts_coexist(
    tmp_path: Path,
    lane: str,
) -> None:
    artifacts, downloaded = tmp_path / "artifacts", tmp_path / "downloaded"
    complete_evidence(artifacts)
    current = lane_directory(artifacts, "macos-15", "3.11.18", lane)
    previous = lane_directory(artifacts, "macos-15", "3.11.18", lane, "1")
    shutil.copytree(current, previous)
    receipt = previous / "receipt.json"
    data = parse_json_object(json.loads(receipt.read_text()))
    data["run_attempt"] = "1"
    receipt.write_text(json.dumps(data))
    job = job_of({"ci.yml": workflow_document()}, "ci.yml", "scaffold-evidence")
    download = next(
        step for step in step_list(job) if step.get("id") == "evidence_download"
    )
    pattern = table(download["with"])["pattern"]
    assert isinstance(pattern, str)
    downloaded.mkdir()

    selected = list(
        artifacts.glob(pattern.replace("${{ github.run_attempt }}", ATTEMPT))
    )
    for artifact in selected:
        shutil.copytree(artifact, downloaded / artifact.name)
    result = verify(downloaded)

    assert current in selected
    assert previous not in selected
    assert result.lanes == 33


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_scaffold_receipts_prove_complete_planned_execution(
    tmp_path: Path, event: str
) -> None:
    complete_evidence(tmp_path)

    result = verify(tmp_path, event=event)

    assert (result.environments, result.lanes, result.tests) == (
        3,
        33,
        complete_total(),
    )


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_receipts_prove_the_platform_lanes_of_macos(
    tmp_path: Path,
    event: str,
) -> None:
    pull_request_evidence(tmp_path)

    result = verify(tmp_path, event=event)

    assert (result.environments, result.lanes, result.tests) == (
        3,
        30,
        complete_total() - len(GENERAL_NODES) - len(worker_nodes("macos-15")),
    )


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_evidence_refuses_a_general_macos_lane(
    tmp_path: Path, event: str
) -> None:
    complete_evidence(tmp_path)

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event=event)


def test_only_the_two_selected_worker_tests_leave_general_jobs() -> None:
    module = module_of(TEAM_BRANCH_TEST)
    neighbours = (
        f"{module}::test_local_worker_runs_feedback_report[sqlite-report-claude]",
        f"{TEAM_BRANCH_TEST}_extra[sqlite-branch-pi]",
        TEAM_BRANCH_TEST.replace("test_team_local_worker.py", "test_other.py"),
        f"{PERSONAL_COVERAGE_TEST}_extra",
    )

    selected = general_nodes((*worker_nodes("ubuntu-24.04"), *neighbours))

    assert selected == neighbours


@pytest.mark.parametrize(
    ("system", "python", "event"),
    [
        ("ubuntu-24.04", "3.11.18", "pull_request"),
        ("ubuntu-24.04", "3.15.3", "push"),
        ("macos-15", "3.11.18", "schedule"),
        ("macos-15", "3.11.18", "workflow_dispatch"),
    ],
)
def test_worker_graph_report_is_required_with_each_general_matrix(
    tmp_path: Path, system: str, python: str, event: str
) -> None:
    event_evidence(tmp_path, event)
    shutil.rmtree(lane_directory(tmp_path, system, python, "worker-graphs"))

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize(
    "reported",
    [
        worker_nodes("macos-15")[1:],
        worker_nodes("macos-15")[:-1],
        (f"{TEAM_BRANCH_TEST}[sqlite-branch-other]", *worker_nodes("macos-15")[1:]),
        (f"{TEAM_BRANCH_TEST}[postgresql-branch-codex]", *worker_nodes("macos-15")[1:]),
    ],
    ids=["missing branch", "missing personal", "other harness", "wrong database"],
)
def test_worker_graph_report_requires_the_exact_cases(
    tmp_path: Path, reported: tuple[str, ...]
) -> None:
    complete_evidence(tmp_path)
    worker = lane_directory(tmp_path, "macos-15", "3.11.18", "worker-graphs")
    write_junit(worker / "junit.xml", identities(reported))
    rehash(worker, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match="Worker graph results"):
        verify(tmp_path)


@pytest.mark.parametrize(
    ("moved", "match"), [(True, "Worker graph results"), (False, "duplicate tests")]
)
def test_worker_graph_cases_cannot_move_to_or_repeat_in_general_jobs(
    tmp_path: Path, moved: bool, match: str
) -> None:
    complete_evidence(tmp_path)
    system, python = "ubuntu-24.04", "3.11.18"
    general = lane_directory(tmp_path, system, python, "general-1")
    child = assign(GENERAL_NODES, DURATIONS, LANES)[0][0]
    write_junit(
        general / "child-1.xml", identities((*child.nodes, PERSONAL_COVERAGE_TEST))
    )
    rehash(general, ["child-1.xml"])
    if moved:
        worker = lane_directory(tmp_path, system, python, "worker-graphs")
        write_junit(worker / "junit.xml", identities(worker_nodes(system)[:-1]))
        rehash(worker, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path)


def test_worker_graph_cases_must_be_in_the_complete_collection(tmp_path: Path) -> None:
    complete_evidence(tmp_path)
    system, python = "macos-15", "3.11.18"
    nodes = tuple(
        node for node in complete_nodes(system) if node != PERSONAL_COVERAGE_TEST
    )
    for lane in general_lanes(LANES):
        directory = lane_directory(tmp_path, system, python, lane)
        collection_files(directory, nodes)
        rehash(directory, ["complete.txt"])

    with pytest.raises(EvidenceFailure, match="do not partition"):
        verify(tmp_path)


def test_worker_graph_receipt_refuses_a_module_selector(tmp_path: Path) -> None:
    complete_evidence(tmp_path)
    worker = lane_directory(tmp_path, "macos-15", "3.11.18", "worker-graphs")
    receipt = worker / "receipt.json"
    data = parse_json_object(json.loads(receipt.read_text()))
    data["arguments"] = ["-m", "not measurement", module_of(TEAM_BRANCH_TEST)]
    receipt.write_text(json.dumps(data))

    with pytest.raises(EvidenceFailure, match="different pytest arguments"):
        verify(tmp_path)


@pytest.mark.parametrize(
    "lane",
    [
        "storage",
        STORAGE_EXTRA_INSTALLED_LANE,
        STORAGE_SOURCE_LANE,
        "local-runtime",
        "local-runtime-2",
        *local_runtime_launch_lanes("macos-15"),
    ],
)
@pytest.mark.parametrize(
    "event", ["pull_request", "push", "schedule", "workflow_dispatch"]
)
def test_scaffold_evidence_requires_each_platform_lane_of_macos(
    tmp_path: Path, event: str, lane: str
) -> None:
    event_evidence(tmp_path, event)
    shutil.rmtree(lane_directory(tmp_path, "macos-15", "3.11.18", lane))

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_evidence_requires_the_general_lanes_of_linux(
    tmp_path: Path,
    event: str,
) -> None:
    pull_request_evidence(tmp_path)
    shutil.rmtree(lane_directory(tmp_path, "ubuntu-24.04", "3.15.3", "general-2"))

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_evidence_keeps_the_general_lane_checks_of_linux(
    tmp_path: Path,
    event: str,
) -> None:
    pull_request_evidence(tmp_path)
    recollect(
        tmp_path, "ubuntu-24.04", "3.11.18", "tests/test_unexecuted.py::test_value"
    )

    with pytest.raises(EvidenceFailure, match="differs from its assignment"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_evidence_refuses_a_repeated_macos_test(
    tmp_path: Path, event: str
) -> None:
    pull_request_evidence(tmp_path)
    storage = lane_directory(tmp_path, "macos-15", "3.11.18", "storage")
    repeated = identities((*INSTALLED_ASSIGNMENTS["storage"], *STORAGE_NODES))
    write_junit(storage / "junit.xml", repeated)
    rehash(storage, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match="duplicate tests"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize("move_test", [False, True])
def test_macos_local_runtime_requires_the_exact_per_lane_partition(
    tmp_path: Path, event: str, move_test: bool
) -> None:
    pull_request_evidence(tmp_path)
    launch = lane_directory(tmp_path, "macos-15", "3.11.18", FIRST_LAUNCH)
    if move_test:
        ordinary = lane_directory(tmp_path, "macos-15", "3.11.18", "local-runtime")
        write_junit(
            ordinary / "junit.xml",
            identities(
                (
                    *primary_local_nodes("macos-15"),
                    MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH][0],
                )
            ),
        )
        rehash(ordinary, ["junit.xml"])
    write_junit(
        launch / "junit.xml", identities(MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH][1:])
    )
    rehash(launch, ["junit.xml"])

    with pytest.raises(
        EvidenceFailure, match="do not match their collection partition"
    ):
        verify(tmp_path, event=event)


@pytest.mark.parametrize(
    "event", ["pull_request", "push", "schedule", "workflow_dispatch"]
)
@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("wrong OS", "mismatched provenance"),
        ("run_id", "mismatched provenance"),
        ("run_attempt", "mismatched provenance"),
        ("checkout_revision", "mismatched provenance"),
        ("requested_revision", "mismatched provenance"),
        ("lane", "mismatched provenance"),
        ("arguments", "different pytest arguments"),
        ("failed exit", "execution did not succeed"),
        ("failure", "test did not pass"),
        ("skipped", "test did not pass"),
        ("duplicate", "duplicate tests"),
        ("foreign", "do not match their collection partition"),
        ("swapped", "do not match their collection partition"),
    ],
)
def test_scaffold_evidence_refuses_inadmissible_launcher_execution(
    tmp_path: Path, event: str, corruption: str, match: str
) -> None:
    event_evidence(tmp_path, event)
    third = lane_directory(tmp_path, "macos-15", "3.11.18", MACOS_EXTRA_LAUNCH_LANE)
    first = lane_directory(tmp_path, "macos-15", "3.11.18", FIRST_LAUNCH)
    report = third / "junit.xml"
    receipt = third / "receipt.json"
    if corruption in {
        "wrong OS",
        "run_id",
        "run_attempt",
        "checkout_revision",
        "requested_revision",
        "lane",
        "arguments",
    }:
        fields = parse_json_object(json.loads(receipt.read_text()))
        replacements: JsonObject = {
            "run_id": "122",
            "run_attempt": "1",
            "checkout_revision": "c" * 40,
            "requested_revision": "d" * 40,
            "lane": FIRST_LAUNCH,
            "arguments": ["-m", "not measurement", "@/temporary/selection.txt"],
        }
        if corruption == "wrong OS":
            fields.update(
                operating_system="ubuntu-24.04", databases="sqlite,postgresql"
            )
        else:
            fields[corruption] = replacements[corruption]
        receipt.write_text(json.dumps(fields))
    elif corruption == "failed exit":
        (third / "tests.exit").write_text("1\n")
        rehash(third, ["tests.exit"])
    elif corruption in {"failure", "skipped"}:
        classname, _, name = identity(INSTALLED_PI_READ).rpartition(".")
        report.write_text(
            f'<testsuite><testcase classname="{classname}" name="{name}">'
            f"<{corruption}/></testcase></testsuite>"
        )
        rehash(third, ["junit.xml"])
    elif corruption == "duplicate":
        write_junit(
            report,
            identities(
                (
                    *MACOS_LAUNCH_ASSIGNMENTS[MACOS_EXTRA_LAUNCH_LANE],
                    MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH][0],
                )
            ),
        )
        rehash(third, ["junit.xml"])
    elif corruption == "foreign":
        write_junit(report, frozenset({"tests.foreign.test_value"}))
        rehash(third, ["junit.xml"])
    else:
        first_report = first / "junit.xml"
        first_data, third_data = first_report.read_bytes(), report.read_bytes()
        first_report.write_bytes(third_data)
        report.write_bytes(first_data)
        rehash(first, ["junit.xml"])
        rehash(third, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("stale run attempt", "mismatched provenance"),
        ("missing collection file", "unexpected file coverage"),
        ("failed collection", "execution did not succeed"),
        ("missing summary", "collection is incomplete"),
        ("foreign module", "contains a foreign path"),
        ("missing launcher module", "lacks a launcher module"),
    ],
)
def test_macos_local_runtime_refuses_incomplete_or_mismatched_native_evidence(
    tmp_path: Path, event: str, corruption: str, match: str
) -> None:
    pull_request_evidence(tmp_path)
    launch = lane_directory(tmp_path, "macos-15", "3.11.18", FIRST_LAUNCH)
    complete = launch / "complete.txt"
    if corruption == "stale run attempt":
        receipt = launch / "receipt.json"
        data = parse_json_object(json.loads(receipt.read_text()))
        data["run_attempt"] = "1"
        receipt.write_text(json.dumps(data))
    elif corruption == "missing collection file":
        complete.unlink()
    elif corruption == "failed collection":
        (launch / "complete.exit").write_text("2\n")
        rehash(launch, ["complete.exit"])
    else:
        nodes = (*local_nodes("macos-15"), *MACOS_LAUNCH_NODES)
        if corruption == "missing summary":
            complete.write_text("\n".join(nodes))
        elif corruption == "foreign module":
            complete.write_text(collection_text((*nodes, GENERAL_NODES[0])))
        else:
            complete.write_text(
                collection_text(
                    tuple(
                        node for node in nodes if module_of(node) != LAUNCH_MODULES[-1]
                    )
                )
            )
        rehash(launch, ["complete.txt"])

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("module", LAUNCH_MODULES)
def test_macos_local_runtime_collection_requires_each_launcher_module(
    tmp_path: Path, module: str
) -> None:
    complete_evidence(tmp_path)
    launch = lane_directory(tmp_path, "macos-15", "3.11.18", FIRST_LAUNCH)
    kept = tuple(node for node in MACOS_LAUNCH_NODES if module_of(node) != module)
    collection_files(launch, (*local_nodes("macos-15"), *kept))
    rehash(launch, ["complete.txt"])

    with pytest.raises(EvidenceFailure, match="lacks a launcher module"):
        verify(tmp_path)


def test_macos_launcher_requires_installed_pi_read_when_inventories_agree(
    tmp_path: Path,
) -> None:
    pull_request_evidence(tmp_path)
    altered = tuple(
        node.replace(
            "::test_installed_pi_read_closes_the_original_sdk_and_file_helper",
            "::test_other_read",
        )
        if node == INSTALLED_PI_READ
        else node
        for node in MACOS_LAUNCH_NODES
    )
    for lane in local_runtime_launch_lanes("macos-15"):
        directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
        collection_files(directory, (*local_nodes("macos-15"), *altered))
        rehash(directory, ["complete.txt"])
    third = lane_directory(tmp_path, "macos-15", "3.11.18", MACOS_EXTRA_LAUNCH_LANE)
    without_installed = tuple(
        node
        for node in MACOS_LAUNCH_ASSIGNMENTS[MACOS_EXTRA_LAUNCH_LANE]
        if node != INSTALLED_PI_READ
    )
    (third / "selection.txt").write_text(selection_text(without_installed))
    write_junit(third / "junit.xml", identities(without_installed))
    rehash(third, ["selection.txt", "junit.xml"])

    with pytest.raises(EvidenceFailure, match="lacks the installed Pi Read test"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("lane", MACOS_ONLY_LAUNCH_LANES)
def test_linux_launcher_artifact_cannot_supply_a_macos_only_lane(
    tmp_path: Path, lane: str
) -> None:
    pull_request_evidence(tmp_path)
    source = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
    foreign = lane_directory(tmp_path, "ubuntu-24.04", "3.11.18", lane)
    shutil.copytree(source, foreign)

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize(
    "previous",
    [
        pytest.param(
            {
                FIRST_LAUNCH: (
                    *MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH],
                    *MACOS_TOOL_CASES[:2],
                ),
                MACOS_PI_TOOLS_LANE: (LAUNCH_NODES[8], *MACOS_TOOL_CASES[2:]),
            },
            id="every-fifth-tool-in-first",
        ),
        pytest.param(
            {
                SECOND_LAUNCH: (
                    INSTALLED_PI_SUITE,
                    *INSTALLATION_CASES,
                    *ADMISSION_CASES,
                ),
                MACOS_LAUNCH_CHECKS_LANE: (LAUNCH_NODES[3], CLAUDE_NEIGHBOUR),
            },
            id="unshared-native-launches-in-second",
        ),
        pytest.param(
            {
                FIRST_LAUNCH: (
                    LAUNCH_NODES[4],
                    *MACOS_NATIVE_CASES,
                    MACOS_SEQUENCE_CASES[0],
                    *NATIVE_NEIGHBOURS,
                ),
                MACOS_PI_SEQUENCE_LANE: MACOS_SEQUENCE_CASES[1:],
            },
            id="sequence-success-still-in-first",
        ),
    ],
)
def test_scaffold_refuses_stale_macos_launcher_assignments(
    tmp_path: Path, previous: dict[str, tuple[str, ...]]
) -> None:
    pull_request_evidence(tmp_path)

    for lane, nodes in previous.items():
        directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
        (directory / "selection.txt").write_text(selection_text(nodes))
        write_junit(directory / "junit.xml", identities(nodes))
        rehash(directory, ["selection.txt", "junit.xml"])

    with pytest.raises(EvidenceFailure, match="differs from its ordered assignment"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("previous_count", [4, 5])
def test_scaffold_refuses_complete_previous_launcher_reports(
    tmp_path: Path, previous_count: int
) -> None:
    pull_request_evidence(tmp_path)
    previous: dict[str, tuple[str, ...]] = {
        FIRST_LAUNCH: (*MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH], *MACOS_INSTALLED_CASES),
        SECOND_LAUNCH: (LAUNCH_NODES[3], INSTALLED_PI_SUITE, CLAUDE_NEIGHBOUR),
        MACOS_EXTRA_LAUNCH_LANE: (
            *MACOS_LAUNCH_ASSIGNMENTS[MACOS_EXTRA_LAUNCH_LANE],
            *INSTALLATION_CASES,
            *ADMISSION_CASES,
        ),
    }
    if previous_count == 4:
        for lane, positions in (
            (FIRST_LAUNCH, (0, 1, 4, 6)),
            (SECOND_LAUNCH, (3, 5)),
            (MACOS_EXTRA_LAUNCH_LANE, (2,)),
        ):
            previous[lane] += tuple(MACOS_SEQUENCE_CASES[index] for index in positions)

    for lane in local_runtime_launch_lanes("macos-15")[previous_count:]:
        shutil.rmtree(lane_directory(tmp_path, "macos-15", "3.11.18", lane))
    for lane, assigned in previous.items():
        directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
        nodes = tuple(node for node in MACOS_LAUNCH_NODES if node in assigned)
        (directory / "selection.txt").write_text(selection_text(nodes))
        write_junit(directory / "junit.xml", identities(nodes))
        rehash(directory, ["selection.txt", "junit.xml"])

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("lane", local_runtime_launch_lanes("macos-15"))
def test_launch_selection_preserves_each_native_collection_order(
    tmp_path: Path,
    lane: str,
) -> None:
    complete_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
    nodes = (*local_nodes("macos-15"), *reversed(MACOS_LAUNCH_NODES))
    collection_files(directory, nodes)
    (directory / "selection.txt").write_text(
        selection_text(MACOS_LAUNCH_ASSIGNMENTS[lane][::-1])
    )
    rehash(directory, ["complete.txt", "selection.txt"])

    result = verify(tmp_path)

    assert result == Verification(3, 33, complete_total())


def test_sequence_failure_record_cannot_accompany_passing_evidence(
    tmp_path: Path,
) -> None:
    pull_request_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", MACOS_PI_SEQUENCE_LANE)

    (directory / "sequence-failure.json").write_text("{}")

    with pytest.raises(EvidenceFailure, match="unexpected file coverage"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("missing", "unexpected file coverage"),
        ("order", "differs from its ordered assignment"),
        ("wrong lane", "differs from its ordered assignment"),
        ("line endings", "differs from its ordered assignment"),
        ("inconsistent collection", "launcher lanes collected different tests"),
    ],
)
@pytest.mark.parametrize("lane", MACOS_ONLY_LAUNCH_LANES)
def test_scaffold_requires_exact_launcher_selection_and_full_inventories(
    tmp_path: Path, lane: str, corruption: str, match: str
) -> None:
    pull_request_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
    selection = directory / "selection.txt"
    assigned = MACOS_LAUNCH_ASSIGNMENTS[lane]
    if corruption == "missing":
        selection.unlink()
    elif corruption == "inconsistent collection":
        original = LAUNCH_NODES[4]
        alternate = f"{original}_alternate"
        nodes = (
            *local_nodes("macos-15"),
            *(alternate if node == original else node for node in MACOS_LAUNCH_NODES),
        )
        collection_files(directory, nodes)
        rehash(directory, ["complete.txt"])
    else:
        replacements = {
            "order": selection_text(assigned[::-1]),
            "wrong lane": selection_text(MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH]),
            "line endings": selection_text(assigned).replace("\n", "\r\n"),
        }
        selection.write_bytes(replacements[corruption].encode())
        rehash(directory, ["selection.txt"])

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("platform", ["macos-15", "ubuntu-24.04"])
def test_installed_pi_cases_share_launch_lanes_only_on_macos(platform: str) -> None:
    supervisor = "test_pi_ordinary_installed_supervisor_uses_qualified_kit"
    doctor = "test_ordinary_installed_doctor_refuses_substituted_members"
    sessions = tuple(
        f"{LAUNCH_MODULES[3]}::{supervisor}[{case}]"
        for case in ("success", "http-401-extra", "error[timeout]")
    )
    failures = tuple(
        f"{LAUNCH_MODULES[3]}::{supervisor}[{case}]"
        for case in ("http-401", "http-429", "http-500", "error", "timeout", "invalid")
    )
    rechecks = (
        f"{LAUNCH_MODULES[3]}::test_pi_sdk_rechecks_installation_before_activation",
        f"{LAUNCH_MODULES[3]}::test_pi_sdk_rechecks_staged_authority_before_key[changed-bytes]",
        f"{LAUNCH_MODULES[3]}::test_pi_sdk_rechecks_staged_authority_before_key[ancestor-module]",
    )
    substitutions = tuple(
        f"{LAUNCH_MODULES[3]}::{doctor}[{member}]"
        for member in ("node", "bridge/dist/standard_entry.js")
    )
    package_checks = tuple(
        f"{LAUNCH_MODULES[3]}::{doctor}[bridge/node_modules/{name}/package.json]"
        for name in ("pi-ai", "pi-coding-agent")
    )
    witnesses = (
        f"{LAUNCH_MODULES[-1]}::test_pi_mcp_witness_allows_once",
        f"{LAUNCH_MODULES[-1]}::test_pi_mcp_witness_refuses_invalid_stdio[deny]",
    )
    neighbours = (
        f"{LAUNCH_MODULES[3]}::Case::{supervisor}[success]",
        f"{LAUNCH_MODULES[3]}::Case::{supervisor}[timeout]",
        f"{LAUNCH_MODULES[3]}::Case::test_pi_sdk_rechecks_installation_before_activation",
        f"{LAUNCH_MODULES[3]}::{doctor}_extra[node]",
    )
    other_module = tuple(
        f"{LAUNCH_MODULES[2]}::{supervisor}[{case}]" for case in ("success", "timeout")
    )
    native = (
        *sessions,
        *failures,
        *substitutions,
        *package_checks,
        *witnesses,
        *rechecks,
        *neighbours,
    )
    nodes = (*launch_nodes(platform), *native, *other_module)

    partition = local_runtime_partition(nodes, platform)

    if platform == "macos-15":
        assert partition[FIRST_LAUNCH] == (
            *MACOS_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH],
            *failures,
            *neighbours,
        )
        assert partition[SECOND_LAUNCH] == (INSTALLED_PI_SUITE,)
        assert partition[MACOS_PI_INSTALLATION_LANE] == (
            *MACOS_INSTALLED_CASES,
            *substitutions,
            *package_checks,
        )
        assert partition[MACOS_LAUNCH_CHECKS_LANE] == (
            *MACOS_LAUNCH_ASSIGNMENTS[MACOS_LAUNCH_CHECKS_LANE],
            *witnesses,
            *rechecks,
            *other_module,
        )
        assert (
            partition[MACOS_EXTRA_LAUNCH_LANE]
            == MACOS_LAUNCH_ASSIGNMENTS[MACOS_EXTRA_LAUNCH_LANE]
        )
        assert partition[MACOS_PI_SEQUENCE_LANE] == (*MACOS_SEQUENCE_CASES, *sessions)
    else:
        assert partition[FIRST_LAUNCH] == (
            *LINUX_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH],
            *native,
        )
        assert partition[SECOND_LAUNCH] == (
            *LINUX_LAUNCH_ASSIGNMENTS[SECOND_LAUNCH],
            *other_module,
        )
    assert sorted(node for lane in partition.values() for node in lane) == sorted(nodes)


@pytest.mark.parametrize(
    ("platform", "lane", "assigned"),
    [
        *(
            ("ubuntu-24.04", lane, nodes)
            for lane, nodes in LINUX_LAUNCH_ASSIGNMENTS.items()
        ),
        *(
            ("macos-15", lane, nodes)
            for lane, nodes in MACOS_LAUNCH_ASSIGNMENTS.items()
        ),
    ],
)
def test_native_launch_producer_writes_the_assigned_node_ids(
    tmp_path: Path, platform: str, lane: str, assigned: tuple[str, ...]
) -> None:
    collected = tmp_path / "complete.txt"
    collected.write_text(
        collection_text((*local_nodes(platform), *launch_nodes(platform)))
    )
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()

    selection = write_launch_selection(
        collected, platform, "3.11.18", lane, runner_temp
    )

    assert selection.parent.parent == runner_temp.resolve()
    assert selection.name == "selection.txt"
    assert selection.is_file()
    assert not selection.is_symlink()
    assert selection.read_bytes() == selection_text(assigned).encode()
    assert (tmp_path / "selection.txt").read_bytes() == selection.read_bytes()


@pytest.mark.parametrize(
    ("system", "python"),
    [("ubuntu-24.04", "3.11.18"), ("macos-15", "3.15.3")],
)
@pytest.mark.parametrize("lane", MACOS_ONLY_LAUNCH_LANES)
def test_native_launch_producer_refuses_a_macos_only_lane_outside_macos_floor(
    tmp_path: Path, lane: str, system: str, python: str
) -> None:
    collected = tmp_path / "complete.txt"

    with pytest.raises(
        EvidenceFailure, match="unknown native launcher environment or lane"
    ):
        write_launch_selection(collected, system, python, lane, tmp_path)


@pytest.mark.parametrize("platform", ["ubuntu-24.04", "macos-15"])
def test_native_launch_requires_the_pi_suite_success_case(
    tmp_path: Path, platform: str
) -> None:
    collected = tmp_path / "complete.txt"
    renamed = tuple(
        f"{node}_stops_in_read" if node == INSTALLED_PI_SUITE else node
        for node in launch_nodes(platform)
    )
    collected.write_text(collection_text((*local_nodes(platform), *renamed)))

    with pytest.raises(EvidenceFailure, match="lacks the installed Pi suite"):
        write_launch_selection(collected, platform, "3.11.18", SECOND_LAUNCH, tmp_path)
    assert not (tmp_path / "selection.txt").exists()


@pytest.mark.parametrize("platform", ["ubuntu-24.04", "macos-15"])
@pytest.mark.parametrize(
    "absent",
    [INSTALLATION_CASES, ADMISSION_CASES, (*INSTALLATION_CASES, *ADMISSION_CASES)],
)
def test_native_launch_requires_both_top_level_native_pi_tests(
    tmp_path: Path, platform: str, absent: tuple[str, ...]
) -> None:
    collected = tmp_path / "complete.txt"
    kept = tuple(node for node in launch_nodes(platform) if node not in absent)
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    collection_files(tmp_path, (*local_nodes(platform), *kept))

    with pytest.raises(EvidenceFailure, match="lacks a required native Pi test"):
        write_launch_selection(
            collected, platform, "3.11.18", FIRST_LAUNCH, runner_temp
        )

    assert not (tmp_path / "selection.txt").exists()
    assert not list(runner_temp.iterdir())


@pytest.mark.parametrize(
    ("platform", "previous"),
    [
        (
            "ubuntu-24.04",
            ((2, 3, 5, 6, 10, 12, 13, 15), (0, 1, 4, 7, 8, 9, 11, 14, 16)),
        ),
        (
            "macos-15",
            (
                (1, 2, 4, 10, 11, 22, 25, 28, 29, 30),
                (0, 6, 7, 21),
                (5, 8, 9, 12, 23, 24),
                (20, *range(31, 39)),
                tuple(range(13, 20)),
                (39, 40),
                (3, 26, 27),
            ),
        ),
    ],
)
def test_scaffold_rejects_previous_positional_ownership_with_complete_reports(
    tmp_path: Path, platform: str, previous: tuple[tuple[int, ...], ...]
) -> None:
    pull_request_evidence(tmp_path)
    nodes = launch_nodes(platform)
    lanes = local_runtime_launch_lanes(platform)
    assert sorted(i for group in previous for i in group) == list(range(len(nodes)))
    for lane, indices in zip(lanes, previous, strict=True):
        directory = lane_directory(tmp_path, platform, "3.11.18", lane)
        assigned = tuple(nodes[i] for i in indices)
        (directory / "selection.txt").write_text(selection_text(assigned))
        write_junit(directory / "junit.xml", identities(assigned))
        rehash(directory, ["selection.txt", "junit.xml"])

    with pytest.raises(EvidenceFailure, match="differs from its ordered assignment"):
        verify(tmp_path, event="pull_request")


def test_native_launch_producer_preserves_existing_evidence_file(
    tmp_path: Path,
) -> None:
    collected = tmp_path / "complete.txt"
    collected.write_text(
        collection_text((*local_nodes("macos-15"), *MACOS_LAUNCH_NODES))
    )
    companion = tmp_path / "selection.txt"
    companion.write_bytes(b"existing evidence\n")
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()

    with pytest.raises(FileExistsError):
        write_launch_selection(
            collected, "macos-15", "3.11.18", FIRST_LAUNCH, runner_temp
        )

    assert companion.read_bytes() == b"existing evidence\n"


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("tests/test_foreign.py::test_value", b"collection contains a foreign path"),
        ("--malformed-selection", b"collection is incomplete"),
        ("@malformed-selection", b"collection is incomplete"),
        (f"{LAUNCH_MODULES[1]}::[incomplete", b"selection contains an invalid node ID"),
    ],
)
def test_native_launch_producer_refuses_malformed_input_before_writing(
    tmp_path: Path, line: str, error: bytes
) -> None:
    collected = tmp_path / "complete.txt"
    collected.write_text(collection_text((*LAUNCH_NODES[:2], line, *LAUNCH_NODES[2:])))
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.scaffold_evidence",
            "select-launch",
            str(collected),
            "ubuntu-24.04",
            "3.11.18",
            FIRST_LAUNCH,
            str(runner_temp),
        ],
        check=False,
        capture_output=True,
        cwd=ROOT,
        timeout=10,
    )

    assert result.returncode != 0
    assert not result.stdout
    assert error in result.stderr
    assert not list(runner_temp.iterdir())
    assert not (tmp_path / "selection.txt").exists()


@pytest.mark.parametrize(
    "invalid_node",
    [
        "tests/plugins/runtime/local/test_launcher_neighbour.py::test_value",
        f"{LAUNCH_MODULES[0]}::test_value[alpha\nbeta]",
    ],
)
def test_launcher_argument_file_only_encodes_canonical_ids_from_the_four_modules(
    invalid_node: str,
) -> None:
    selected = (*LINUX_LAUNCH_ASSIGNMENTS[FIRST_LAUNCH], invalid_node)

    with pytest.raises(EvidenceFailure, match="invalid node ID"):
        launch_selection_bytes(selected)


def write_previous_linux_launch_reports(root: Path, python: str) -> None:
    previous_first = (
        LAUNCH_NODES[4],
        INSTALLED_PI_READ,
        LAUNCH_NODES[7],
        *NATIVE_NEIGHBOURS,
    )
    previous = {
        FIRST_LAUNCH: previous_first,
        SECOND_LAUNCH: tuple(
            node for node in LAUNCH_NODES if node not in previous_first
        ),
    }

    for lane, nodes in previous.items():
        directory = lane_directory(root, "ubuntu-24.04", python, lane)
        (directory / "selection.txt").write_text(selection_text(nodes))
        write_junit(directory / "junit.xml", identities(nodes))
        rehash(directory, ["selection.txt", "junit.xml"])


@pytest.mark.parametrize("python", ["3.11.18", "3.15.3"])
def test_linux_local_runtime_launch_requires_each_case_in_its_assigned_report(
    tmp_path: Path, python: str
) -> None:
    misplaced = tmp_path / "misplaced"
    previous = tmp_path / "previous"
    complete_evidence(misplaced)
    shutil.copytree(misplaced, previous)
    launch = lane_directory(misplaced, "ubuntu-24.04", python, SECOND_LAUNCH)
    ordinary = lane_directory(misplaced, "ubuntu-24.04", python, "local-runtime")
    assigned = LINUX_LAUNCH_ASSIGNMENTS[SECOND_LAUNCH]
    pi_node = INSTALLATION_CASES[0]

    write_previous_linux_launch_reports(previous, python)
    write_junit(
        launch / "junit.xml",
        identities(tuple(node for node in assigned if node != pi_node)),
    )
    write_junit(
        ordinary / "junit.xml",
        identities((*primary_local_nodes("ubuntu-24.04"), pi_node)),
    )
    rehash(launch, ["junit.xml"])
    rehash(ordinary, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match="differs from its ordered assignment"):
        verify(previous)
    with pytest.raises(
        EvidenceFailure, match="do not match their collection partition"
    ):
        verify(misplaced)


@pytest.mark.parametrize(
    ("system", "python"), [(system, python) for system, python, _ in ENVIRONMENTS]
)
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("previous", "exactly the planned lanes"),
        ("stale", "mismatched provenance"),
        ("duplicate", "duplicate tests"),
        ("missing", "do not match their collection partition"),
        ("swap", "do not match their collection partition"),
    ],
)
def test_local_runtime_requires_both_exact_assignments(
    tmp_path: Path, system: str, python: str, change: str, error: str
) -> None:
    complete_evidence(tmp_path)
    first = lane_directory(tmp_path, system, python, "local-runtime")
    second = lane_directory(tmp_path, system, python, "local-runtime-2")
    primary = primary_local_nodes(system)
    secondary = SECOND_LOCAL_NODES

    if change == "previous":
        shutil.rmtree(second)
        write_junit(first / "junit.xml", identities(local_nodes(system)))
        rehash(first, ["junit.xml"])
    elif change == "stale":
        receipt = second / "receipt.json"
        data = parse_json_object(json.loads(receipt.read_text()))
        data["run_attempt"] = "1"
        receipt.write_text(json.dumps(data))
    else:
        if change == "duplicate":
            primary = (*primary, secondary[-1])
        elif change == "missing":
            secondary = secondary[:-1]
        else:
            primary, secondary = (
                (*primary[:-1], secondary[-1]),
                (*secondary[:-1], primary[-1]),
            )
        for directory, nodes in ((first, primary), (second, secondary)):
            write_junit(directory / "junit.xml", identities(nodes))
            rehash(directory, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match=error):
        verify(tmp_path)


@pytest.mark.parametrize(
    ("system", "python"), [(system, python) for system, python, _ in ENVIRONMENTS]
)
def test_local_runtime_requires_every_assigned_module(
    tmp_path: Path, system: str, python: str
) -> None:
    complete_evidence(tmp_path)
    absent = SECOND_LOCAL_NODES[1]
    second = lane_directory(tmp_path, system, python, "local-runtime-2")
    remaining = tuple(node for node in SECOND_LOCAL_NODES if node != absent)
    collected = (*primary_local_nodes(system), *remaining, *launch_nodes(system))

    write_junit(second / "junit.xml", identities(remaining))
    rehash(second, ["junit.xml"])
    for lane in local_runtime_launch_lanes(system):
        launcher = lane_directory(tmp_path, system, python, lane)
        collection_files(launcher, collected)
        rehash(launcher, ["complete.txt"])

    with pytest.raises(EvidenceFailure, match="lacks an assigned local-runtime module"):
        verify(tmp_path)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_complete_event_evidence_requires_the_general_lanes_of_macos(
    tmp_path: Path,
    event: str,
) -> None:
    pull_request_evidence(tmp_path)

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["", "pull_request_target", "unknown", "PUSH"])
def test_scaffold_evidence_refuses_an_unknown_event(tmp_path: Path, event: str) -> None:
    complete_evidence(tmp_path)

    with pytest.raises(EvidenceFailure, match="unknown event"):
        verify(tmp_path, event=event)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_platform_event_timings_leave_out_the_general_lanes_of_macos(
    tmp_path: Path,
    event: str,
) -> None:
    pull_request_evidence(tmp_path)

    lanes = list(observed_timings(tmp_path, ATTEMPT, COUNTS, TABLE, event))

    assert len(lanes) == 2 * LANES
    assert {timing.environment for lane in lanes for timing in lane} == {
        "ubuntu-24.04-3.11.18",
        "ubuntu-24.04-3.15.3",
    }


@pytest.mark.parametrize("environment", ["ubuntu-24.04-3.15.3", "macos-15-3.11.18"])
def test_general_lanes_may_collect_the_same_tests_in_another_order(
    tmp_path: Path, environment: str
) -> None:
    complete_evidence(tmp_path)
    system, _, python = environment.rpartition("-")
    second = lane_directory(tmp_path, system, python, "general-2")
    reordered = complete_nodes(system)[::-1]
    (second / "complete.txt").write_text(collection_text(reordered))
    rehash(second, ["complete.txt"])

    timings = list(observed_timings(tmp_path, ATTEMPT, COUNTS, TABLE, "schedule"))
    result = verify(tmp_path)

    assert len(timings) == 3 * LANES
    assert result.tests == complete_total()


def test_observed_timings_cover_every_general_child(tmp_path: Path) -> None:
    complete_evidence(tmp_path)

    lanes = list(observed_timings(tmp_path, ATTEMPT, COUNTS, TABLE, "schedule"))

    timings = [timing for lane in lanes for timing in lane]
    assert len(lanes) == 3 * LANES
    assert len(timings) == 3 * LANES * len(CHILD_NAMES)
    assert sum(timing.planned for timing in timings) == 3 * 4500
    assert sum(timing.recorded for timing in timings) == 3 * 10 * 9


def test_timings_print_readable_lanes_before_failing_on_a_missing_one(
    tmp_path: Path,
) -> None:
    complete_evidence(tmp_path)
    missing = lane_directory(tmp_path, "macos-15", "3.11.18", "general-2")
    for path in missing.iterdir():
        path.unlink()
    missing.rmdir()
    command = [sys.executable, "-m", "tests.scaffold_evidence", "timings"]

    result = subprocess.run(
        [*command, str(tmp_path), ATTEMPT, json.dumps(COUNTS), "schedule"],
        cwd=ROOT,
        capture_output=True,
        check=False,
        timeout=60,
    )

    printed = [
        line.partition(":")[0].rpartition(" ")[0]
        for line in result.stdout.decode().splitlines()
        if ": planned " in line
    ]
    assert result.returncode != 0
    assert b"EvidenceFailure" in result.stderr
    assert (
        printed
        == [
            f"{key} {lane}"
            for key in (
                "ubuntu-24.04-3.11.18",
                "ubuntu-24.04-3.15.3",
                "macos-15-3.11.18",
            )
            for lane in ("general-1", "general-2")
            for _ in CHILD_NAMES
        ][: 5 * len(CHILD_NAMES)]
    )


def untimed_report(path: Path) -> None:
    text = path.read_text()
    path.write_text(text.replace(' time="0.010"', ""))


@pytest.mark.parametrize(
    ("corruption", "failure"),
    [
        ("truncated report", ExpatError),
        ("untimed report", PlanFailure),
        ("different collection", EvidenceFailure),
        ("interrupted collection", EvidenceFailure),
    ],
)
def test_timings_refuse_evidence_that_verification_also_refuses(
    tmp_path: Path, corruption: str, failure: type[Exception]
) -> None:
    complete_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", "general-2")
    if corruption == "truncated report":
        (directory / "child-2.xml").write_text("<testsuite><testcase")
        changed = "child-2.xml"
    elif corruption == "untimed report":
        untimed_report(directory / "child-2.xml")
        changed = "child-2.xml"
    elif corruption == "different collection":
        nodes = complete_nodes("macos-15", "tests/test_extra.py::test_added")
        (directory / "complete.txt").write_text(collection_text(nodes))
        changed = "complete.txt"
    else:
        (directory / "complete.txt").write_text("interrupted collection\n")
        changed = "complete.txt"
    rehash(directory, [changed])

    with pytest.raises(failure):
        list(observed_timings(tmp_path, ATTEMPT, COUNTS, TABLE, "schedule"))

    with pytest.raises(failure):
        verify(tmp_path)


@pytest.mark.parametrize("operating_system", ["macos-26", "ubuntu-24.04"])
def test_scaffold_evidence_refuses_relabelled_macos_receipt(
    tmp_path: Path, operating_system: str
) -> None:
    complete_evidence(tmp_path)
    receipt = (
        lane_directory(tmp_path, "macos-15", "3.11.18", "storage") / "receipt.json"
    )
    data = parse_json_object(json.loads(receipt.read_text()))
    data["operating_system"] = operating_system
    receipt.write_text(json.dumps(data))

    with pytest.raises((ValidationError, EvidenceFailure)):
        verify(tmp_path)


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("missing", "artifact has unexpected file coverage"),
        ("failed", "execution did not succeed"),
        ("skipped", "test did not pass"),
        ("mismatch", "differs from its assignment"),
        ("overlap", "children overlap"),
        ("collection", "collected different tests"),
    ],
)
def test_general_child_evidence_refuses_rehashed_semantic_corruption(
    tmp_path: Path, corruption: str, match: str
) -> None:
    complete_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", "general-1")
    changed: list[str] = []
    if corruption == "missing":
        (directory / "child-2.xml").unlink()
    elif corruption == "failed":
        (directory / "child-2.exit").write_text("1\n")
        changed.append("child-2.exit")
    elif corruption == "skipped":
        (directory / "child-2.xml").write_text(
            '<testsuite><testcase classname="tests.test_second" name="test_value">'
            "<skipped/></testcase></testsuite>"
        )
        changed.append("child-2.xml")
    elif corruption == "mismatch":
        write_junit(directory / "child-2.xml", frozenset({"tests.wrong.test_value"}))
        changed.append("child-2.xml")
    elif corruption == "overlap":
        (directory / "child-2.xml").write_bytes(
            (directory / "child-1.xml").read_bytes()
        )
        changed.append("child-2.xml")
    else:
        (directory / "complete.txt").write_text(collection_text(GENERAL_NODES[:1]))
        changed.append("complete.txt")
    rehash(directory, changed)

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path)


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("missing lane", "exactly the planned lanes"),
        ("previous attempt", "exactly the planned lanes"),
        ("extra lane", "exactly the planned lanes"),
        ("fewer planned", "exactly the planned lanes"),
        ("more planned", "exactly the planned lanes"),
        ("reassigned", "differs from its assignment"),
        ("relabelled", "mismatched provenance"),
        ("different collection", "collected different tests"),
    ],
)
def test_scaffold_evidence_requires_exactly_the_planned_general_lanes(
    tmp_path: Path, corruption: str, match: str
) -> None:
    complete_evidence(tmp_path)
    first = lane_directory(tmp_path, "ubuntu-24.04", "3.15.3", "general-1")
    second = lane_directory(tmp_path, "ubuntu-24.04", "3.15.3", "general-2")
    counts = dict(COUNTS)
    if corruption == "missing lane":
        for path in second.iterdir():
            path.unlink()
        second.rmdir()
    elif corruption == "previous attempt":
        previous = lane_directory(tmp_path, "ubuntu-24.04", "3.15.3", "general-2", "1")
        second.rename(previous)
        receipt = previous / "receipt.json"
        data = parse_json_object(json.loads(receipt.read_text()))
        data["run_attempt"] = "1"
        receipt.write_text(json.dumps(data))
    elif corruption == "extra lane":
        lane_directory(tmp_path, "ubuntu-24.04", "3.15.3", "general-3").mkdir()
    elif corruption in {"fewer planned", "more planned"}:
        counts["ubuntu-24.04-3.15.3"] = 1 if corruption == "fewer planned" else 3
    elif corruption == "reassigned":
        report, other = first / "child-1.xml", second / "child-1.xml"
        first_data, second_data = report.read_bytes(), other.read_bytes()
        report.write_bytes(second_data)
        other.write_bytes(first_data)
        rehash(first, ["child-1.xml"])
        rehash(second, ["child-1.xml"])
    elif corruption == "relabelled":
        data = parse_json_object(json.loads((second / "receipt.json").read_text()))
        data["lane"] = "general-1"
        (second / "receipt.json").write_text(json.dumps(data))
    else:
        fewer = complete_nodes("ubuntu-24.04")[1:]
        (second / "complete.txt").write_text(collection_text(fewer))
        rehash(second, ["complete.txt"])

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path, counts)


@pytest.mark.parametrize(
    ("corruption", "failure", "match"),
    [
        ("missing", FileNotFoundError, "receipt.json"),
        ("extra", EvidenceFailure, "exactly the planned lanes"),
        ("stale", EvidenceFailure, "mismatched provenance"),
        ("stale attempt", EvidenceFailure, "mismatched provenance"),
        ("hash", EvidenceFailure, "hash differs from its receipt"),
        ("failed", EvidenceFailure, "execution did not succeed"),
        ("skipped", EvidenceFailure, "test did not pass"),
        (
            "execution",
            EvidenceFailure,
            "Installed Storage results are not its assignment",
        ),
        ("union", EvidenceFailure, "do not partition"),
        ("unexecuted general", EvidenceFailure, "differs from its assignment"),
        ("overlap", EvidenceFailure, "duplicate tests"),
    ],
)
def test_scaffold_evidence_refuses_incomplete_or_mismatched_execution(
    tmp_path: Path, corruption: str, failure: type[Exception], match: str
) -> None:
    complete_evidence(tmp_path)
    directory = lane_directory(tmp_path, "macos-15", "3.11.18", "storage")
    receipt = directory / "receipt.json"
    changed: list[str] = []
    if corruption == "missing":
        receipt.unlink()
    elif corruption == "extra":
        (tmp_path / "unexpected").mkdir()
    elif corruption in {"stale", "stale attempt"}:
        data = parse_json_object(json.loads(receipt.read_text()))
        if corruption == "stale":
            data["run_id"] = "122"
        else:
            data["run_attempt"] = "1"
        receipt.write_text(json.dumps(data))
    elif corruption == "hash":
        (directory / "tests.stdout").write_text("changed")
    elif corruption == "failed":
        (directory / "tests.exit").write_text("1\n")
        changed.append("tests.exit")
    elif corruption == "union":
        recollect(tmp_path, "macos-15", "3.11.18", "tests/plugins/storage/test_x.py::t")
    elif corruption == "unexecuted general":
        recollect(
            tmp_path, "macos-15", "3.11.18", "tests/test_unexecuted.py::test_value"
        )
    else:
        target = directory / "junit.xml"
        if corruption == "overlap":
            write_junit(target, identities((*STORAGE_NODES, GENERAL_NODES[1])))
        elif corruption == "execution":
            write_junit(target, frozenset({"tests.wrong.test_value"}))
        else:
            target.write_text(
                '<testsuites><testsuite><testcase classname="a" name="b">'
                "<skipped/></testcase></testsuite></testsuites>"
            )
        changed.append("junit.xml")
    if changed:
        rehash(directory, changed)

    with pytest.raises(failure, match=match):
        verify(tmp_path)


@pytest.mark.parametrize(
    "content",
    ["", "tests/a.py::test_a\ntests/a.py::test_a\n", "ERROR collecting tests/a.py\n"],
)
def test_collection_requires_a_nonempty_unique_successful_inventory(
    tmp_path: Path, content: str
) -> None:
    path = tmp_path / "selected.txt"
    path.write_text(content)

    with pytest.raises(EvidenceFailure):
        collection_nodes(path)


def test_collection_preserves_parameter_identity(tmp_path: Path) -> None:
    path = tmp_path / "selected.txt"
    path.write_text(
        "tests/test_general.py::TestCase::test_value[sqlite-a::b/c]\n"
        "\n1/2 tests collected (1 deselected) in 0.01s\n"
    )

    result = collection_nodes(path)

    assert result == {"tests.test_general.TestCase.test_value[sqlite-a::b/c]"}


@pytest.mark.parametrize(
    "lane", ["integration", "conformance", "general-0", f"general-{MAXIMUM_LANES + 1}"]
)
def test_record_refuses_an_unplanned_lane_before_reading_evidence(
    tmp_path: Path, lane: str
) -> None:
    missing = tmp_path / "absent"

    with pytest.raises(EvidenceFailure, match="unknown environment or lane"):
        record_lane(
            missing,
            "123",
            "1",
            REVISION,
            REQUESTED,
            "macos-15",
            "3.11.18",
            "sqlite",
            lane,
            (),
        )


@pytest.mark.parametrize(
    ("system", "python", "databases", "lane"),
    [
        ("ubuntu-24.04", "3.15.3", "sqlite,postgresql", "general-89"),
        ("macos-15", "3.15.3", "sqlite", "local-runtime-2"),
        ("macos-15", "3.11.18", "sqlite,postgresql", "local-runtime-2"),
        ("ubuntu-24.04", "3.11.18", "sqlite,postgresql", "general-89"),
    ],
)
def test_record_refuses_extra_lanes_outside_the_supported_environment(
    tmp_path: Path, system: str, python: str, databases: str, lane: str
) -> None:
    missing = tmp_path / "absent"

    with pytest.raises(EvidenceFailure) as failure:
        record_lane(
            missing,
            "123",
            ATTEMPT,
            REVISION,
            REQUESTED,
            system,
            python,
            databases,
            lane,
            (),
        )

    assert "unknown environment or lane" in str(failure.value)


@pytest.mark.parametrize(("system", "python", "databases"), ENVIRONMENTS)
def test_record_refuses_the_old_pi_lane(
    tmp_path: Path, system: str, python: str, databases: str
) -> None:
    missing = tmp_path / "absent"

    with pytest.raises(EvidenceFailure, match="unknown environment or lane"):
        record_lane(
            missing,
            "123",
            ATTEMPT,
            REVISION,
            REQUESTED,
            system,
            python,
            databases,
            "local-runtime-pi",
            ("-m", "not measurement", LAUNCH_MODULES[-1]),
        )


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("missing host fixture", "lacks its host fixture tests"),
        ("misplaced host fixture", "do not partition"),
        ("outside path", "outside its path"),
        ("arguments", "different pytest arguments"),
    ],
)
def test_local_runtime_lane_requires_its_host_fixture_tests(
    tmp_path: Path, corruption: str, match: str
) -> None:
    complete_evidence(tmp_path)
    directory = lane_directory(tmp_path, "ubuntu-24.04", "3.11.18", "local-runtime")
    nodes = primary_local_nodes("ubuntu-24.04")
    changed: list[str] = []
    if corruption == "missing host fixture":
        kept = tuple(node for node in nodes if "network_filesystem" not in node)
        write_junit(directory / "junit.xml", identities(kept))
        changed.append("junit.xml")
    elif corruption == "misplaced host fixture":
        extra = "tests/plugins/runtime/local/test_host.py::test_host"
        recollect(tmp_path, "ubuntu-24.04", "3.11.18", extra)
    elif corruption == "outside path":
        write_junit(
            directory / "junit.xml",
            identities((*nodes, "tests/test_other.py::test_value")),
        )
        changed.append("junit.xml")
    else:
        data = parse_json_object(json.loads((directory / "receipt.json").read_text()))
        data["arguments"] = ["tests/plugins/runtime/local"]
        (directory / "receipt.json").write_text(json.dumps(data))
    rehash(directory, changed)

    with pytest.raises(EvidenceFailure, match=match):
        verify(tmp_path)


def add_executed_node(
    root: Path, operating_system: str, python: str, node: str
) -> None:
    if general_nodes((node,)):
        for lane in general_lanes(LANES):
            directory = lane_directory(root, operating_system, python, lane)
            general_files(directory, lane, complete_nodes(operating_system, node))
            reports = [f"{name}.xml" for name in CHILD_NAMES]
            rehash(directory, ["complete.txt", *reports])
        return
    recollect(root, operating_system, python, node)
    split_storage = (operating_system, python) != ("ubuntu-24.04", "3.15.3")
    lane = STORAGE_SOURCE_LANE if split_storage else "storage"
    storage = lane_directory(root, operating_system, python, lane)
    nodes = STORAGE_NODES if split_storage else (*STORAGE_NODES, *INSTALLED_NODES)
    write_junit(storage / "junit.xml", identities((*nodes, node)))
    rehash(storage, ["junit.xml"])
    if split_storage:
        collection_files(storage, (*STORAGE_NODES, *INSTALLED_NODES, node))
        rehash(storage, ["complete.txt"])


@pytest.mark.parametrize(
    ("operating_system", "python", "node"),
    [
        (
            "ubuntu-24.04",
            "3.15.3",
            "tests/conformance/test_lifetime_transport.py::test_value",
        ),
        (
            "macos-15",
            "3.11.18",
            "tests/conformance/test_lifetime_journal_recovery.py::Case::test_value",
        ),
        (
            "macos-15",
            "3.11.18",
            "tests/plugins/storage/test_pressure_controller.py::test_value[sqlite]",
        ),
    ],
)
def test_scaffold_evidence_refuses_scheduled_modules_in_pull_request_lanes(
    tmp_path: Path, operating_system: str, python: str, node: str
) -> None:
    complete_evidence(tmp_path)
    add_executed_node(tmp_path, operating_system, python, node)

    with pytest.raises(
        EvidenceFailure, match="contains scheduled modules|contains an unassigned path"
    ):
        verify(tmp_path)


@pytest.mark.parametrize(
    "node",
    [
        "tests/plugins/storage/test_pressure_controller.py::test_value[sqlite]",
        "tests/conformance/test_lifetime_transport_boundaries.py::test_value",
    ],
)
def test_linux_pull_request_lanes_keep_unscheduled_neighbours(
    tmp_path: Path, node: str
) -> None:
    complete_evidence(tmp_path)
    add_executed_node(tmp_path, "ubuntu-24.04", "3.11.18", node)

    result = verify(tmp_path)

    assert result.tests == complete_total() + 1


def test_macos_storage_receipt_requires_the_scheduled_ignores(tmp_path: Path) -> None:
    complete_evidence(tmp_path)
    receipt = (
        lane_directory(tmp_path, "macos-15", "3.11.18", STORAGE_SOURCE_LANE)
        / "receipt.json"
    )
    data = parse_json_object(json.loads(receipt.read_text()))
    data["arguments"] = list(STORAGE_SOURCE_ARGUMENTS)
    receipt.write_text(json.dumps(data))

    with pytest.raises(EvidenceFailure, match="different pytest arguments"):
        verify(tmp_path)


@pytest.mark.parametrize(
    "missing",
    [
        "tests/plugins/storage/test_value.py::test_unexecuted",
        f"{INSTALLED_CONFORMANCE}::test_unexecuted",
    ],
)
def test_macos_storage_requires_each_collected_case(
    tmp_path: Path, missing: str
) -> None:
    pull_request_evidence(tmp_path)
    source = lane_directory(tmp_path, "macos-15", "3.11.18", STORAGE_SOURCE_LANE)
    collection_files(source, (*STORAGE_NODES, *INSTALLED_NODES, missing))
    rehash(source, ["complete.txt"])

    error = (
        "Storage collections differ"
        if missing.startswith(INSTALLED_CONFORMANCE)
        else "Storage differs from its collection"
    )
    with pytest.raises(EvidenceFailure, match=error):
        verify(tmp_path, event="pull_request")


def test_macos_storage_requires_the_original_owner_of_each_collected_case(
    tmp_path: Path,
) -> None:
    pull_request_evidence(tmp_path)
    for lane, nodes in (
        (STORAGE_SOURCE_LANE, INSTALLED_ASSIGNMENTS["storage"]),
        ("storage", STORAGE_NODES),
    ):
        directory = lane_directory(tmp_path, "macos-15", "3.11.18", lane)
        write_junit(directory / "junit.xml", identities(nodes))
        rehash(directory, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match="Storage differs from its collection"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize(
    "node",
    [
        "tests/test_foreign.py::test_value",
        "tests/plugins/storage/test_pressure_native_release.py::test_value",
    ],
)
def test_macos_storage_refuses_a_foreign_case_in_the_collection_and_report(
    tmp_path: Path, node: str
) -> None:
    pull_request_evidence(tmp_path)
    source = lane_directory(tmp_path, "macos-15", "3.11.18", STORAGE_SOURCE_LANE)
    collection_files(source, (*STORAGE_NODES, *INSTALLED_NODES, node))
    write_junit(source / "junit.xml", identities((*STORAGE_NODES, node)))
    rehash(source, ["complete.txt", "junit.xml"])

    with pytest.raises(EvidenceFailure, match="contains an unassigned path"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("lane", [STORAGE_SOURCE_LANE, *INSTALLED_ASSIGNMENTS])
def test_linux_floor_storage_requires_every_owning_receipt(
    tmp_path: Path, lane: str
) -> None:
    pull_request_evidence(tmp_path)
    shutil.rmtree(lane_directory(tmp_path, "ubuntu-24.04", "3.11.18", lane))

    with pytest.raises(EvidenceFailure, match="exactly the planned lanes"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_attempt", "1"),
        ("checkout_revision", "c" * 40),
        ("requested_revision", "c" * 40),
        ("databases", "sqlite"),
    ],
)
def test_linux_floor_storage_rejects_wrong_receipt_identity(
    tmp_path: Path, field: str, value: str
) -> None:
    pull_request_evidence(tmp_path)
    directory = lane_directory(
        tmp_path, "ubuntu-24.04", "3.11.18", STORAGE_EXTRA_INSTALLED_LANE
    )
    receipt = directory / "receipt.json"
    data = parse_json_object(json.loads(receipt.read_text()))
    data[field] = value
    receipt.write_text(json.dumps(data))

    with pytest.raises(EvidenceFailure, match="mismatched provenance"):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize(
    ("corruption", "error"),
    [
        ("collection", "Storage collections differ"),
        ("selection", "selection is not its assignment"),
        ("missing case", "results are not its assignment"),
        ("extra case", "results are not its assignment"),
        ("duplicate case", "contain duplicate tests"),
        ("failed collection", "execution did not succeed"),
        ("failed tests", "execution did not succeed"),
    ],
)
@pytest.mark.parametrize("system", ["ubuntu-24.04", "macos-15"])
def test_split_storage_rejects_rehashed_bad_evidence(
    tmp_path: Path, system: str, corruption: str, error: str
) -> None:
    pull_request_evidence(tmp_path)
    directory = lane_directory(
        tmp_path, system, "3.11.18", STORAGE_EXTRA_INSTALLED_LANE
    )
    selected = INSTALLED_ASSIGNMENTS[STORAGE_EXTRA_INSTALLED_LANE]
    match corruption:
        case "collection":
            (directory / "complete.txt").write_text(
                collection_text(INSTALLED_NODES[1:])
            )
            changed = "complete.txt"
        case "selection":
            (directory / "selection.txt").write_text(selection_text(selected[::-1]))
            changed = "selection.txt"
        case "missing case" | "extra case" | "duplicate case":
            changed = "junit.xml"
            nodes = selected
            if corruption == "missing case":
                nodes = selected[1:]
            elif corruption == "extra case":
                nodes = (*selected, f"{INSTALLED_CONFORMANCE}::test_uncollected")
            else:
                nodes = (*selected, *INSTALLED_ASSIGNMENTS["storage"])
            write_junit(directory / changed, identities(nodes))
        case _:
            changed = (
                "complete.exit" if corruption == "failed collection" else "tests.exit"
            )
            (directory / changed).write_text("1\n")
    rehash(directory, [changed])

    with pytest.raises(EvidenceFailure, match=error):
        verify(tmp_path, event="pull_request")


@pytest.mark.parametrize("system", ["ubuntu-24.04", "macos-15"])
def test_split_storage_requires_the_original_owner_of_every_case(
    tmp_path: Path,
    system: str,
) -> None:
    complete_evidence(tmp_path)
    for lane, nodes in (
        ("storage", INSTALLED_ASSIGNMENTS[STORAGE_EXTRA_INSTALLED_LANE]),
        (STORAGE_EXTRA_INSTALLED_LANE, INSTALLED_ASSIGNMENTS["storage"]),
    ):
        directory = lane_directory(tmp_path, system, "3.11.18", lane)
        write_junit(directory / "junit.xml", identities(nodes))
        rehash(directory, ["junit.xml"])

    with pytest.raises(EvidenceFailure, match="results are not its assignment"):
        verify(tmp_path)


@pytest.mark.parametrize("lane", tuple(INSTALLED_ASSIGNMENTS))
@pytest.mark.parametrize("system", ["ubuntu-24.04", "macos-15"])
def test_split_storage_producer_writes_the_assigned_node_ids(
    tmp_path: Path, system: str, lane: str
) -> None:
    collected = tmp_path / "complete.txt"
    collected.write_text(collection_text(INSTALLED_NODES[::-1]))
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()

    selection = write_storage_selection(collected, system, "3.11.18", lane, runner_temp)

    expected = selection_text(INSTALLED_ASSIGNMENTS[lane][::-1])
    assert selection.is_relative_to(runner_temp)
    assert selection.read_text() == expected
    assert (tmp_path / "selection.txt").read_text() == expected


@pytest.mark.parametrize(
    ("system", "python"),
    [("ubuntu-24.04", "3.15.3"), ("macos-15", "3.15.3"), ("macos-26", "3.11.18")],
)
def test_installed_storage_producer_refuses_a_nonfloor_environment(
    tmp_path: Path, system: str, python: str
) -> None:
    with pytest.raises(EvidenceFailure, match="unknown native installed Storage"):
        write_storage_selection(
            tmp_path / "complete.txt",
            system,
            python,
            STORAGE_EXTRA_INSTALLED_LANE,
            tmp_path,
        )


@pytest.mark.parametrize("lanes", [LANES, MAXIMUM_LANES - 1, MAXIMUM_LANES])
def test_lane_assignment_writes_planned_nodes_and_records_evidence(
    tmp_path: Path, lanes: int
) -> None:
    system, python, databases = ENVIRONMENTS[-1]
    extra = tuple(
        f"tests/test_extension_{index}.py::test_value"
        for index in range((lanes - LANES) * len(CHILD_NAMES))
    )
    collected = complete_nodes(system, *extra)
    lane = general_lanes(lanes)[-1]
    directory = tmp_path / "evidence"
    write_passed_lane_status(directory)
    general_files(directory, lane, collected, lanes)
    counts = planned_counts(json.dumps(dict.fromkeys(COUNTS, lanes)))

    children = write_assignment(
        directory / "complete.txt", system, python, lane, str(lanes), tmp_path, TABLE
    )
    receipt = record_lane(
        directory,
        "123",
        "1",
        REVISION,
        REQUESTED,
        system,
        python,
        databases,
        lane,
        lane_arguments(system, python, lane),
    )

    assert lane in [row["lane"] for row in matrix_rows(counts)["macos_general"]]
    assert receipt.lane == lane
    assert children == assign(general_nodes(collected), DURATIONS, lanes)[-1]
    for name, child in zip(CHILD_NAMES, children, strict=True):
        written = (tmp_path / f"{name}.args").read_text().splitlines()
        assert written == [node for node in collected if node in child.nodes]
        assert f"{name}.xml" in receipt.files


@pytest.mark.parametrize(
    ("system", "python", "lane", "lanes"),
    [
        ("macos-15", "3.11.18", "general-3", "2"),
        ("macos-15", "3.11.18", "general-1", str(MAXIMUM_LANES + 1)),
        ("ubuntu-24.04", "3.11.18", "general-1", "89"),
        ("ubuntu-24.04", "3.15.3", "general-1", "89"),
    ],
)
def test_lane_assignment_refuses_a_lane_outside_its_plan(
    tmp_path: Path, system: str, python: str, lane: str, lanes: str
) -> None:
    complete = tmp_path / "complete.txt"
    complete.write_text(collection_text(complete_nodes(system)))

    with pytest.raises(EvidenceFailure) as failure:
        write_assignment(complete, system, python, lane, lanes, tmp_path, TABLE)

    assert "planned" in str(failure.value)
    assert not any(tmp_path.glob("*.args"))


@pytest.mark.parametrize(
    "event", ["pull_request", "push", "schedule", "workflow_dispatch"]
)
def test_storage_source_evidence_has_exactly_one_owner_per_split_environment(
    event: str,
) -> None:
    expected = {
        ("macos-15", "3.11.18"): 1,
        ("ubuntu-24.04", "3.11.18"): 1,
        ("ubuntu-24.04", "3.15.3"): 0,
    }

    lanes = {
        (system, python): evidenced_lanes(system, python, LANES, event)
        for system, python, _ in ENVIRONMENTS
    }

    assert {
        key: names.count("storage-source") for key, names in lanes.items()
    } == expected
    assert all("static-checks" not in names for names in lanes.values())
    assert all("type-checks" not in names for names in lanes.values())
    assert all(len(names) == len(set(names)) for names in lanes.values())


def test_capacity_reports_bounded_module_names_without_parameters() -> None:
    durations = {
        "tests/api/test_slow.py": Record(91000, 2),
        "tests/test_unsafe\n.py": Record(80000, 1),
    }
    nodes = [
        "tests/api/test_slow.py::test_case[private]",
        "tests/api/test_slow.py::test_case[secret]",
        "tests/test_unsafe\n.py::test_case",
        "tests/test_new.py::test_unrecorded",
    ]

    line = capacity_line("ubuntu-24.04-3.11.18", nodes, durations, ())

    assert "test_slow.py 91.0" in line
    assert "recorded module 80.0" in line
    assert "test_new.py" not in line
    assert "private" not in line
    assert "secret" not in line
    assert "::" not in line
    assert "\n" not in line


@pytest.mark.parametrize(
    ("cases", "second_rate", "required"),
    [
        (267, TARGET_MILLISECONDS // 2, (89, 45)),
        (265, TARGET_MILLISECONDS, (None, None)),
        (267, TARGET_MILLISECONDS, (89, 89)),
        (270, TARGET_MILLISECONDS, (90, 90)),
    ],
)
def test_plan_reports_all_environments_when_a_linux_profile_overflows(
    tmp_path: Path,
    cases: int,
    second_rate: int,
    required: tuple[int | None, int | None],
) -> None:
    linux, macos = tmp_path / "linux.txt", tmp_path / "macos.txt"
    nodes = tuple(f"tests/test_{i}.py::test_case[private]" for i in range(cases))
    linux.write_text(collection_text(nodes))
    macos.write_text(collection_text(complete_nodes("macos-15")))
    summary = io.StringIO()
    table = Table(
        TABLE.run,
        TABLE.revision,
        {
            **TABLE.environments,
            "ubuntu-24.04-3.11.18": {"tests/known.py": Record(TARGET_MILLISECONDS, 1)},
            "ubuntu-24.04-3.15.3": {"tests/known.py": Record(second_rate, 1)},
        },
    )

    with pytest.raises(PlanFailure) as error:
        plan_outputs(linux, macos, table, summary)
    lines = summary.getvalue().splitlines()

    assert len(lines) == 3
    for line, python, count in zip(
        lines[:2], ("3.11.18", "3.15.3"), required, strict=True
    ):
        key = f"ubuntu-24.04-{python}"
        expected = "no fit" if count is None else str(count)
        refused = count is None or count > 88
        assert key in line
        assert f"{expected}/88 lanes" in line
        assert f"{cases} tests in {cases} new modules" in line
        assert ("no admitted plan" in line) is refused
        assert (key in str(error.value)) is refused
    assert "macos-15" in lines[2]
    assert "1/64 lanes" in lines[2]
    assert "private" not in summary.getvalue()


@pytest.mark.parametrize("legacy", [False, True])
def test_duration_comparison_reuses_the_collection_without_writing_the_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    complete_evidence(tmp_path)
    if legacy:
        for path in tmp_path.glob("scaffold-tests-attempt-*-general-1"):
            path.rename(path.with_name(path.name.replace(f"attempt-{ATTEMPT}-", "")))
        assert len(list(tmp_path.glob("scaffold-tests-ubuntu-*-general-1"))) == 2
    table_path = ROOT / "scripts/ci/lane_durations.json"
    before = table_path.read_bytes()
    candidate = Table(
        "2",
        REVISION,
        dict.fromkeys(COUNTS, {"tests/recent.py": Record(1700, 1)}),
    )

    compare_durations(tmp_path, TABLE, candidate)

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 6
    for key in COUNTS:
        current, proposed = (line for line in lines if key in line)
        assert current.startswith(f"Current {key}: {len(GENERAL_NODES)} general tests")
        assert proposed.startswith(
            f"Candidate {key}: {len(GENERAL_NODES)} general tests"
        )
        assert "1700 ms each" in proposed
    for line in lines:
        assert "181 new tests" in line
        assert "500 new tests" in line
        assert "10% slower" in line
        assert "420 s test" in line
    assert table_path.read_bytes() == before


def test_plan_outputs_split_lane_rows_by_platform(tmp_path: Path) -> None:
    linux, macos = tmp_path / "linux.txt", tmp_path / "macos.txt"
    linux.write_text(collection_text(complete_nodes("ubuntu-24.04")))
    macos.write_text(collection_text(complete_nodes("macos-15")))

    outputs = plan_outputs(linux, macos, TABLE)
    counts = planned_counts(outputs["lanes"])
    rows = matrix_rows(counts)

    assert counts == dict.fromkeys(COUNTS, 1)
    assert json.loads(outputs["linux"]) == {"include": rows["linux"]}
    assert json.loads(outputs["macos"]) == {"include": rows["macos"]}
    assert json.loads(outputs["macos_general"]) == {"include": rows["macos_general"]}
    assert {row["os"] for row in rows["linux"]} == {"ubuntu-24.04"}
    assert {row["os"] for row in rows["macos"]} == {"macos-15"}
    assert {row["os"] for row in rows["macos_general"]} == {"macos-15"}
    assert [row["lane"] for row in rows["macos"]] == [
        "type-checks",
        "static-checks",
        FIRST_LAUNCH,
        SECOND_LAUNCH,
        MACOS_EXTRA_LAUNCH_LANE,
        "local-runtime",
        "local-runtime-2",
        MACOS_PI_TOOLS_LANE,
        MACOS_PI_SEQUENCE_LANE,
        MACOS_PI_INSTALLATION_LANE,
        MACOS_LAUNCH_CHECKS_LANE,
        "storage",
        STORAGE_EXTRA_INSTALLED_LANE,
        STORAGE_SOURCE_LANE,
    ]
    assert [row["lane"] for row in rows["linux"][-2:]] == ["general-1", "general-1"]
    assert [row["lane"] for row in rows["macos_general"]] == [
        "worker-graphs",
        "general-1",
    ]
    worker_arguments = f"{TEAM_BRANCH_TEST} {PERSONAL_COVERAGE_TEST}"
    assert [
        (row["os"], row["python"], row["databases"], row["pytest-arguments"])
        for row in (*rows["linux"], *rows["macos_general"])
        if row["lane"] == "worker-graphs"
    ] == [
        ("ubuntu-24.04", "3.11.18", "sqlite,postgresql", worker_arguments),
        ("ubuntu-24.04", "3.15.3", "sqlite,postgresql", worker_arguments),
        ("macos-15", "3.11.18", "sqlite", worker_arguments),
    ]
    assert [row["lane"] for row in rows["linux"]].count("static-checks") == 2
    assert all(row["lane"] not in MACOS_ONLY_LAUNCH_LANES for row in rows["linux"])
    assert all(row["lane"] != STORAGE_SOURCE_LANE for row in rows["linux"])
    assert all(row["lane"] != "type-checks" for row in rows["linux"])
    assert [row["pytest-arguments"] for row in rows["macos"][:2]] == ["", ""]
    assert [
        row["pytest-arguments"]
        for row in rows["macos"]
        if row["lane"] == STORAGE_SOURCE_LANE
    ] == [" ".join(STORAGE_SOURCE_ARGUMENTS)]
    assert {
        row["lane"]: row["pytest-arguments"]
        for row in rows["macos"]
        if row["lane"] in INSTALLED_ASSIGNMENTS
    } == {"storage": "@selection.txt", STORAGE_EXTRA_INSTALLED_LANE: "@selection.txt"}
    assert {
        (row["python"], row["lane"]): row["pytest-arguments"]
        for row in rows["linux"]
        if row["lane"] in ("static-checks", "storage", STORAGE_EXTRA_INSTALLED_LANE)
    } == {
        ("3.11.18", "static-checks"): " ".join(STORAGE_SOURCE_ARGUMENTS),
        ("3.11.18", "storage"): "@selection.txt",
        ("3.11.18", STORAGE_EXTRA_INSTALLED_LANE): "@selection.txt",
        ("3.15.3", "static-checks"): "",
        ("3.15.3", "storage"): " ".join(STORAGE_ARGUMENTS),
    }
    assert [
        (row["os"], row["python"], row["databases"], row["pytest-arguments"])
        for row in (*rows["linux"], *rows["macos"])
        if row["lane"] == "local-runtime-2"
    ] == [
        (
            "ubuntu-24.04",
            "3.11.18",
            "sqlite,postgresql",
            " ".join(SECOND_LOCAL_MODULES),
        ),
        ("ubuntu-24.04", "3.15.3", "sqlite,postgresql", " ".join(SECOND_LOCAL_MODULES)),
        ("macos-15", "3.11.18", "sqlite", " ".join(SECOND_LOCAL_MODULES)),
    ]
    for matrix, environments in (("linux", 2), ("macos", 1)):
        assert [
            row["pytest-arguments"]
            for row in rows[matrix]
            if row["lane"] == "local-runtime"
        ] == [
            " ".join(
                (
                    *(f"--ignore={path}" for path in LAUNCH_MODULES),
                    *(f"--ignore={path}" for path in SECOND_LOCAL_MODULES),
                    "tests/plugins/runtime/local",
                )
            )
        ] * environments
        platform = "ubuntu-24.04" if matrix == "linux" else "macos-15"
        for lane in local_runtime_launch_lanes(platform):
            assert [
                row["pytest-arguments"] for row in rows[matrix] if row["lane"] == lane
            ] == ["@selection.txt"] * environments


def test_timing_summary_lists_all_unavailable_reports_before_the_first_failure(
    tmp_path: Path,
) -> None:
    root = tmp_path / "evidence"
    pull_request_evidence(root)
    first = lane_directory(root, "ubuntu-24.04", "3.11.18", "general-1")
    second = lane_directory(root, "ubuntu-24.04", "3.15.3", "general-2")
    (first / "child-1.xml").unlink()
    (first / "child-2.xml").write_bytes(b"")
    (second / "child-3.xml").unlink()
    (second / "child-3.xml").symlink_to(first / "child-3.xml")
    (second / "private.xml").write_text("private")
    summary = io.StringIO()

    with pytest.raises(PlanFailure, match="not a regular file"):
        report_timings(
            root, ATTEMPT, COUNTS, TABLE, "pull_request", io.StringIO(), summary
        )

    assert summary.getvalue().splitlines() == [
        "### Unavailable lane evidence",
        "",
        "- ubuntu-24.04-3.11.18 general-1 — child-1.xml, child-2.xml",
        "- ubuntu-24.04-3.15.3 general-2 — child-3.xml",
    ]


def test_timing_summary_identifies_a_launcher_without_a_receipt(
    tmp_path: Path,
) -> None:
    root = tmp_path / "evidence"
    pull_request_evidence(root)
    lane = lane_directory(root, "macos-15", "3.11.18", "local-runtime-launch-2")
    (lane / "receipt.json").unlink()
    (lane / "tests.exit").write_text("1\n")
    (lane / "tests.stdout").write_text("private")
    summary = io.StringIO()

    report_timings(root, ATTEMPT, COUNTS, TABLE, "pull_request", io.StringIO(), summary)

    assert summary.getvalue().splitlines() == [
        "### Unavailable lane evidence",
        "",
        "- macos-15-3.11.18 local-runtime-launch-2 — receipt.json",
    ]
    with pytest.raises(FileNotFoundError, match="receipt.json"):
        verify(root, event="pull_request")


def test_timing_summary_includes_missing_special_and_scheduled_files(
    tmp_path: Path,
) -> None:
    complete_evidence(tmp_path)
    storage = lane_directory(tmp_path, "ubuntu-24.04", "3.11.18", "storage-source")
    general = lane_directory(tmp_path, "macos-15", "3.11.18", "general-2")
    (storage / "junit.xml").write_bytes(b"")
    (general / "receipt.json").unlink()
    (general / "receipt.json").symlink_to(storage / "receipt.json")
    summary = io.StringIO()

    report_timings(tmp_path, ATTEMPT, COUNTS, TABLE, "schedule", io.StringIO(), summary)

    assert summary.getvalue().splitlines() == [
        "### Unavailable lane evidence",
        "",
        "- ubuntu-24.04-3.11.18 storage-source — junit.xml",
        "- macos-15-3.11.18 general-2 — receipt.json",
    ]


def test_complete_pull_request_timings_do_not_require_scheduled_reports(
    tmp_path: Path,
) -> None:
    root = tmp_path / "evidence"
    pull_request_evidence(root)
    summary = io.StringIO()
    output = io.StringIO()

    report_timings(root, ATTEMPT, COUNTS, TABLE, "pull_request", output, summary)

    assert not summary.getvalue()
    assert output.getvalue().count("planned ") == LANES * 2 * len(CHILD_NAMES)


def ubuntu_lane_evidence(
    root: Path,
    target: str,
    lanes: int,
) -> tuple[Path, dict[str, int], Table]:
    selected = environment_key("ubuntu-24.04", target)
    nodes = (
        *GENERAL_NODES,
        *(
            f"tests/test_extra_{index}.py::test_value"
            for index in range(lanes * len(CHILD_NAMES) - len(GENERAL_NODES))
        ),
    )
    durations = {module_of(node): Record(TARGET_MILLISECONDS, 1) for node in nodes}
    duration_table = Table(
        TABLE.run, TABLE.revision, {**TABLE.environments, selected: durations}
    )
    complete = complete_nodes("ubuntu-24.04", *nodes[len(GENERAL_NODES) :])
    linux_collection = root.parent / "linux.txt"
    macos_collection = root.parent / "macos.txt"
    linux_collection.write_text(collection_text(complete))
    macos_collection.write_text(collection_text(complete_nodes("macos-15")))
    outputs = plan_outputs(linux_collection, macos_collection, duration_table)
    counts = planned_counts(outputs["lanes"])
    assert counts == {key: lanes if key == selected else 1 for key in COUNTS}
    linux_rows = matrix_rows(counts)["linux"]
    assert json.loads(outputs["linux"]) == {"include": linux_rows}
    assert [
        row["python"] for row in linux_rows if row["lane"] == f"general-{lanes}"
    ] == [target]

    pull_request_evidence(root)
    for system, python, databases in ENVIRONMENTS[:2]:
        key = environment_key(system, python)
        for lane in general_lanes(LANES):
            shutil.rmtree(lane_directory(root, system, python, lane))
        for lane in general_lanes(counts[key]):
            directory = lane_directory(root, system, python, lane)
            write_passed_lane_status(directory)
            general_files(
                directory, lane, complete, counts[key], duration_table.environments[key]
            )
            record_lane(
                directory,
                "123",
                ATTEMPT,
                REVISION,
                REQUESTED,
                system,
                python,
                databases,
                lane,
                (),
            )
    return (
        lane_directory(root, "ubuntu-24.04", target, f"general-{lanes}"),
        counts,
        duration_table,
    )


@pytest.mark.parametrize(("python", "lanes"), UBUNTU_LANE_COUNTS)
@pytest.mark.parametrize(
    ("change", "failure"),
    [
        ("missing", "does not cover exactly the planned lanes"),
        ("assignment", "child differs from its assignment"),
        ("attempt", "receipt has mismatched provenance"),
    ],
)
def test_scaffold_refuses_incorrect_evidence_from_the_last_ubuntu_lane(
    tmp_path: Path, python: str, lanes: int, change: str, failure: str
) -> None:
    root = tmp_path / "evidence"
    lane, counts, duration_table = ubuntu_lane_evidence(root, python, lanes)
    if change == "missing":
        shutil.rmtree(lane)
    if change == "assignment":
        first, second = (lane / f"{name}.xml" for name in CHILD_NAMES[:2])
        first_data, second_data = first.read_bytes(), second.read_bytes()
        first.write_bytes(second_data)
        second.write_bytes(first_data)
        rehash(lane, [first.name, second.name])
    if change == "attempt":
        receipt = lane / "receipt.json"
        data = parse_json_object(json.loads(receipt.read_text()))
        data["run_attempt"] = "1"
        receipt.write_text(json.dumps(data))

    with pytest.raises(EvidenceFailure) as error:
        verify_scaffold(
            root,
            "123",
            ATTEMPT,
            REVISION,
            REQUESTED,
            counts,
            duration_table,
            "pull_request",
        )

    assert failure in str(error.value)


@pytest.mark.parametrize(("python", "lanes"), UBUNTU_LANE_COUNTS)
def test_scaffold_joins_exact_evidence_from_the_last_ubuntu_lane(
    tmp_path: Path, python: str, lanes: int
) -> None:
    root = tmp_path / "evidence"
    lane, counts, duration_table = ubuntu_lane_evidence(root, python, lanes)
    last_lane = f"general-{lanes}"

    children = write_assignment(
        lane / "complete.txt",
        "ubuntu-24.04",
        python,
        last_lane,
        str(lanes),
        tmp_path,
        duration_table,
    )
    timings = next(
        records
        for records in observed_timings(
            root, ATTEMPT, counts, duration_table, "pull_request"
        )
        if records[0].lane == last_lane
    )
    result = verify_scaffold(
        root,
        "123",
        ATTEMPT,
        REVISION,
        REQUESTED,
        counts,
        duration_table,
        "pull_request",
    )

    assert [timing.child for timing in timings] == list(CHILD_NAMES)
    assert [timing.planned for timing in timings] == [TARGET_MILLISECONDS] * 3
    for name, child in zip(CHILD_NAMES, children, strict=True):
        assert (tmp_path / f"{name}.args").read_text().splitlines() == sorted(
            child.nodes
        )
    assert result.lanes == lanes + 8 + 1 + 6 + 12


@pytest.mark.parametrize(
    ("key", "count"),
    [
        ("macos-15-3.11.18", MAXIMUM_LANES + 1),
        ("ubuntu-24.04-3.11.18", 89),
        ("ubuntu-24.04-3.15.3", 89),
    ],
)
def test_planned_counts_refuse_the_first_lane_above_each_limit(
    key: str, count: int
) -> None:
    text = json.dumps({**COUNTS, key: count})

    with pytest.raises(EvidenceFailure) as failure:
        planned_counts(text)

    assert str(failure.value) == "the planned general lane count is invalid"


@pytest.mark.parametrize(
    "case",
    [
        ("[]", "the planned lane counts are not an object"),
        (
            '{"ubuntu-24.04-3.11.18": 1, "ubuntu-24.04-3.15.3": 1}',
            "the planned lane counts lack an environment",
        ),
        (
            '{"ubuntu-24.04-3.11.18": 1, "ubuntu-24.04-3.15.3": 1, '
            '"macos-15-3.11.18": 0}',
            "the planned general lane count is invalid",
        ),
        (
            '{"ubuntu-24.04-3.11.18": 1, "ubuntu-24.04-3.15.3": 1, '
            '"macos-15-3.11.18": true}',
            "the planned lane counts are invalid",
        ),
        (
            '{"ubuntu-24.04-3.11.18": 1, "ubuntu-24.04-3.15.3": 1, '
            '"macos-15-3.11.18": 1, "macos-26-3.11.18": 1}',
            "the planned lane counts are invalid",
        ),
        (
            '{"ubuntu-24.04-3.11.18": 1, "ubuntu-24.04-3.11.18": 1, '
            '"ubuntu-24.04-3.15.3": 1, "macos-15-3.11.18": 1}',
            "duplicate evidence fields",
        ),
    ],
)
def test_planned_counts_refuse_invalid_lane_counts(case: tuple[str, str]) -> None:
    text, expected = case

    with pytest.raises(EvidenceFailure) as failure:
        planned_counts(text)

    assert str(failure.value) == expected


@pytest.mark.parametrize(("recorded", "notice"), [(1250, False), (1251, True)])
def test_timing_lines_mark_children_beyond_their_plan(
    recorded: int, notice: bool
) -> None:
    timing = ChildTiming("macos-15-3.11.18", "general-1", "child-1", 1000, recorded)

    lines = timing_lines(timing)

    assert lines.startswith("macos-15-3.11.18 general-1 child-1: planned 1.0 s")
    assert ("::notice title=Scaffold lane plan::" in lines) is notice


def scheduled_report(
    path: Path, modules: tuple[str, ...], *extra: str
) -> tuple[str, ...]:
    nodes = (*(f"{module}::test_value" for module in modules), *extra)
    write_junit(path, identities(nodes))
    return nodes


@pytest.mark.parametrize(("operating_system", "lane"), list(SCHEDULED_LANES))
def test_scheduled_lane_evidence_accepts_every_passing_module(
    tmp_path: Path, operating_system: str, lane: str
) -> None:
    modules = SCHEDULED_LANES[(operating_system, lane)]
    report = tmp_path / "junit.xml"
    nodes = scheduled_report(report, modules)

    result = verify_scheduled(report, operating_system, lane)

    assert result == {"modules": len(modules), "tests": len(nodes)}


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("missing module", "lacks a module"),
        ("outside module", "outside its modules"),
        ("neighbour module", "outside its modules"),
        ("failed test", "did not pass"),
        ("unknown lane", "unknown environment or lane"),
    ],
)
def test_scheduled_lane_evidence_refuses_incomplete_or_foreign_execution(
    tmp_path: Path, corruption: str, match: str
) -> None:
    modules = SCHEDULED_LANES[("ubuntu-24.04", "lifetime")]
    report = tmp_path / "junit.xml"
    lane = "lifetime"
    if corruption == "missing module":
        scheduled_report(report, modules[1:])
    elif corruption == "outside module":
        scheduled_report(report, modules, "tests/test_general.py::test_value")
    elif corruption == "neighbour module":
        scheduled_report(
            report,
            modules,
            "tests/conformance/test_lifetime_transport_boundaries.py::test_value",
        )
    elif corruption == "failed test":
        report.write_text(
            '<testsuite><testcase classname="tests.conformance.'
            'test_lifetime_resume" name="test_value"><failure/></testcase>'
            "</testsuite>"
        )
    else:
        scheduled_report(report, modules)
        lane = "storage"

    with pytest.raises(EvidenceFailure, match=match):
        verify_scheduled(report, "ubuntu-24.04", lane)


@pytest.mark.parametrize("environment", list(COUNTS))
def test_refresh_refuses_missing_general_lanes_before_replacing_the_table(
    tmp_path: Path, environment: str
) -> None:
    complete_evidence(tmp_path)
    for receipt in tmp_path.glob("*/receipt.json"):
        fields = parse_json_object(json.loads(receipt.read_text()))
        fields["requested_revision"] = REVISION
        receipt.write_text(json.dumps(fields))
    system, _, python = environment.rpartition("-")
    for lane in general_lanes(LANES):
        shutil.rmtree(lane_directory(tmp_path, system, python, lane))
    table_path = ROOT / "scripts/ci/lane_durations.json"
    before = table_path.read_bytes()

    with pytest.raises(PlanFailure, match="general lanes of every environment"):
        refresh_durations(tmp_path)

    assert table_path.read_bytes() == before
