import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast

import pytest
from ruamel.yaml import YAML

from scripts.ci.acquire import (
    ARTIFACTS,
    ATTEMPTS,
    BROWSER_CHROMIUM_RESERVE_SECONDS,
    BUDGET_LEDGER,
    COMMAND_RESERVE_SECONDS,
    FETCH_RESERVE_SECONDS,
    JOB_BUDGET_SECONDS,
    MAX_BROWSER_PACKAGE_SECONDS,
    MAX_COMMAND_SECONDS,
    RETRY_SPACING_SECONDS,
    AcquisitionError,
    Artifact,
    Transport,
    bounded,
    fetch,
    main,
    opened_budget,
    pause_for_browser_package_retry,
    record_acquisition,
    run_bounded,
    run_browser_package_attempts,
    well_formed,
)
from scripts.ci.browser_system_packages import (
    CLEANUP_LIMITS,
    PROOF_SECONDS,
    RETURN_SECONDS,
    START_SECONDS,
    STOP_PHASE_SECONDS,
    STOP_SECONDS,
    WORK_SECONDS,
    AttemptWindow,
    BrowserPackagesRefused,
    package_attempt,
)
from scripts.ci.browser_ubuntu_apt import (
    AptRefused,
    admit_signer,
    apt_operation,
    playwright_outcome,
)
from scripts.ci.pi_sdk_manifest import write_manifest
from tests.support.https_fixture import (
    Authority,
    Body,
    Drop,
    HttpsServer,
    Redirect,
    Reply,
    Stall,
    create_authority,
    https_server,
)
from tests.support.workflows import (
    Workflows,
    action_name,
    job_of,
    jobs_of,
    repository_workflows,
    step_list,
    table,
)

CONTENT = b"pinned fixture archive bytes"
PLANTED_CREDENTIAL = "kora-fixture-credential-value"
NAME = "fixture"
ROOT = Path(__file__).resolve().parents[2]
COMMAND_LIMIT = re.compile(r'acquire\.py"? run (\d+) --')
BROWSER_SYSTEM_PACKAGES = "python3 -m scripts.ci.acquire browser-system-packages 165"
BROWSER_OWNERSHIP_WITNESS = (
    "python3 -m tests.architecture.browser_system_packages_witness"
)
PNPM_SETUP = "scripts/ci/setup_scaffold_pnpm.sh"
PI_SDK_SETUP = "scripts/ci/setup_pi_sdk_witness.sh"
PI_SDK_BRIDGE = ROOT / "src/kora/plugins/harness/pi/bridge"
FETCHING_SCRIPTS = {
    PNPM_SETUP: ("pnpm-",),
    PI_SDK_SETUP: ("node-", "pnpm-"),
    "scripts/ci/setup_scaffold_node.sh": ("node-",),
    "scripts/ci/setup_uv_cache.sh": ("uv-", "cpython-"),
    "scripts/ci/check_links.sh": ("lychee-",),
}
COMMAND_SCRIPTS = {
    PI_SDK_SETUP: PI_SDK_SETUP,
    "scripts/ci/apt_install.sh": "scripts/ci/apt_install.sh",
    "prepare-local-runtime-fixtures.sh prepare": "scripts/ci/apt_install.sh",
}
VERIFIED_SETUPS = {
    "astral-sh/setup-uv": "scripts/ci/setup_uv_cache.sh",
    "actions/setup-node": "scripts/ci/setup_scaffold_node.sh",
}
PRIVILEGED_ACQUISITIONS = (
    "prepare-local-runtime-fixtures.sh prepare",
    "apt_install.sh",
)
BUDGET_PRESERVING_SUDO = "sudo --preserve-env=RUNNER_TEMP "
NFS_JOB_ENV = "GITHUB_RUN_ID,GITHUB_RUN_ATTEMPT,KORA_RUNNER_UBUNTU_APT_NONCE"
NFS_PREPARATION_SUDO = f"sudo --preserve-env=RUNNER_TEMP,{NFS_JOB_ENV} "
PLANNED_LANE_JOBS = frozenset(
    {
        "ci.yml:scaffold-plan",
        "ci.yml:scaffold-tests",
        "ci.yml:scaffold-tests-macos",
        "ci.yml:scaffold-tests-macos-general",
    }
)
STATIC_CHECK_JOBS = frozenset(
    {
        "ci.yml:scaffold-tests",
        "ci.yml:scaffold-tests-macos",
        "ci.yml:scaffold-tests-macos-general",
    }
)
STATIC_CHECK_STEP = "static_checks"
STATIC_CHECK_EXCLUSION = "${{ matrix.lane != 'static-checks' }}"
OFFLINE_DISTRIBUTION_COMMAND = (
    "KORA_BUILD_OFFLINE=1 uv build --offline \\",
    '  --python "$PWD/.venv/bin/python" \\',
    '  --build-constraints "$KORA_BUILD_CONSTRAINT_DIR/constraints.txt" \\',
    "  --require-hashes --clear",
)
DEADLINE_MARGIN_SECONDS = 120.0
INVOCATION_ALLOWANCE_SECONDS = 5.0
STOP_DEADLINE_SECONDS = 10.0
LEADER = """import os
import signal
import subprocess
import sys

signal.signal(signal.SIGTERM, signal.SIG_IGN)
follower = subprocess.Popen(
    [
        sys.executable,
        "-c",
        "import signal\\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
        "signal.pause()\\n",
    ]
)
with open(sys.argv[1], "w") as record:
    record.write(f"{os.getpid()} {follower.pid}\\n")
signal.pause()
"""


@dataclass
class RecordedPauses:
    seconds: list[float] = field(default_factory=list[float])

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)


@dataclass(frozen=True)
class Outcome:
    code: int
    output: str
    errors: str


@pytest.fixture
def authority(tmp_path: Path) -> Authority:
    directory = tmp_path / "authority"
    directory.mkdir()
    return create_authority(directory)


def artifact_for(
    origin: HttpsServer,
    content: bytes = CONTENT,
    redirect_host: str | None = None,
    attempt_seconds: float = 10.0,
) -> Artifact:
    return Artifact(
        origin.url("/release/archive.tar.gz"),
        "nested/archive.tar.gz",
        len(content),
        hashlib.sha256(content).hexdigest(),
        redirect_host,
        attempt_seconds,
    )


def acquire(
    store: Path, artifact: Artifact, authority: Authority, pauses: RecordedPauses
) -> Outcome:
    output, errors = io.StringIO(), io.StringIO()
    code = asyncio.run(
        main(
            ("fetch", str(store), NAME),
            {NAME: artifact},
            authority.bundle,
            pauses,
            output,
            errors,
            store.parent / BUDGET_LEDGER,
        )
    )
    return Outcome(code, output.getvalue(), errors.getvalue())


def curl() -> str:
    found = shutil.which("curl")
    assert found is not None
    return found


@pytest.mark.parametrize(
    "served",
    [
        CONTENT[:-1] + b"!",
        CONTENT[:-1],
        CONTENT + b"!",
    ],
    ids=["digest", "short", "oversized"],
)
def test_digest_or_size_mismatch_fails_after_one_attempt(
    tmp_path: Path, authority: Authority, served: bytes
) -> None:
    pauses = RecordedPauses()

    with https_server(authority, [Body(200, served)]) as origin:
        outcome = acquire(tmp_path / "store", artifact_for(origin), authority, pauses)

    assert outcome.code == 1
    assert f"Acquisition of {NAME} refused" in outcome.errors
    assert "not retried" in outcome.errors
    assert len(origin.requests) == 1
    assert pauses.seconds == []
    assert list((tmp_path / "store" / "nested").iterdir()) == []


