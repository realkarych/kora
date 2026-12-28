import os
import select
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import cast

import pytest

from scripts.ci.lane_limits import FALLBACK_LANES
from scripts.ci.lane_plan import (
    LOCAL_RUNTIME_LAUNCH_LANES,
    MACOS_ONLY_LAUNCH_LANES,
    local_runtime_launch_lanes,
)
from tests.measurements.storage_evidence_common import EvidenceFailure, junit_nodes
from tests.scaffold_evidence import CHILD_NAMES, matrix_arguments
from tests.support.ci_progress import (
    Progress,
    failure_summary,
    job_context,
    last_phases,
)

ROOT = Path(__file__).resolve().parents[2]
COHORT_SCRIPT = ROOT / "scripts/ci/ordinary_cohorts.sh"
LANE_SCRIPT = ROOT / "scripts/ci/scaffold_lane.sh"


def shard_evidence(children: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        f"{child}.{suffix}" for child in children for suffix in ("log", "xml", "exit")
    )


def sourced(script: Path, commands: str) -> list[str]:
    return ["/bin/bash", "-c", f'source "$1"\n{commands}', "bash", str(script)]


@pytest.mark.parametrize(
    ("system", "module", "node", "required"),
    [
        (
            "ubuntu-24.04",
            "test_pi_installed_read.py",
            "test_installed_pi_read_closes_the_original_sdk_and_file_helper",
            True,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_sequence.py",
            "test_installed_pi_sequence_admits_after_original_settlement[success]",
            True,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_sequence.py",
            "test_installed_pi_sequence_admits_after_original_settlement[scoped_stop]",
            True,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_sequence.py",
            "test_installed_pi_sequence_admits_after_original_settlement[ordinary]",
            True,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_sequence.py",
            "test_installed_pi_sequence_admits_after_original_settlement_extra[success]",
            False,
        ),
        (
            "ubuntu-24.04",
            "test_pi_native_launch.py",
            "test_pi_sdk_uses_closed_session_and_reaps",
            False,
        ),
        (
            "ubuntu-24.04",
            "test_pi_native_tools.py",
            "test_installed_pi_read_closes_the_original_sdk_and_file_helper",
            False,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_suite.py",
            "test_installed_pi_harness_suite",
            True,
        ),
        (
            "ubuntu-24.04",
            "test_pi_installed_suite.py",
            "test_installed_pi_harness_suite_extra",
            False,
        ),
        (
            "macos-15",
            "test_pi_installed_suite.py",
            "test_installed_pi_harness_suite",
            False,
        ),
        (
            "macos-15",
            "test_pi_installed_sequence.py",
            "test_installed_pi_sequence_admits_after_original_settlement[success]",
            False,
        ),
    ],
)
def test_lane_shell_selects_pinned_pnpm_for_installed_pi_wheels(
    tmp_path: Path, system: str, module: str, node: str, required: bool
) -> None:
    selection = tmp_path / "selection.txt"
    selection.write_text(
        "tests/plugins/runtime/local/test_launcher.py::test_role_launch\n"
        f"tests/plugins/runtime/local/{module}::{node}\n"
    )
    completed = subprocess.run(
        [*sourced(LANE_SCRIPT, 'requires_pi_core_wheel_pnpm "$2"'), str(selection)],
        cwd=ROOT,
        env={**os.environ, "KORA_SCAFFOLD_OS": system},
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert completed.returncode == (0 if required else 1)


def toml_table(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def configured_testpaths() -> tuple[str, ...]:
    document = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = toml_table(
        toml_table(toml_table(document["tool"])["pytest"])["ini_options"]
    )
    return tuple(str(path) for path in cast(list[object], options["testpaths"]))


def is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(f"{root}/")


def selected_files(arguments: list[str]) -> frozenset[str]:
    candidates = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
    ]
    ignored = [
        argument.removeprefix("--ignore=")
        for argument in arguments
        if argument.startswith("--ignore=")
    ]
    roots = [argument for argument in arguments if not argument.startswith("-")]
    return frozenset(
        path
        for path in candidates
        if any(is_under(path, root) for root in roots or configured_testpaths())
        and not any(is_under(path, ignore) for ignore in ignored)
    )


@pytest.mark.parametrize("python", ["3.11.18", "3.15.3"])
def test_linux_disk_lane_leaves_network_filesystem_checks_in_full_lane(
    python: str,
) -> None:
    runtime = "tests/plugins/runtime/local"
    network = f"{runtime}/test_state_root.py"
    disk = {f"{runtime}/test_command.py", f"{runtime}/test_first_grant.py"}

    full_lane = selected_files(
        list(matrix_arguments("ubuntu-24.04", python, "local-runtime"))
    )
    disk_lane = selected_files(
        list(matrix_arguments("ubuntu-24.04", python, "local-runtime-2"))
    )

    assert network in full_lane
    assert network not in disk_lane
    assert disk <= disk_lane
    assert full_lane.isdisjoint(disk_lane)


LANE_NAMES = [
    ("ubuntu-24.04", "general-1", True),
    ("macos-15", "general-3", True),
    ("ubuntu-24.04", "storage", True),
    ("macos-15", "local-runtime", True),
    ("ubuntu-24.04", "local-runtime-2", False),
    ("macos-15", "local-runtime-2", False),
    ("ubuntu-24.04", "worker-graphs", False),
    ("macos-15", "worker-graphs", False),
    *(
        (system, lane, True)
        for system in ("ubuntu-24.04", "macos-15")
        for lane in LOCAL_RUNTIME_LAUNCH_LANES
    ),
    ("ubuntu-24.04", "local-runtime-pi", False),
    ("macos-15", "local-runtime-pi", False),
    ("macos-15", "local-runtime-launch", False),
    *(("ubuntu-24.04", lane, False) for lane in MACOS_ONLY_LAUNCH_LANES),
    ("macos-15", "local-runtime-launch-8", False),
    ("ubuntu-24.04", "general-0", False),
    ("macos-15", "general-10", True),
    ("macos-15", "general-13", True),
    ("macos-15", "general-12", True),
    ("macos-15", "general-16", True),
    ("macos-15", "general-17", True),
    ("macos-15", "general-19", True),
    ("macos-15", "general-20", True),
    ("macos-15", f"general-{FALLBACK_LANES - 1}", True),
    ("macos-15", f"general-{FALLBACK_LANES}", True),
    ("macos-15", f"general-{FALLBACK_LANES + 1}", False),
    ("macos-15", "general-01", False),
    ("ubuntu-24.04", "general-9", True),
    ("ubuntu-24.04", "general-10", True),
    ("ubuntu-24.04", "general-13", True),
    ("ubuntu-24.04", "general-12", True),
    ("ubuntu-24.04", "general-16", True),
    ("ubuntu-24.04", "general-17", True),
    ("ubuntu-24.04", "general-19", True),
    ("ubuntu-24.04", "general-20", True),
    ("ubuntu-24.04", f"general-{FALLBACK_LANES - 1}", True),
    ("ubuntu-24.04", f"general-{FALLBACK_LANES}", True),
    ("ubuntu-24.04", f"general-{FALLBACK_LANES + 1}", False),
    ("ubuntu-24.04", "general-01", False),
    ("ubuntu-24.04", "conformance", False),
    ("macos-15", "remainder", False),
    ("ubuntu-24.04", "integration", False),
    ("ubuntu-24.04", "static-checks", False),
    ("macos-15", "static-checks", False),
    ("ubuntu-24.04", "", False),
    ("macos-26", "general-1", False),
    *(("macos-26", lane, False) for lane in LOCAL_RUNTIME_LAUNCH_LANES),
]


@pytest.mark.parametrize(("system", "lane", "admitted"), LANE_NAMES)
def test_lane_shell_admits_only_planned_lane_names(
    tmp_path: Path, system: str, lane: str, admitted: bool
) -> None:
    environment = {**os.environ, "KORA_SCAFFOLD_OS": system, "KORA_SCAFFOLD_LANE": lane}
    environment.pop("KORA_SCAFFOLD_PYTHON", None)

    result = subprocess.run(
        sourced(LANE_SCRIPT, "admit_lane\nprintf admitted\n"),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert (result.returncode == 0) is admitted
    assert (result.stdout == b"admitted") is admitted


@pytest.mark.parametrize(
    ("system", "python", "lane", "admitted"),
    [
        *(
            (system, python, f"general-{number}", number <= limit)
            for system, python, limit in (
                ("ubuntu-24.04", "3.11.18", 88),
                ("ubuntu-24.04", "3.15.3", 88),
                ("ubuntu-24.04", "3.14.0", 26),
                ("macos-15", "3.11.18", 64),
            )
            for number in range(24, 90)
        ),
        ("macos-15", "3.11.18", "storage-source", True),
        ("macos-15", "3.15.3", "storage-source", False),
        ("ubuntu-24.04", "3.11.18", "storage-source", True),
        ("ubuntu-24.04", "3.15.3", "storage-source", False),
        ("ubuntu-24.04", "3.11.18", "local-runtime-2", True),
        ("ubuntu-24.04", "3.15.3", "local-runtime-2", True),
        ("ubuntu-24.04", "3.14.0", "local-runtime-2", False),
        ("macos-15", "3.11.18", "local-runtime-2", True),
        ("macos-15", "3.15.3", "local-runtime-2", False),
        ("ubuntu-24.04", "3.11.18", "worker-graphs", True),
        ("ubuntu-24.04", "3.15.3", "worker-graphs", True),
        ("ubuntu-24.04", "3.14.0", "worker-graphs", False),
        ("macos-15", "3.11.18", "worker-graphs", True),
        ("macos-15", "3.15.3", "worker-graphs", False),
        *(("macos-15", "3.11.18", lane, True) for lane in MACOS_ONLY_LAUNCH_LANES),
        *(("macos-15", "3.15.3", lane, False) for lane in MACOS_ONLY_LAUNCH_LANES),
        *(("ubuntu-24.04", "3.11.18", lane, False) for lane in MACOS_ONLY_LAUNCH_LANES),
    ],
)
def test_lane_shell_restricts_extra_lanes_to_their_platform_and_python(
    tmp_path: Path, system: str, python: str, lane: str, admitted: bool
) -> None:
    environment = {
        **os.environ,
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": python,
        "KORA_SCAFFOLD_LANE": lane,
    }

    result = subprocess.run(
        sourced(LANE_SCRIPT, "admit_lane\nprintf admitted\n"),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert (result.returncode == 0) is admitted
    assert (result.stdout == b"admitted") is admitted


@pytest.mark.parametrize(
    ("system", "lane"),
    [
        (system, lane)
        for system in ("ubuntu-24.04", "macos-15")
        for lane in (
            "local-runtime",
            "local-runtime-2",
            "worker-graphs",
            *local_runtime_launch_lanes(system),
        )
    ],
)
def test_runtime_and_worker_shell_selects_nonmeasurement_tests(
    tmp_path: Path, system: str, lane: str
) -> None:
    environment = {
        **os.environ,
        "KORA_SCAFFOLD_OS": system,
        "KORA_SCAFFOLD_PYTHON": "3.11.18",
        "KORA_SCAFFOLD_LANE": lane,
    }
    commands = (
        'admit_lane\nlane_selection\nprintf "%s\\n" "${KORA_SCAFFOLD_SELECTION[@]}"'
    )

    result = subprocess.run(
        sourced(LANE_SCRIPT, commands),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"-m\nnot measurement\n"


HEADROOM_WARNING = b"::warning title=Scaffold lane headroom::macos-15 Python 3.11.18 "


@pytest.mark.parametrize(("elapsed", "warned"), [(400, False), (451, True)])
def test_lane_warns_when_its_job_runs_beyond_the_headroom_threshold(
    tmp_path: Path, elapsed: int, warned: bool
) -> None:
    environment = {
        **os.environ,
        "KORA_SCAFFOLD_OS": "macos-15",
        "KORA_SCAFFOLD_PYTHON": "3.11.18",
        "KORA_SCAFFOLD_LANE": "general-2",
    }
    commands = (
        f"KORA_LANE_STARTED=$(($(date +%s) - {elapsed}))\n"
        "require_lane_start\ntrap report_headroom EXIT\nexit 3\n"
    )

    result = subprocess.run(
        sourced(LANE_SCRIPT, commands),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == 3
    expected = HEADROOM_WARNING + b"general-2 lane job ran"
    assert result.stdout.startswith(expected) is warned
    assert (b"more than 450 s of the 1200 s job deadline" in result.stdout) is warned


@pytest.mark.parametrize("started", ["", "0", "1.5", "soon"])
def test_lane_refuses_a_missing_job_start(tmp_path: Path, started: str) -> None:
    environment = {**os.environ, "KORA_LANE_STARTED": started}

    result = subprocess.run(
        sourced(LANE_SCRIPT, "require_lane_start\nprintf started\n"),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode != 0
    assert result.stdout == b""


def test_children_run_exactly_their_argument_files(tmp_path: Path) -> None:
    source = tmp_path / "test_planned.py"
    source.write_text(
        "def test_first() -> None:\n    pass\n\n\n"
        "def test_second() -> None:\n    pass\n\n\n"
        "def test_third() -> None:\n    pass\n"
    )
    output = tmp_path / "output"
    output.mkdir()
    root = f"--rootdir={tmp_path}\n"
    (output / "child-1.args").write_text(
        f"{root}{source}::test_third\n{source}::test_first\n"
    )
    (output / "child-2.args").write_text(f"{root}{source}::test_second\n")

    result = subprocess.run(
        ["/bin/bash", str(COHORT_SCRIPT)],
        cwd=ROOT,
        env={**os.environ, "KORA_ORDINARY_OUTPUT": str(output)},
        capture_output=True,
        check=False,
        timeout=60,
    )

    first_log = (output / "child-1.log").read_text()
    assert result.returncode == 0, result.stdout + result.stderr
    assert junit_nodes(output / "child-1.xml") == {
        "test_planned.test_third",
        "test_planned.test_first",
    }
    assert junit_nodes(output / "child-2.xml") == {"test_planned.test_second"}
    assert first_log.index("test_third") < first_log.index("test_first")
    for child in ("child-1", "child-2"):
        phases = last_phases(output / f"{child}.progress")
        assert phases[0].endswith(" startup")
        assert phases[-1].endswith(" finished")
    assert [(output / f"child-{index}.exit").read_text() for index in (1, 2)] == [
        "0\n",
        "0\n",
    ]


@pytest.mark.parametrize("invalid", ["empty", "symlink", "missing"])
def test_launcher_refuses_invalid_argument_files_before_any_child_starts(
    tmp_path: Path, invalid: str
) -> None:
    first = tmp_path / "child-1.args"
    second = tmp_path / "child-2.args"
    first.write_text("tests/test_value.py::test_value\n")
    if invalid == "empty":
        second.write_text("")
    elif invalid == "symlink":
        second.symlink_to(first)
    else:
        first.unlink()

    result = subprocess.run(
        sourced(COHORT_SCRIPT, "launch_children\nprintf launched\n"),
        cwd=tmp_path,
        env={**os.environ, "KORA_ORDINARY_OUTPUT": str(tmp_path)},
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode != 0
    assert result.stdout == b""
    assert not any(tmp_path.glob("*.log"))


@pytest.mark.parametrize("failed_child", [None, 0, 1, 2])
def test_ordinary_shell_joins_all_owned_children_after_failure(
    tmp_path: Path, failed_child: int | None
) -> None:
    launches = ["pids=()", "names=(child-1 child-2 child-3)"]
    for index in range(3):
        exit_code = 1 if index == failed_child else 0
        launches.append(f'(printf complete > "{index}"; exit {exit_code}) &')
        launches.append('pids+=("$!")')
    script = "\n".join(launches) + '\njoin_groups\nexit "$result"\n'

    result = subprocess.run(
        sourced(COHORT_SCRIPT, script),
        cwd=tmp_path,
        env={**os.environ, "KORA_ORDINARY_OUTPUT": str(tmp_path)},
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == (0 if failed_child is None else 1)
    assert all((tmp_path / str(index)).read_text() == "complete" for index in range(3))
    for index, name in enumerate(CHILD_NAMES):
        assert (tmp_path / f"{name}.exit").read_text() == (
            "1\n" if index == failed_child else "0\n"
        )


def test_ordinary_background_pytest_preserves_interruptible_children(
    tmp_path: Path,
) -> None:
    source = tmp_path / "test_signal.py"
    source.write_text(
        "import signal\n\n"
        "def test_interruptible_child() -> None:\n"
        "    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler\n"
    )
    script = (
        '"$KORA_TEST_PYTHON" -m tests.support.ordinary_pytest -q '
        '"$KORA_TEST_SOURCE" &\n'
        'pid="$!"\nwait "$pid"\n'
    )

    result = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail", "-c", script],
        env={
            **os.environ,
            "KORA_TEST_PYTHON": sys.executable,
            "KORA_TEST_SOURCE": str(source),
        },
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert b"1 passed" in result.stdout


@pytest.mark.parametrize("fails", [False, True])
def test_ordinary_first_failure_finalizes_fixture_and_evidence(
    tmp_path: Path, fails: bool
) -> None:
    source = tmp_path / "test_exitfirst.py"
    report = tmp_path / "junit.xml"
    source.write_text(
        "from collections.abc import Iterator\n"
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        f"FAILS = {fails!r}\n\n"
        '@pytest.fixture(scope="session")\n'
        "def owned_resource() -> Iterator[Path]:\n"
        '    resource = Path(__file__).with_name("owned-resource")\n'
        "    resource.mkdir()\n"
        "    try:\n"
        "        yield resource\n"
        "    finally:\n"
        "        resource.rmdir()\n"
        '        resource.with_name("released").write_text("released")\n\n'
        "def test_first(owned_resource: Path) -> None:\n"
        "    assert owned_resource.is_dir()\n"
        '    assert not FAILS, "first failure evidence"\n\n'
        "def test_later(owned_resource: Path) -> None:\n"
        "    assert owned_resource.is_dir()\n"
        '    owned_resource.with_name("later-ran").write_text("ran")\n'
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.support.ordinary_pytest",
            "-v",
            "--exitfirst",
            f"--rootdir={tmp_path}",
            f"--junitxml={report}",
            str(source),
        ],
        cwd=ROOT,
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == int(fails), result.stdout + result.stderr
    assert not (tmp_path / "owned-resource").exists()
    assert (tmp_path / "released").read_text() == "released"
    assert (tmp_path / "later-ran").exists() is (not fails)
    if fails:
        assert b"AssertionError: first failure evidence" in result.stdout
        assert b"1 failed" in result.stdout
        with pytest.raises(EvidenceFailure, match="test did not pass"):
            junit_nodes(report)
    else:
        assert b"2 passed" in result.stdout
        assert junit_nodes(report) == frozenset(
            {"test_exitfirst.test_first", "test_exitfirst.test_later"}
        )


def test_interrupted_cohort_preserves_only_regular_evidence(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    environment_file = tmp_path / "environment"
    environment = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(environment_file),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "KORA_SCAFFOLD_DIRECTORY": str(evidence),
        "KORA_SCAFFOLD_RUN": "123",
        "KORA_SCAFFOLD_ATTEMPT": "2",
        "KORA_WORKFLOW_REVISION": "a" * 40,
        "KORA_SCAFFOLD_OS": "ubuntu-24.04",
        "KORA_SCAFFOLD_PYTHON": "3.15.3",
        "KORA_SCAFFOLD_LANE": "general-27",
    }
    script = (
        "open_ordinary_output\n"
        'printf entered > "$KORA_ORDINARY_OUTPUT/child-1.log"\n'
        "printf ready\\n\nread -r finish\n"
    )

    with subprocess.Popen(
        sourced(LANE_SCRIPT, script),
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout is not None
            readable, _, _ = select.select([process.stdout], [], [], 5)
            assert readable
            assert process.stdout.read(5) == b"ready"
            output = Path(environment_file.read_text().strip().partition("=")[2])
            assert (output / "child-1.log").read_text() == "entered"
            process.terminate()
            process.wait(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    (output / "cache-child-2").mkdir()
    (output / "tmp-child-2").mkdir()
    (output / "tmp-child-2" / "private").write_text("fixture-payload")
    (output / "child-2.log").symlink_to(output / "tmp-child-2" / "private")
    os.mkfifo(output / "child-2.xml")
    (output / "child-3.xml").mkdir()
    (output / "child-3.args").write_text("tests/test_value.py::test_value\n")
    (output / "child-1.progress").write_text(
        "126ms 0123456789abcdef postgres-drop\n"
        "127ms 0123456789abcdef fixture-payload\n"
        "::error::private\n"
    )
    (output / "child-2.progress").symlink_to(output / "child-1.progress")
    os.mkfifo(output / "child-3.progress")

    copied = subprocess.run(
        ["/bin/bash", str(LANE_SCRIPT), "preserve"],
        env={**environment, "KORA_ORDINARY_OUTPUT": str(output)},
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert process.returncode is not None
    assert process.returncode != 0
    assert copied.returncode == 0, copied.stderr
    assert sorted(path.name for path in evidence.iterdir()) == ["child-1.log"]
    assert (evidence / "child-1.log").read_text() == "entered"
    assert not (evidence / "receipt.json").exists()
    summary = (tmp_path / "summary").read_bytes()
    assert summary == copied.stdout
    assert b"Run 123, attempt 2" in summary
    assert b"a" * 40 in summary
    assert b"ubuntu-24.04, Python 3.15.3, general-27" in summary
    assert (
        job_context({**environment, "KORA_SCAFFOLD_RUN": "1\n::error::private"}) == ""
    )
    assert summary.count(b"no exit status recorded") == 3
    assert summary.count(b"missing test report") == 3
    assert summary.count(b"postgres-drop") == 1
    assert b"fixture-payload" not in summary
    assert b"private" not in summary


def test_progress_retains_only_recent_bounded_phases_on_interrupt(
    tmp_path: Path,
) -> None:
    output = tmp_path / "child-1.progress"
    tracker = Progress()

    def interrupt() -> None:
        with tracker.track(output):
            tracker.mark("test", "private-module::test_example[sensitive]")
            for _ in range(12):
                tracker.mark("evaluation-step")
            tracker.mark("postgres-drop")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        interrupt()
    tracker.mark("cleanup")

    lines = last_phases(output)
    assert len(lines) == 6
    assert lines[0].endswith(" test")
    assert all(line.endswith(" evaluation-step") for line in lines[1:-1])
    assert lines[-1].endswith(" postgres-drop")
    assert len({line.split()[1] for line in lines}) == 1
    assert "sensitive" not in output.read_text()
    assert output.stat().st_size <= 512


def test_progress_replaces_test_start_and_resets_between_processes(
    tmp_path: Path,
) -> None:
    first = tmp_path / "child-1.progress"
    second = tmp_path / "child-2.progress"
    tracker = Progress()

    with tracker.track(first):
        tracker.mark("test", "previous")
        tracker.mark("cleanup")
        tracker.mark("test", "current")
        start = last_phases(first)[-1]
        tracker.mark("postgres-create")
        tracker.mark("database-ready")
        tracker.mark("claim")
        tracker.mark("execute")
        tracker.mark("report")
        tracker.mark("database-close")
        observed = last_phases(first)
    with tracker.track(second):
        pass

    assert observed[0] == start
    assert start.endswith(" test")
    assert [line.split()[-1] for line in observed[1:]] == [
        "database-ready",
        "claim",
        "execute",
        "report",
        "database-close",
    ]
    assert [line.split()[-1] for line in last_phases(second)] == ["startup", "finished"]


def test_progress_is_diagnostic_only_and_reports_missing_xml(tmp_path: Path) -> None:
    for name in CHILD_NAMES:
        (tmp_path / f"{name}.exit").write_text("0\n")
        (tmp_path / f"{name}.xml").write_text("present")
    (tmp_path / "child-1.progress").write_bytes(b"x" * 513)

    passed = failure_summary(tmp_path)
    (tmp_path / "child-1.exit").write_text("1\n")
    (tmp_path / "child-2.exit").write_text("130\n")
    (tmp_path / "child-2.xml").write_bytes(b"")
    (tmp_path / "child-3.xml").unlink()
    failed = failure_summary(tmp_path)

    assert passed == ""
    assert "- child-1 — pytest failure, report file present" in failed
    assert "- child-2 — interrupted, missing test report" in failed
    assert "- child-3 — exit status 0, missing test report" in failed
    assert "xxx" not in failed
    assert "private" not in failed


def test_missing_exit_status_distinguishes_finished_siblings(tmp_path: Path) -> None:
    (tmp_path / "child-1.progress").write_text("1799ms 0123456789abcdef test\n")
    for child in ("child-2", "child-3"):
        (tmp_path / f"{child}.xml").write_text("private report content")
        (tmp_path / f"{child}.progress").write_text(
            "222284ms 0123456789abcdef finished\n"
        )

    summary = failure_summary(tmp_path)

    assert "- child-1 — no exit status recorded, missing test report" in summary
    for child in ("child-2", "child-3"):
        assert f"- {child} — no exit status recorded, report file present" in summary
    assert summary.count("finished") == 2
    assert "passed" not in summary
    assert "private" not in summary


@pytest.mark.parametrize("invalid", [None, "missing", "empty", "symlink"])
def test_ordinary_shell_requires_all_regular_nonempty_evidence(
    tmp_path: Path, invalid: str | None
) -> None:
    evidence = shard_evidence(CHILD_NAMES)
    for name in evidence:
        (tmp_path / name).write_text("complete")
    target = tmp_path / evidence[-1]
    if invalid == "missing":
        target.unlink()
    elif invalid == "empty":
        target.write_text("")
    elif invalid == "symlink":
        target.unlink()
        target.symlink_to(tmp_path / "inventory.json")
    assignment = " ".join(evidence)

    result = subprocess.run(
        sourced(COHORT_SCRIPT, f"evidence=({assignment})\nrequire_group_evidence\n"),
        env={**os.environ, "KORA_ORDINARY_OUTPUT": str(tmp_path)},
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert (result.returncode == 0) is (invalid is None)