@pytest.mark.parametrize("failure", [Body(503, b"busy"), Drop()], ids=["503", "drop"])
def test_transient_failure_then_success_is_accepted(
    tmp_path: Path, authority: Authority, failure: Reply
) -> None:
    pauses = RecordedPauses()

    with https_server(authority, [failure, Body(200, CONTENT)]) as origin:
        outcome = acquire(tmp_path / "store", artifact_for(origin), authority, pauses)

    destination = tmp_path / "store" / "nested" / "archive.tar.gz"
    assert outcome.code == 0
    assert outcome.output == f"{destination}\n"
    assert destination.read_bytes() == CONTENT
    assert len(origin.requests) == 2
    assert pauses.seconds == [RETRY_SPACING_SECONDS]
    assert "Acquisition attempt 1 of 3 for fixture failed" in outcome.errors


def test_exhausted_attempts_fail_with_a_clear_message(
    tmp_path: Path, authority: Authority
) -> None:
    pauses = RecordedPauses()

    with https_server(authority, [Body(502, b"gateway")]) as origin:
        outcome = acquire(tmp_path / "store", artifact_for(origin), authority, pauses)

    assert outcome.code == 1
    assert outcome.output == ""
    assert outcome.errors.count("failed: HTTP status 502.") == ATTEMPTS
    assert outcome.errors.endswith(
        f"Acquisition of {NAME} failed after {ATTEMPTS} attempts.\n"
    )
    assert len(origin.requests) == ATTEMPTS
    assert pauses.seconds == [RETRY_SPACING_SECONDS] * (ATTEMPTS - 1)
    assert not (tmp_path / "store" / "nested" / "archive.tar.gz").exists()


def test_attempt_time_limit_is_enforced(tmp_path: Path, authority: Authority) -> None:
    pauses = RecordedPauses()
    started = time.monotonic()

    with https_server(authority, [Stall(len(CONTENT))]) as origin:
        outcome = acquire(
            tmp_path / "store",
            artifact_for(origin, attempt_seconds=1.0),
            authority,
            pauses,
        )
        elapsed = time.monotonic() - started

    assert outcome.code == 1
    assert outcome.errors.count("time limit reached") == ATTEMPTS
    assert len(origin.requests) == ATTEMPTS
    assert elapsed < 20.0


@pytest.mark.parametrize(
    "location",
    [
        "https://{foreign}/asset",
        "https://localhost:{port}/asset",
        "http://{asset}/asset",
        "https://user@{asset}/asset",
        "https://{asset}/asset#fragment",
        "https://127.0.0.1.example:{port}/asset",
        "https://{asset}/" + "a" * 8192,
    ],
    ids=["foreign", "alias", "http", "userinfo", "fragment", "suffix", "overlong"],
)
def test_redirect_to_a_foreign_host_is_refused(
    tmp_path: Path, authority: Authority, location: str
) -> None:
    pauses = RecordedPauses()

    with (
        https_server(authority, [Body(200, CONTENT)]) as asset,
        https_server(authority, [Body(200, CONTENT)]) as foreign,
    ):
        target = location.format(
            asset=asset.netloc,
            foreign=foreign.netloc,
            port=asset.netloc.rpartition(":")[2],
        )
        with https_server(authority, [Redirect(target)]) as origin:
            outcome = acquire(
                tmp_path / "store",
                artifact_for(origin, redirect_host=asset.netloc),
                authority,
                pauses,
            )

    assert outcome.code == 1
    assert "the redirect leaves the admitted asset host; not retried" in outcome.errors
    assert target not in outcome.errors
    assert len(origin.requests) == 1
    assert asset.requests == []
    assert foreign.requests == []
    assert pauses.seconds == []


def test_redirect_without_an_admitted_host_is_refused(
    tmp_path: Path, authority: Authority
) -> None:
    pauses = RecordedPauses()

    with (
        https_server(authority, [Body(200, CONTENT)]) as asset,
        https_server(authority, [Redirect(asset.url("/asset"))]) as origin,
    ):
        outcome = acquire(tmp_path / "store", artifact_for(origin), authority, pauses)

    assert outcome.code == 1
    assert "without an admitted asset host; not retried" in outcome.errors
    assert asset.requests == []


def test_credentials_are_never_forwarded(tmp_path: Path, authority: Authority) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".curlrc").write_text(
        f'header = "Authorization: Bearer {PLANTED_CREDENTIAL}"\n'
    )
    (home / ".netrc").write_text(
        f"machine 127.0.0.1 login kora password {PLANTED_CREDENTIAL}\n"
    )
    store = tmp_path / "store"

    with https_server(authority, [Body(200, CONTENT)]) as asset:
        with https_server(
            authority, [Redirect(asset.url("/signed?signature=1"))]
        ) as origin:
            path = asyncio.run(
                fetch(
                    store,
                    NAME,
                    artifact_for(origin, redirect_host=asset.netloc),
                    Transport(curl(), home, authority.bundle),
                    RecordedPauses(),
                    io.StringIO(),
                    opened_budget(tmp_path / BUDGET_LEDGER),
                )
            )

    requests = [*origin.requests, *asset.requests]
    assert path.read_bytes() == CONTENT
    assert [request.path for request in requests] == [
        "/release/archive.tar.gz",
        "/signed?signature=1",
    ]
    assert not any(request.authorization for request in requests)
    assert not any(PLANTED_CREDENTIAL in request.text for request in requests)


@pytest.mark.parametrize("restored", ["altered", "symlink", "linked_directory"])
def test_restored_content_is_verified_before_use(
    tmp_path: Path, authority: Authority, restored: str
) -> None:
    store = tmp_path / "store"
    genuine = tmp_path / "genuine"
    (genuine / "nested").mkdir(parents=True)
    (genuine / "nested" / "archive.tar.gz").write_bytes(CONTENT)
    store.mkdir()
    if restored == "linked_directory":
        (store / "nested").symlink_to(genuine / "nested", target_is_directory=True)
    else:
        (store / "nested").mkdir()
        destination = store / "nested" / "archive.tar.gz"
        if restored == "symlink":
            destination.symlink_to(genuine / "nested" / "archive.tar.gz")
        else:
            destination.write_bytes(CONTENT[:-1] + b"!")
    pauses = RecordedPauses()

    with https_server(authority, [Body(200, CONTENT)]) as origin:
        outcome = acquire(store, artifact_for(origin), authority, pauses)

    assert outcome.code == 1
    assert origin.requests == []
    assert outcome.output == ""
    assert outcome.errors.startswith(
        "Restored fixture failed"
        if restored != "linked_directory"
        else "The acquisition"
    )


def test_verified_restored_content_needs_no_request(
    tmp_path: Path, authority: Authority
) -> None:
    destination = tmp_path / "store" / "nested" / "archive.tar.gz"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(CONTENT)

    with https_server(authority, [Body(500, b"unused")]) as origin:
        outcome = acquire(
            tmp_path / "store", artifact_for(origin), authority, RecordedPauses()
        )

    assert outcome.code == 0
    assert outcome.output == f"{destination}\n"
    assert origin.requests == []


def test_pinned_artifacts_name_exact_sources_and_hosts() -> None:
    hosts = {artifact.redirect_host for artifact in ARTIFACTS.values()}
    paths = [artifact.path for artifact in ARTIFACTS.values()]

    assert hosts == {None, "release-assets.githubusercontent.com"}
    assert len(set(paths)) == len(paths)
    assert all(artifact.url.startswith("https://") for artifact in ARTIFACTS.values())
    assert all(len(artifact.sha256) == 64 for artifact in ARTIFACTS.values())
    assert all(
        artifact.attempt_seconds + FETCH_RESERVE_SECONDS < JOB_BUDGET_SECONDS
        for artifact in ARTIFACTS.values()
    )
    assert MAX_COMMAND_SECONDS + COMMAND_RESERVE_SECONDS < JOB_BUDGET_SECONDS


def test_linux_scaffold_pnpm_acquisition_matches_the_project_pin() -> None:
    package = table(json.loads((ROOT / "web/package.json").read_text()))
    version = str(table(package["engines"])["pnpm"])
    artifact = ARTIFACTS[f"pnpm-{version}-linux-x64"]

    assert package["packageManager"] == f"pnpm@{version}"
    assert f"version={version}\n" in (ROOT / PNPM_SETUP).read_text()
    assert artifact == Artifact(
        f"https://github.com/pnpm/pnpm/releases/download/v{version}/pnpm-linux-x64.tar.gz",
        "pnpm-linux-x64.tar.gz",
        24_713_030,
        "3910c3852136bed5bc1511b9137a45fd4357ed6b3970d9d08893641e9005867e",
        "release-assets.githubusercontent.com",
        30.0,
    )


class PnpmLockLoader(Protocol):
    def load_all(self, stream: Path) -> Iterator[object]: ...


def test_pi_sdk_lock_admits_only_hash_pinned_registry_packages() -> None:
    lock = list(
        cast(PnpmLockLoader, YAML(typ="safe")).load_all(
            PI_SDK_BRIDGE / "pnpm-lock.yaml"
        )
    )
    package = table(json.loads((PI_SDK_BRIDGE / "package.json").read_text()))

    resolutions = [
        table(table(entry)["resolution"])
        for document in lock
        for entry in table(table(document)["packages"]).values()
    ]

    assert resolutions
    assert all(set(resolution) == {"integrity"} for resolution in resolutions)
    assert all(
        re.fullmatch(r"sha512-[a-zA-Z0-9+/]{86}==", str(resolution["integrity"]))
        for resolution in resolutions
    )
    assert package["private"] is True
    assert package["packageManager"] == "pnpm@12.14.0"
    assert package["engines"] == {"node": "24.22.0", "pnpm": "12.14.0"}
    assert package["dependencies"] == {
        "@earendil-works/pi-ai": "1.6.1",
        "@earendil-works/pi-coding-agent": "1.6.1",
    }
    assert table(package["devDependencies"])["typescript"] == "6.0.3"
    assert "scripts" not in package


def test_pi_sdk_bridge_compiles_without_emitting_failed_source() -> None:
    bridge = table(json.loads((PI_SDK_BRIDGE / "tsconfig.json").read_text()))

    compiler = table(bridge["compilerOptions"])

    assert compiler["strict"] is True
    assert compiler["noEmitOnError"] is True
    assert compiler["outDir"] == "dist"
    assert bridge["files"] == ["bridge.ts"]


def test_pi_sdk_installs_share_private_pnpm_arguments() -> None:
    setup = (ROOT / PI_SDK_SETUP).read_text()

    install = re.search(r"(?ms)^install=\((.*?)\)\n", setup)

    assert install is not None
    arguments = install.group(1).split()
    assert arguments[:2] == ["RAYON_NUM_THREADS=1", '"$build/pnpm"']
    assert "--ignore-workspace" in arguments
    assert setup.count("RAYON_NUM_THREADS=") == 1
    assert setup.count('"${install[@]}"') == 2


def test_pi_sdk_manifest_records_exact_installed_file_bytes(tmp_path: Path) -> None:
    folder = tmp_path / "installed/bridge"
    folder.mkdir(parents=True)
    (folder / "entry.js").write_bytes(CONTENT)

    write_manifest(tmp_path)

    assert json.loads((tmp_path / "manifest.json").read_bytes()) == [
        {"path": "bridge", "kind": "directory"},
        {
            "path": "bridge/entry.js",
            "kind": "file",
            "size": len(CONTENT),
            "sha256": hashlib.sha256(CONTENT).hexdigest(),
        },
    ]


@pytest.mark.parametrize(
    ("mode", "entry_mode"), [(0o770, "0o40770"), (0o707, "0o40707")]
)
def test_pi_sdk_manifest_refuses_externally_writable_entries(
    tmp_path: Path, mode: int, entry_mode: str
) -> None:
    folder = tmp_path / "installed/private-entry"
    folder.mkdir(parents=True)
    folder.chmod(mode)

    message = re.escape(f"Pi SDK installation entry refused ({entry_mode})")
    with pytest.raises(ValueError, match=rf"\A{message}\Z"):
        write_manifest(tmp_path)

    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.parametrize("hardlink", [False, True])
def test_pi_sdk_manifest_refuses_aliased_dependency_bytes(
    tmp_path: Path, hardlink: bool
) -> None:
    staged = tmp_path / "installed"
    staged.mkdir()
    external = tmp_path / "dependency.js"
    external.write_bytes(CONTENT)
    alias = staged / "dependency.js"
    if hardlink:
        alias.hardlink_to(external)
    else:
        alias.symlink_to(external)

    with pytest.raises(ValueError, match="Pi SDK installation"):
        write_manifest(tmp_path)

    assert not (tmp_path / "manifest.json").exists()


def run_scaffold_pnpm(
    runner_temp: Path, phase: str, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", PNPM_SETUP, phase],
        cwd=ROOT,
        env={
            **os.environ,
            "RUNNER_TEMP": str(runner_temp),
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
            **environment,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def test_corrupt_scaffold_pnpm_archive_refuses_before_publishing(
    tmp_path: Path,
) -> None:
    runner_temp = tmp_path.resolve()
    cache = runner_temp / "kora-acquisitions"
    cache.mkdir()
    (cache / "pnpm-linux-x64.tar.gz").write_bytes(CONTENT)
    github_env, github_path = runner_temp / "env", runner_temp / "path"
    github_env.touch()
    github_path.touch()

    result = run_scaffold_pnpm(
        runner_temp,
        "prepare",
        {"GITHUB_ENV": str(github_env), "GITHUB_PATH": str(github_path)},
    )

    assert result.returncode == 1
    assert "failed size or SHA-256 verification" in result.stderr
    assert github_env.read_bytes() == github_path.read_bytes() == b""
    assert not tuple(runner_temp.glob("kora-pnpm*"))


PNPM_KEY = "node-cache-Linux-x64-pnpm-" + "a" * 64


@pytest.mark.parametrize(
    ("outcome", "hit", "primary", "matched", "contents", "classification"),
    [
        ("success", "true", PNPM_KEY, PNPM_KEY, "populated", "exact hit"),
        ("success", "false", PNPM_KEY, "", "empty", "cold miss"),
        ("success", "", "", "", "empty", "cache unavailable"),
        ("success", "false", PNPM_KEY, "", "missing", "cold miss"),
        ("success", "", "", "", "missing", "cache unavailable"),
        ("success", "false", PNPM_KEY, "", "opaque", None),
        ("success", "", "", "", "opaque", None),
        ("failure", "", "", "", "empty", None),
        ("success", "true", PNPM_KEY, "", "populated", None),
        ("success", "true", PNPM_KEY, f"{PNPM_KEY}-other", "populated", None),
        ("success", "false", PNPM_KEY, PNPM_KEY, "empty", None),
        ("success", "false", PNPM_KEY, "", "populated", None),
        ("success", "false", "", "", "empty", None),
        ("success", "", "", "", "populated", None),
        ("success", "", PNPM_KEY, "", "empty", None),
        ("success", "true", "malformed", "malformed", "populated", None),
        ("success", "maybe", PNPM_KEY, "", "empty", None),
    ],
)
def test_scaffold_pnpm_cache_requires_exact_hit_or_an_empty_store(
    tmp_path: Path,
    outcome: str,
    hit: str,
    primary: str,
    matched: str,
    contents: str,
    classification: str | None,
) -> None:
    runner_temp = tmp_path.resolve()
    store = runner_temp / "kora-pnpm-store"
    versioned_store = store / "v11"
    store.mkdir()
    if contents != "missing":
        versioned_store.mkdir()
    if contents in {"populated", "opaque"}:
        (versioned_store / ".partial-cache-content").touch()
    if contents == "opaque":
        versioned_store.chmod(0)

    try:
        result = run_scaffold_pnpm(
            runner_temp,
            "check-cache",
            {
                "PNPM_CONFIG_STORE_DIR": str(store),
                "KORA_SCAFFOLD_PNPM_STORE": str(versioned_store),
                "KORA_PNPM_CACHE_OUTCOME": outcome,
                "KORA_PNPM_CACHE_HIT": hit,
                "KORA_PNPM_CACHE_PRIMARY": primary,
                "KORA_PNPM_CACHE_MATCHED": matched,
            },
        )
    finally:
        if contents == "opaque":
            versioned_store.chmod(0o700)

    assert result.returncode == (1 if classification is None else 0)
    assert result.stdout == (
        "" if classification is None else f"Scaffold pnpm store: {classification}\n"
    )


def test_job_budget_caps_attempts_across_invocations(
    tmp_path: Path, authority: Authority
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    ledger.write_text(f"{JOB_BUDGET_SECONDS - FETCH_RESERVE_SECONDS - 2}\n")
    pauses = RecordedPauses()
    started = time.monotonic()

    with https_server(authority, [Stall(len(CONTENT))]) as origin:
        outcome = acquire(
            tmp_path / "store",
            artifact_for(origin, attempt_seconds=30.0),
            authority,
            pauses,
        )
        elapsed = time.monotonic() - started

    spent = float(ledger.read_text())
    assert outcome.code == 1
    assert outcome.errors.endswith(
        f"The job acquisition budget of {JOB_BUDGET_SECONDS:g} s is exhausted; "
        f"{NAME} was not acquired.\n"
    )
    assert len(origin.requests) == 1
    assert pauses.seconds == []
    assert elapsed < 15.0
    assert JOB_BUDGET_SECONDS - FETCH_RESERVE_SECONDS <= spent <= JOB_BUDGET_SECONDS


@pytest.mark.parametrize(
    ("ledger_text", "message"),
    [
        (f"{JOB_BUDGET_SECONDS}\n", "acquisition budget of 240 s is exhausted"),
        ("not a duration\n", "is invalid"),
        ("-1\n", "is invalid"),
    ],
    ids=["exhausted", "invalid", "negative"],
)
@pytest.mark.parametrize("mode", ["fetch", "run"])
def test_spent_or_invalid_budget_refuses_before_any_acquisition(
    tmp_path: Path, authority: Authority, ledger_text: str, message: str, mode: str
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    ledger.write_text(ledger_text)
    marker = tmp_path / "ran"
    command = (
        "run",
        "10",
        "--",
        sys.executable,
        "-c",
        "import pathlib, sys\npathlib.Path(sys.argv[1]).touch()\n",
        str(marker),
    )
    errors = io.StringIO()

    with https_server(authority, [Body(200, CONTENT)]) as origin:
        code = asyncio.run(
            main(
                ("fetch", str(tmp_path / "store"), NAME)
                if mode == "fetch"
                else command,
                {NAME: artifact_for(origin)},
                authority.bundle,
                RecordedPauses(),
                io.StringIO(),
                errors,
                ledger,
            )
        )

    assert code == 1
    assert message in errors.getvalue()
    assert origin.requests == []
    assert not marker.exists()


def test_missing_job_directory_is_refused() -> None:
    errors = io.StringIO()

    code = asyncio.run(
        main(
            ("run", "10", "--", "true"),
            ARTIFACTS,
            None,
            RecordedPauses(),
            io.StringIO(),
            errors,
            None,
        )
    )

    assert code == 1
    assert errors.getvalue().startswith("RUNNER_TEMP must name")


def worst_case(limit: float, reserve: float) -> float:
    return ATTEMPTS * (limit + reserve) + (ATTEMPTS - 1) * RETRY_SPACING_SECONDS


def command_worst_cases(text: str) -> list[float]:
    return [
        worst_case(float(limit), COMMAND_RESERVE_SECONDS)
        for limit in COMMAND_LIMIT.findall(text)
    ]


def fetch_worst_case(prefix: str) -> float:
    return max(
        worst_case(artifact.attempt_seconds, FETCH_RESERVE_SECONDS)
        for name, artifact in ARTIFACTS.items()
        if name.startswith(prefix)
    )


def step_worst_cases(run: str) -> list[float]:
    cases = command_worst_cases(run)
    if BROWSER_SYSTEM_PACKAGES in run:
        cases.append(worst_case(MAX_BROWSER_PACKAGE_SECONDS, COMMAND_RESERVE_SECONDS))
    for script, prefixes in FETCHING_SCRIPTS.items():
        invocation = f"{script} prepare" if script == PNPM_SETUP else script
        if invocation in run:
            cases.extend(fetch_worst_case(prefix) for prefix in prefixes)
    for marker, script in COMMAND_SCRIPTS.items():
        if marker in run:
            cases.extend(command_worst_cases((ROOT / script).read_text()))
    return cases


def test_every_acquiring_script_is_accounted_for() -> None:
    scripts = sorted((ROOT / "scripts/ci").glob("*.sh"))

    acquiring = {
        str(path.relative_to(ROOT))
        for path in scripts
        if "acquire.py" in path.read_text()
    }
    installing = {
        str(path.relative_to(ROOT))
        for path in scripts
        if "apt_install.sh" in path.read_text()
    }

    assert acquiring == {*FETCHING_SCRIPTS, "scripts/ci/apt_install.sh"}
    assert installing == {"scripts/ci/prepare-local-runtime-fixtures.sh"}


def test_nfs_acquisition_uses_one_runner_ubuntu_scope() -> None:
    mode = "--runner-ubuntu-apt"
    fixture = "scripts/ci/prepare-local-runtime-fixtures.sh"
    prepare = f"{BUDGET_PRESERVING_SUDO}{fixture} prepare"
    workflows = repository_workflows()
    fixture_script = (ROOT / fixture).read_text()
    apt_script = (ROOT / "scripts/ci/apt_install.sh").read_text()
    scoped_helper = (ROOT / "scripts/ci/ubuntu_nfs_apt.py").read_text()
    linux_steps = step_list(job_of(workflows, "ci.yml", "scaffold-tests"))

    opted_in = [
        (location, step.get("id"), str(step["run"]).splitlines())
        for location, job in jobs_of(workflows)
        for step in step_list(job)
        if mode in str(step.get("run", ""))
    ]
    default_preparations = [
        (location, step.get("id"))
        for location, job in jobs_of(workflows)
        for step in step_list(job)
        if prepare in str(step.get("run", "")).splitlines()
    ]
    mermaid = step_list(job_of(workflows, "ci.yml", "mermaid"))
    teardown = next(
        str(step["run"]) for step in linux_steps if step.get("id") == "teardown"
    )

    assert len(opted_in) == 1
    location, step_id, lines = opted_in[0]
    assert (location, step_id) == ("ci.yml:scaffold-tests", "preparation")
    assert f"{NFS_PREPARATION_SUDO}{fixture} prepare {mode}" in lines
    assert set(default_preparations) == {
        ("ci.yml:scaffold-tests-macos", "preparation"),
        ("ci.yml:scaffold-tests-macos-general", "preparation"),
    }
    assert any(
        step.get("run")
        == f"{BUDGET_PRESERVING_SUDO}bash scripts/ci/apt_install.sh ripgrep"
        for step in mermaid
    )
    assert 'prepare:Linux) prepare_common; prepare_linux "$@" ;;' in fixture_script
    assert 'apt_install.sh" "$@" nfs-kernel-server' in fixture_script
    assert "if [[ ${1:-} == --runner-ubuntu-apt ]]; then" in apt_script
    assert "target=(--scoped-nfs)" in apt_script
    assert 'acquire.py" run 90 --' in apt_script
    assert 'ubuntu_nfs_apt.py" "${target[@]}"' in apt_script
    assert 'f"Dir::Etc::sourcelist={source}"' in scoped_helper
    assert '"Dir::Etc::sourceparts=/dev/null"' in scoped_helper
    assert 'update_options = ("--no-list-cleanup",)' in scoped_helper
    assert '"/usr/bin/apt-get", *APT_OPTIONS, *scope, *update_options' in scoped_helper
    assert "sudo --preserve-env=" + NFS_JOB_ENV in teardown
    assert "--cleanup-nfs || status=1" in teardown
    assert f"sudo {fixture} teardown || status=1" in teardown
    assert 'exit "$status"' in teardown


def test_every_job_acquisition_worst_case_fits_its_deadline() -> None:
    jobs = [
        (
            location,
            job,
            [
                case
                for step in step_list(job)
                for case in step_worst_cases(str(step.get("run", "")))
            ],
        )
        for location, job in jobs_of(repository_workflows())
    ]

    acquiring = [(location, job, cases) for location, job, cases in jobs if cases]
    exceeding = [
        (location, sum(cases))
        for location, job, cases in acquiring
        if min(sum(cases), JOB_BUDGET_SECONDS)
        + len(cases) * INVOCATION_ALLOWANCE_SECONDS
        > float(str(job["timeout-minutes"])) * 60 - DEADLINE_MARGIN_SECONDS
    ]
    assert len(acquiring) >= 10
    assert PLANNED_LANE_JOBS <= {location for location, _, _ in acquiring}
    assert exceeding == []


def assert_root_command_is_bounded(command: str, limit: int) -> None:
    assert "--with-deps" not in command
    for sudo in re.finditer(r"\bsudo\b", command):
        timeout = re.match(
            r'sudo env "PATH=\$PATH" timeout --kill-after=(\d+) (\d+) ',
            command[sudo.start() :],
        )
        assert timeout is not None, command
        grace, seconds = (int(value) for value in timeout.groups())
        assert seconds + grace < limit, command


def step_running(steps: list[dict[str, object]], command: str) -> int:
    return next(
        index for index, step in enumerate(steps) if command in str(step.get("run", ""))
    )


def test_root_package_installation_is_bounded_inside_each_attempt() -> None:
    workflows = repository_workflows()

    commands = [
        (line[match.end() :], int(match[1]))
        for _, job in jobs_of(workflows)
        for step in step_list(job)
        for line in str(step.get("run", "")).replace("\\\n", " ").splitlines()
        for match in COMMAND_LIMIT.finditer(line)
    ]
    browser_steps = step_list(job_of(workflows, "ci.yml", "browser"))
    witness = step_running(browser_steps, BROWSER_OWNERSHIP_WITNESS)
    tools = step_running(browser_steps, "pnpm --dir web install --frozen-lockfile")
    system_packages = step_running(browser_steps, BROWSER_SYSTEM_PACKAGES)
    browser = step_running(browser_steps, "playwright install --only-shell chromium")
    build = [step.get("name") for step in browser_steps].index(
        "Check and build browser sources"
    )

    for command, limit in commands:
        assert_root_command_is_bounded(command, limit)
    assert tools < witness < system_packages < browser < build
    assert "/etc/apt" not in str(browser_steps[tools]["run"])
    assert browser_steps[witness]["if"] == browser_steps[system_packages]["if"]
    assert browser_steps[system_packages]["if"] == browser_steps[browser]["if"]
    for index in (witness, system_packages):
        assert table(browser_steps[index]["env"])["KORA_BROWSER_PNPM_BIN"] == (
            "${{ steps.browser_pnpm.outputs.bin_dest }}"
        )
    selected_pnpm = next(
        step for step in browser_steps if step.get("id") == "browser_pnpm"
    )
    assert action_of(selected_pnpm) == "pnpm/action-setup"
    assert (
        sum(
            "browser-system-packages" in str(step.get("run", ""))
            for _, job in jobs_of(workflows)
            for step in step_list(job)
        )
        == 1
    )
    assert START_SECONDS == 5.0
    assert WORK_SECONDS == 150.0
    assert STOP_PHASE_SECONDS == 5
    assert MAX_COMMAND_SECONDS == 120
    assert JOB_BUDGET_SECONDS == 240.0
    assert BROWSER_CHROMIUM_RESERVE_SECONDS == 60.0
    assert browser_steps[system_packages]["run"] == BROWSER_SYSTEM_PACKAGES
    assert well_formed(("browser-system-packages", "165"))
    assert job_of(workflows, "ci.yml", "browser")["timeout-minutes"] == 10
    assert MAX_BROWSER_PACKAGE_SECONDS == 165
    assert START_SECONDS + WORK_SECONDS + STOP_SECONDS == MAX_BROWSER_PACKAGE_SECONDS
    assert PROOF_SECONDS + RETURN_SECONDS == COMMAND_RESERVE_SECONDS
    assert MAX_BROWSER_PACKAGE_SECONDS + COMMAND_RESERVE_SECONDS == 175
    assert (
        MAX_BROWSER_PACKAGE_SECONDS
        + COMMAND_RESERVE_SECONDS
        + BROWSER_CHROMIUM_RESERVE_SECONDS
        <= JOB_BUDGET_SECONDS
    )


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (("update",), "update"),
        (("install", "-y", "--no-install-recommends", "libgbm1"), "install"),
        (
            ("install", "-y", "--no-install-recommends", "libnss3-tools", "xdg-utils"),
            "console",
        ),
    ],
)
def test_browser_apt_command_admission(
    arguments: tuple[str, ...], expected: str
) -> None:
    operation = apt_operation(arguments)

    assert operation == expected


@pytest.mark.parametrize(
    "arguments",
    [
        ("update", "-q"),
        ("install", "-y", "--no-install-recommends"),
        ("install", "-y", "--no-install-recommends", "libgbm1:amd64"),
        ("install", "-y", "--no-install-recommends", "./sample.deb"),
    ],
)
def test_browser_apt_command_refuses_unowned_arguments(
    arguments: tuple[str, ...],
) -> None:
    with pytest.raises(AptRefused, match="refused the APT command"):
        apt_operation(arguments)


def test_browser_apt_signer_rejects_other_bytes_of_the_pinned_size() -> None:
    same_size_bytes = bytes(3_607)

    with pytest.raises(AptRefused, match="does not match the approved pin"):
        admit_signer(same_size_bytes)


@pytest.mark.parametrize(
    ("status", "native_failure", "refusal", "expected"),
    [
        (0, False, False, 0),
        (1, True, False, 1),
        (1, False, False, 78),
        (1, True, True, 78),
        (0, True, False, 78),
        (0, False, True, 78),
        (100, True, False, 78),
    ],
)
def test_playwright_retry_requires_a_proven_native_apt_failure(
    status: int, native_failure: bool, refusal: bool, expected: int
) -> None:
    observed = playwright_outcome(
        status, native_failure=native_failure, refusal=refusal
    )

    assert observed == expected


def test_browser_stage_cleanup_fits_original_return_reserve() -> None:
    limits = CLEANUP_LIMITS
    assert limits.settle + limits.proof + limits.join <= RETURN_SECONDS
    deadline = time.monotonic() + RETURN_SECONDS

    window = AttemptWindow.for_cleanup(deadline)

    assert window.work == pytest.approx(limits.work, rel=0, abs=1e-6)
    assert window.join <= deadline
    assert window.prove == window.settled + limits.proof
    assert window.join == window.prove + limits.join
    with pytest.raises(BrowserPackagesRefused, match="Insufficient time"):
        AttemptWindow.for_cleanup(time.monotonic())


def test_browser_package_attempt_shortens_work_and_reserves_proof() -> None:
    minimum = START_SECONDS + STOP_SECONDS

    with pytest.raises(BrowserPackagesRefused, match="Insufficient time"):
        AttemptWindow.allocate(minimum)
    shortened = AttemptWindow.allocate(minimum + 1)

    assert shortened.work == pytest.approx(1, rel=0, abs=1e-6)
    assert shortened.settled - shortened.start - shortened.work == pytest.approx(
        STOP_SECONDS, rel=0, abs=1e-6
    )
    assert shortened.prove == shortened.settled + PROOF_SECONDS
    assert shortened.join == shortened.prove + RETURN_SECONDS


def test_browser_package_allowance_does_not_move_the_ledger_cutoff() -> None:
    cutoff = time.monotonic() + START_SECONDS + STOP_SECONDS + 1

    window = AttemptWindow.allocate(MAX_BROWSER_PACKAGE_SECONDS, cutoff)

    assert window.settled == cutoff
    assert window.prove == cutoff + PROOF_SECONDS
    assert window.join == window.prove + RETURN_SECONDS
    assert 0 < window.work <= 1


def test_browser_package_attempt_with_insufficient_budget_does_not_retry(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    reserve = COMMAND_RESERVE_SECONDS + BROWSER_CHROMIUM_RESERVE_SECONDS
    minimum = START_SECONDS + STOP_SECONDS + reserve
    ledger.write_text(str(JOB_BUDGET_SECONDS - minimum))
    budget = opened_budget(ledger)
    pauses = RecordedPauses()
    errors = io.StringIO()

    async def attempt(allowance: float, cutoff: float) -> str | None:
        return await package_attempt(("install",), allowance, cutoff)

    with pytest.raises(BrowserPackagesRefused, match="Insufficient time"):
        asyncio.run(
            run_browser_package_attempts(
                MAX_BROWSER_PACKAGE_SECONDS, pauses, errors, budget, attempt
            )
        )

    assert pauses.seconds == []
    assert errors.getvalue() == ""


@pytest.mark.parametrize(("previous_spend", "retry"), [(0.0, False), (35.0, True)])
def test_browser_package_attempts_share_the_chromium_reserve(
    tmp_path: Path, previous_spend: float, retry: bool
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    ledger.write_text(str(previous_spend))
    budget = opened_budget(ledger)
    latest_return = (
        budget.started
        + JOB_BUDGET_SECONDS
        - previous_spend
        - BROWSER_CHROMIUM_RESERVE_SECONDS
    )
    latest_settlement = latest_return - COMMAND_RESERVE_SECONDS
    attempts: list[tuple[AttemptWindow, float]] = []
    pauses = RecordedPauses()
    errors = io.StringIO()

    async def attempt(allowance: float, cutoff: float) -> str | None:
        attempts.append((AttemptWindow.allocate(allowance, cutoff), cutoff))
        return "owned fixture failure" if retry and len(attempts) == 1 else None

    asyncio.run(
        run_browser_package_attempts(
            MAX_BROWSER_PACKAGE_SECONDS, pauses, errors, budget, attempt
        )
    )

    assert len(attempts) == (2 if retry else 1)
    assert pauses.seconds == ([RETRY_SPACING_SECONDS] if retry else [])
    assert errors.getvalue().count("owned fixture failure") == int(retry)
    for window, cutoff in attempts:
        assert cutoff == latest_settlement
        assert window.work == pytest.approx(
            min(WORK_SECONDS, cutoff - window.start - STOP_SECONDS), rel=0, abs=1e-6
        )
        assert window.settled <= latest_settlement
        assert window.join <= latest_return


def test_browser_package_retry_pause_refuses_to_spend_chromium_reserve(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    reserve = COMMAND_RESERVE_SECONDS + BROWSER_CHROMIUM_RESERVE_SECONDS
    minimum_attempt = START_SECONDS + STOP_SECONDS
    settlement_time = minimum_attempt + RETRY_SPACING_SECONDS - 1
    ledger.write_text(str(JOB_BUDGET_SECONDS - reserve - settlement_time))
    budget = opened_budget(ledger)
    pauses = RecordedPauses()
    errors = io.StringIO()
    attempts: list[AttemptWindow] = []

    async def attempt(allowance: float, cutoff: float) -> str | None:
        attempts.append(AttemptWindow.allocate(allowance, cutoff))
        return "owned fixture failure"

    with pytest.raises(
        AcquisitionError, match=r"Insufficient time to retry browser system packages\."
    ):
        asyncio.run(
            run_browser_package_attempts(
                MAX_BROWSER_PACKAGE_SECONDS, pauses, errors, budget, attempt
            )
        )

    assert len(attempts) == 1
    assert 0 < attempts[0].work < RETRY_SPACING_SECONDS
    assert pauses.seconds == []
    assert errors.getvalue().count("owned fixture failure") == 1


def test_browser_package_retry_cancels_a_pause_that_overruns_its_deadline() -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        settled = asyncio.Event()
        never_released = asyncio.Event()

        async def pause(seconds: float) -> None:
            assert seconds == 0.01
            started.set()
            try:
                await never_released.wait()
            finally:
                settled.set()

        async def retry() -> None:
            cutoff = asyncio.get_running_loop().time() + 0.25
            await pause_for_browser_package_retry(pause, 0.01, cutoff)

        with pytest.raises(
            AcquisitionError,
            match=r"Insufficient time to retry browser system packages\.",
        ):
            await asyncio.wait_for(retry(), timeout=2.0)

        assert started.is_set()
        assert settled.is_set()

    asyncio.run(exercise())


def test_browser_package_success_records_spend_and_preserves_chromium_reserve(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    previous_spend = 150.0
    latest_spend = JOB_BUDGET_SECONDS - BROWSER_CHROMIUM_RESERVE_SECONDS
    ledger.write_text(str(previous_spend))
    now = 1000.0

    def clock() -> float:
        return now

    async def successful_acquisition() -> None:
        nonlocal now
        now += latest_spend - previous_spend

    budget = opened_budget(ledger, clock)

    asyncio.run(
        record_acquisition(
            successful_acquisition(), budget, BROWSER_CHROMIUM_RESERVE_SECONDS
        )
    )

    remaining = opened_budget(ledger, clock)
    assert remaining.spent == latest_spend
    assert remaining.remaining() == BROWSER_CHROMIUM_RESERVE_SECONDS


def test_late_browser_package_success_records_spend_before_refusing(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    latest_spend = JOB_BUDGET_SECONDS - BROWSER_CHROMIUM_RESERVE_SECONDS
    ledger.write_text(str(latest_spend))
    late_seconds = 0.125
    now = 1000.0

    def clock() -> float:
        return now

    async def successful_acquisition() -> None:
        nonlocal now
        now += late_seconds

    budget = opened_budget(ledger, clock)

    with pytest.raises(
        AcquisitionError,
        match=r"The browser package step left insufficient time for Chromium\.",
    ):
        asyncio.run(
            record_acquisition(
                successful_acquisition(), budget, BROWSER_CHROMIUM_RESERVE_SECONDS
            )
        )

    remaining = opened_budget(ledger, clock)
    assert remaining.spent == latest_spend + late_seconds
    assert remaining.remaining() == BROWSER_CHROMIUM_RESERVE_SECONDS - late_seconds


def test_browser_package_command_refuses_an_exhausted_chromium_reserve(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / BUDGET_LEDGER
    reserve = COMMAND_RESERVE_SECONDS + BROWSER_CHROMIUM_RESERVE_SECONDS
    ledger.write_text(str(JOB_BUDGET_SECONDS - reserve))
    budget = opened_budget(ledger)
    pauses = RecordedPauses()
    errors = io.StringIO()

    async def attempt(allowance: float, cutoff: float) -> str | None:
        raise AssertionError(
            "An acquisition was admitted without its required reserve."
        )

    with pytest.raises(
        AcquisitionError, match="acquisition budget of 240 s is exhausted"
    ):
        asyncio.run(
            run_browser_package_attempts(
                MAX_BROWSER_PACKAGE_SECONDS, pauses, errors, budget, attempt
            )
        )

    assert pauses.seconds == []
    assert errors.getvalue() == ""


def action_of(step: dict[str, object]) -> str:
    return action_name(step["uses"]) if "uses" in step else ""


def prepared_python(step: dict[str, object]) -> str:
    argument = str(step.get("run", "")).partition("setup_uv_cache.sh")[2].strip()
    if argument == '"$KORA_UV_PYTHON"':
        return str(table(step.get("env", {})).get("KORA_UV_PYTHON"))
    return argument


def unverified_setup(
    steps: list[dict[str, object]], index: int, script: str
) -> str | None:
    earlier = steps[:index]
    prepared = [step for step in earlier if script in str(step.get("run", ""))]
    if not prepared:
        return "without its verified acquisition"
    before = earlier[: earlier.index(prepared[0])]
    caches = [step for step in before if action_of(step) == "actions/cache"]
    if not caches:
        return "without the acquisition cache"
    condition = steps[index].get("if")
    if any(step.get("if") not in (None, condition) for step in (caches[-1], *prepared)):
        return "after an acquisition under another condition"
    python = table(steps[index].get("with", {})).get("python-version")
    if script.endswith("setup_uv_cache.sh") and prepared_python(prepared[-1]) != str(
        python
    ):
        return "after an acquisition for another Python"
    return None


def unverified_tool_setups(workflows: Workflows) -> list[str]:
    violations: list[str] = []
    for location, job in jobs_of({"ci.yml": workflows["ci.yml"]}):
        steps = step_list(job)
        for index, step in enumerate(steps):
            script = VERIFIED_SETUPS.get(action_of(step))
            problem = None if script is None else unverified_setup(steps, index, script)
            if problem is not None:
                violations.append(f"{location}: {action_of(step)} {problem}")
        violations.extend(
            f"{location}: {line.strip()}"
            for step in steps
            for line in str(step.get("run", "")).splitlines()
            if any(marker in line for marker in PRIVILEGED_ACQUISITIONS)
            and BUDGET_PRESERVING_SUDO not in line
            and not (
                location == "ci.yml:scaffold-tests"
                and NFS_PREPARATION_SUDO in line
                and line.endswith(" prepare --runner-ubuntu-apt")
            )
        )
    return violations


def lane_step(
    workflows: Workflows, job: str, matches: Callable[[dict[str, object]], bool]
) -> dict[str, object]:
    return next(
        step for step in step_list(job_of(workflows, "ci.yml", job)) if matches(step)
    )


def drop_the_planning_uv_acquisition(workflows: Workflows) -> None:
    steps = cast(list[object], job_of(workflows, "ci.yml", "scaffold-plan")["steps"])
    steps.remove(
        lane_step(
            workflows,
            "scaffold-plan",
            lambda step: step.get("name") == "Prepare verified uv and Python",
        )
    )


def drop_the_macos_lane_acquisition_cache(workflows: Workflows) -> None:
    steps = cast(
        list[object], job_of(workflows, "ci.yml", "scaffold-tests-macos")["steps"]
    )
    steps.remove(
        lane_step(
            workflows,
            "scaffold-tests-macos",
            lambda step: action_of(step) == "actions/cache",
        )
    )


def prepare_macos_fixtures_without_the_budget(workflows: Workflows) -> None:
    step = lane_step(
        workflows, "scaffold-tests-macos", lambda step: step.get("id") == "preparation"
    )
    step["run"] = str(step["run"]).replace(BUDGET_PRESERVING_SUDO, "sudo ")


def plan_with_another_python(workflows: Workflows) -> None:
    step = lane_step(
        workflows, "scaffold-plan", lambda step: action_of(step) == "astral-sh/setup-uv"
    )
    table(step["with"])["python-version"] = "3.15.0"


@pytest.mark.parametrize(
    "mutation",
    [
        drop_the_planning_uv_acquisition,
        drop_the_macos_lane_acquisition_cache,
        prepare_macos_fixtures_without_the_budget,
        plan_with_another_python,
    ],
)
def test_tool_setup_check_refuses_a_mutated_workflow(
    mutation: Callable[[Workflows], None],
) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unverified_tool_setups(workflows)

    assert violations


def test_every_ci_tool_setup_follows_its_verified_cached_acquisition() -> None:
    workflows = repository_workflows()

    violations = unverified_tool_setups(workflows)

    assert violations == []


@pytest.mark.parametrize("job", ["scaffold-tests", "scaffold-tests-macos"])
def test_local_runtime_lane_rows_share_verified_tool_setup_and_use_own_uv_cache(
    job: str,
) -> None:
    workflows = repository_workflows()

    setup = lane_step(
        workflows, job, lambda step: action_of(step) == "astral-sh/setup-uv"
    )
    cache = lane_step(workflows, job, lambda step: action_of(step) == "actions/cache")

    assert "if" not in setup
    assert "if" not in cache
    assert table(setup["with"])["cache-dependency-glob"] == "uv.lock"
    assert table(setup["with"])["cache-suffix"] == (
        "scaffold-${{ matrix.python }}-${{ startsWith(matrix.lane, 'general-') "
        "&& 'general' || matrix.lane }}"
    )


def test_only_linux_scaffold_uses_the_verified_pnpm_before_cache_and_build() -> None:
    workflows = repository_workflows()
    steps = step_list(job_of(workflows, "ci.yml", "scaffold-tests"))
    node, cache = [
        index
        for index, step in enumerate(steps)
        if action_of(step) == "actions/setup-node"
    ]
    prepare = step_running(steps, f"{PNPM_SETUP} prepare")
    check_cache = step_running(steps, f"{PNPM_SETUP} check-cache")
    dependencies = step_running(steps, "scaffold_lane.sh dependencies")
    frozen = step_running(steps, "pnpm --dir web install --frozen-lockfile")
    build = step_running(steps, "uv build")
    vite = step_running(steps, "pnpm --dir web run build")
    sync = step_running(steps, "uv sync --locked --no-build")

    assert [
        location
        for location, job in jobs_of(workflows)
        if any(PNPM_SETUP in str(step.get("run", "")) for step in step_list(job))
    ] == ["ci.yml:scaffold-tests"]
    assert "pnpm/action-setup" not in {action_of(step) for step in steps}
    assert node < prepare < cache < check_cache < dependencies < frozen < build
    assert build < vite < sync
    assert steps[vite]["id"] == STATIC_CHECK_STEP
    assert [step.get("id") for step in steps if "uv build" in str(step.get("run"))] == [
        "distributions"
    ]
    assert all(
        "if" not in steps[index] for index in (node, prepare, cache, check_cache)
    )
    assert table(steps[node]["with"])["node-version-file"] == "web/.node-version"
    assert table(steps[cache]["with"]) == {
        "package-manager-cache": False,
        "cache": "pnpm",
        "cache-dependency-path": "web/pnpm-lock.yaml",
    }
    assert f"{PNPM_SETUP} check-selection" in str(steps[check_cache]["run"])
    assert str(steps[build]["run"]).splitlines() == [
        f"bash {PNPM_SETUP} check-selection",
        *OFFLINE_DISTRIBUTION_COMMAND,
    ]


def test_macos_scaffold_builds_offline_after_local_runtime_teardown() -> None:
    workflows = repository_workflows()
    steps = step_list(job_of(workflows, "ci.yml", "scaffold-tests-macos"))
    teardown = step_running(steps, "prepare-local-runtime-fixtures.sh teardown")
    build = step_running(steps, "uv build")
    sync = step_running(steps, "uv sync --locked --no-build")

    assert teardown < build < sync
    assert [step.get("id") for step in steps if "uv build" in str(step.get("run"))] == [
        "distributions"
    ]
    assert tuple(str(steps[build]["run"]).splitlines()) == OFFLINE_DISTRIBUTION_COMMAND


def steps_before_static_checks(job: dict[str, object]) -> list[dict[str, object]]:
    steps = step_list(job)
    identities = [step.get("id") for step in steps]
    if STATIC_CHECK_STEP not in identities:
        return []
    return steps[: identities.index(STATIC_CHECK_STEP)]


def static_check_jobs(workflows: Workflows) -> dict[str, list[dict[str, object]]]:
    jobs = jobs_of({"ci.yml": workflows["ci.yml"]})
    return {
        location: steps_before_static_checks(job)
        for location, job in jobs
        if any(step.get("id") == STATIC_CHECK_STEP for step in step_list(job))
    }


def unverified_static_check_setups(workflows: Workflows) -> list[str]:
    missing = [
        f"{location}: static checks without {action}"
        for location, earlier in static_check_jobs(workflows).items()
        for action in VERIFIED_SETUPS
        if action not in {action_of(step) for step in earlier}
    ]
    return [*missing, *unverified_tool_setups(workflows)]


def skip_the_node_acquisition_in_static_check_rows(workflows: Workflows) -> None:
    step = lane_step(
        workflows,
        "scaffold-tests-macos",
        lambda step: step.get("name") == "Prepare verified Scaffold Node cache",
    )
    step["if"] = STATIC_CHECK_EXCLUSION


def skip_the_acquisition_cache_in_static_check_rows(workflows: Workflows) -> None:
    step = lane_step(
        workflows, "scaffold-tests", lambda step: action_of(step) == "actions/cache"
    )
    step["if"] = STATIC_CHECK_EXCLUSION


def drop_the_linux_lane_uv_acquisition(workflows: Workflows) -> None:
    steps = cast(list[object], job_of(workflows, "ci.yml", "scaffold-tests")["steps"])
    steps.remove(
        lane_step(
            workflows,
            "scaffold-tests",
            lambda step: step.get("name") == "Prepare verified uv and Python",
        )
    )


def sets_up_node(step: dict[str, object]) -> bool:
    return action_of(step) == "actions/setup-node" or "setup_scaffold_node.sh" in str(
        step.get("run", "")
    )


def check_with_the_runner_image_node(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    job["steps"] = [step for step in step_list(job) if not sets_up_node(step)]


@pytest.mark.parametrize(
    "mutation",
    [
        skip_the_node_acquisition_in_static_check_rows,
        skip_the_acquisition_cache_in_static_check_rows,
        drop_the_linux_lane_uv_acquisition,
        check_with_the_runner_image_node,
    ],
)
def test_static_check_setup_refuses_a_mutated_workflow(
    mutation: Callable[[Workflows], None],
) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unverified_static_check_setups(workflows)

    assert violations


def test_static_check_jobs_set_up_node_and_uv_through_verified_acquisition() -> None:
    workflows = repository_workflows()

    violations = unverified_static_check_setups(workflows)

    assert set(static_check_jobs(workflows)) == STATIC_CHECK_JOBS
    assert STATIC_CHECK_JOBS <= PLANNED_LANE_JOBS
    assert violations == []


def run_command(
    command: tuple[str, ...], seconds: float, pauses: RecordedPauses, ledger: Path
) -> tuple[str | None, str]:
    errors = io.StringIO()
    try:
        asyncio.run(
            run_bounded(command, seconds, pauses, errors, opened_budget(ledger))
        )
    except AcquisitionError as error:
        return str(error), errors.getvalue()
    return None, errors.getvalue()


def test_command_is_retried_until_it_succeeds(tmp_path: Path) -> None:
    marker = tmp_path / "attempted"
    program = (
        "import pathlib, sys\n"
        "marker = pathlib.Path(sys.argv[1])\n"
        "seen = marker.exists()\n"
        "marker.touch()\n"
        "raise SystemExit(0 if seen else 7)\n"
    )
    pauses = RecordedPauses()

    failure, errors = run_command(
        (sys.executable, "-c", program, str(marker)),
        10.0,
        pauses,
        tmp_path / BUDGET_LEDGER,
    )

    assert failure is None
    assert "Acquisition attempt 1 of 3 failed (exit status 7)" in errors
    assert pauses.seconds == [RETRY_SPACING_SECONDS]


def test_command_exhausted_attempts_fail_with_a_clear_message(tmp_path: Path) -> None:
    pauses = RecordedPauses()

    failure, errors = run_command(
        (sys.executable, "-c", "raise SystemExit(3)"),
        10.0,
        pauses,
        tmp_path / BUDGET_LEDGER,
    )

    assert failure is not None
    assert failure.startswith(f"Acquisition failed after {ATTEMPTS} attempts: ")
    assert errors.count("(exit status 3)") == ATTEMPTS
    assert pauses.seconds == [RETRY_SPACING_SECONDS] * (ATTEMPTS - 1)


def test_command_time_limit_applies_to_each_attempt(tmp_path: Path) -> None:
    pauses = RecordedPauses()
    started = time.monotonic()

    failure, errors = run_command(
        (sys.executable, "-c", "import signal\nsignal.pause()\n"),
        1.0,
        pauses,
        tmp_path / BUDGET_LEDGER,
    )

    assert failure is not None
    assert errors.count("(time limit of 1 s reached)") == ATTEMPTS
    assert time.monotonic() - started < 20.0


def running(pid: int) -> bool:
    status = shutil.which("ps")
    assert status is not None
    state = subprocess.run(
        (status, "-o", "stat=", "-p", str(pid)),
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    ).stdout.strip()
    return state != "" and not state.startswith("Z")


def stopped(pid: int) -> bool:
    deadline = time.monotonic() + STOP_DEADLINE_SECONDS
    while running(pid):
        if time.monotonic() > deadline:
            return False
    return True


def stop_leftover(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def test_command_time_limit_kills_the_whole_process_group(tmp_path: Path) -> None:
    leader = tmp_path / "leader.py"
    leader.write_text(LEADER)
    record = tmp_path / "processes"

    try:
        failure = asyncio.run(bounded((sys.executable, str(leader), str(record)), 2.0))
        processes = [int(value) for value in record.read_text().split()]

        assert failure == "time limit of 2 s reached"
        assert len(processes) == 2
        assert [pid for pid in processes if not stopped(pid)] == []
    finally:
        for value in record.read_text().split() if record.exists() else ():
            stop_leftover(int(value))


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("fetch", "store"),
        ("run", "0", "--", "true"),
        ("run", str(MAX_COMMAND_SECONDS + 1), "--", "true"),
        ("run", "10", "true"),
        ("run", "1.5", "--", "true"),
        ("run", str(MAX_BROWSER_PACKAGE_SECONDS), "--", "true"),
        ("browser-system-packages", "0"),
        ("browser-system-packages", str(MAX_BROWSER_PACKAGE_SECONDS + 1)),
    ],
)
def test_invalid_usage_is_refused(arguments: tuple[str, ...]) -> None:
    errors = io.StringIO()

    code = asyncio.run(
        main(arguments, ARTIFACTS, None, RecordedPauses(), io.StringIO(), errors, None)
    )

    assert code == 2
    assert errors.getvalue().startswith("usage: acquire.py")
