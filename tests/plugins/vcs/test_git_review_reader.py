import asyncio
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE

import pytest

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.executor.launcher import LaunchSpec, ProcessLauncher, StepOutcome
from kora.observability import LoggingSettings
from kora.plugins.vcs.git import GitHeadReader
from kora.protocols.errors import KoraProtocolError
from tests.engine.test_bound_approval import make_ref
from tests.plugins.vcs.git_support import REPO, git, make_world
from tests.plugins.vcs.launchers import RecordingLauncher


class PausedRead:
    def __init__(self) -> None:
        self.started: asyncio.Future[LaunchSpec] = asyncio.Future()
        self.release = asyncio.Event()

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        self.started.set_result(spec)
        await self.release.wait()
        environment = dict(spec.env, GIT_TEST_ASSUME_DIFFERENT_OWNER="1")
        return await ProcessLauncher().run(replace(spec, env=environment))


def trusted_by_child(spec: LaunchSpec, repository: Path) -> bool:
    environment = {
        key: value
        for key, value in spec.env.items()
        if not key.startswith(
            ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
        )
    }
    environment["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
    result = subprocess.run(
        (spec.argv[0], "rev-parse", "--git-dir"),
        cwd=repository,
        env=environment,
        capture_output=True,
        timeout=10,
    )
    return result.returncode == 0


@pytest.mark.asyncio
async def test_review_reader_scopes_ownership_to_the_selected_bare_repository(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    repository = world.remote.rename(world.root / 'orders "quoted" \\ #; $HOME.git')
    sibling = world.root / "sibling.git"
    git(world.home, "init", "-q", "--bare", str(sibling))
    paths = {REPO: str(repository), "sibling": str(sibling)}
    reader = GitHeadReader.for_repositories(paths, os.get_exec_path())
    paused = PausedRead()
    reader.launcher = paused
    ref = make_ref(world, world.base)

    async with asyncio.timeout(15):
        task = asyncio.create_task(reader.head_sha(ref, world.context()))
        try:
            spec = await paused.started
            configuration = Path(spec.env["GIT_CONFIG_GLOBAL"])
            mode = S_IMODE(configuration.stat().st_mode)
            trusted = trusted_by_child(spec, repository)
            other = trusted_by_child(spec, sibling)
        finally:
            paused.release.set()
        observed = await task

    assert trusted
    assert not other
    assert observed == world.base
    assert configuration.parent == spec.cwd
    assert mode == 0o600
    assert spec.env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert not configuration.exists()
    assert not spec.cwd.exists()


@pytest.mark.asyncio
async def test_review_reader_removes_private_config_on_cancellation(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    reader = GitHeadReader.for_repositories(
        {REPO: str(world.remote)}, os.get_exec_path()
    )
    paused = PausedRead()
    reader.launcher = paused
    ref = make_ref(world, world.base)

    async with asyncio.timeout(15):
        task = asyncio.create_task(reader.head_sha(ref, world.context()))
        spec = await paused.started
        configuration = Path(spec.env["GIT_CONFIG_GLOBAL"])
        created = configuration.is_file()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert created
    assert not configuration.exists()
    assert not spec.cwd.exists()


def run_head_probe(
    root: Path, parent: Path, mode: str
) -> subprocess.CompletedProcess[bytes]:
    alias = root / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    environment = {"TMPDIR": str(alias), "HOME": str(root), "PATH": os.environ["PATH"]}
    command = (sys.executable, "-m", "tests.plugins.vcs.test_git_review_reader")
    return subprocess.run(
        (*command, str(root), mode),
        cwd=Path(__file__).resolve().parents[3],
        env=environment,
        capture_output=True,
        timeout=30,
    )


@pytest.mark.parametrize("provider", ["team", "shared"])
def test_head_lookup_uses_a_canonical_isolated_home(
    tmp_path: Path, provider: str
) -> None:
    root = tmp_path.resolve()
    parent = root / "parent"
    git(root, "init", "-q", str(parent))

    result = run_head_probe(root, parent, provider)

    assert result.returncode == 0, result.stderr


def test_review_reader_rejects_ambiguous_discovery_ceiling_at_startup(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    parent = root / f"invalid{os.pathsep}parent"
    parent.mkdir()
    git(root, "init", "-q", "--bare", str(root / "orders.git"))

    result = run_head_probe(root, parent, "invalid-home")

    assert result.returncode == 0, result.stderr
    assert not list(parent.iterdir())


async def check_isolation(root: Path, capture: Capture, review: bool) -> None:
    launcher = RecordingLauncher()
    world = make_world(root, capture, launcher=launcher)
    parent = root / "parent"
    git(
        world.home,
        "config",
        f"url.{root}/missing.git.insteadOf",
        str(world.remote),
        cwd=parent,
    )
    reader = world.provider
    if review:
        reader = GitHeadReader.for_repositories(
            {REPO: str(world.remote)}, os.get_exec_path()
        )
        reader.launcher = launcher
    ref = make_ref(world, world.base)

    observed = await reader.head_sha(ref, world.context())
    (spec,) = launcher.specs
    env = spec.env
    options = {
        env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(env["GIT_CONFIG_COUNT"]))
    }

    assert observed == world.base
    assert spec.cwd.parent == parent
    assert env["HOME"] == str(spec.cwd)
    assert env["XDG_CONFIG_HOME"] == str(spec.cwd / ".config")
    assert env["GIT_CEILING_DIRECTORIES"] == str(parent)
    assert options["core.hooksPath"] == str(spec.cwd / "hooks")
    assert options["protocol.allow"] == "never"
    assert options["protocol.file.allow"] == "always"
    assert "safe.directory" not in options
    if not review:
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert not spec.cwd.exists()


def test_review_reader_refuses_unsafe_paths_and_dangling_links(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    repositories = {
        name: shutil.copytree(world.remote, world.root / name)
        for name in ("*", "broken\nname")
    }
    for entry in (".git", "commondir"):
        repository = shutil.copytree(world.remote, world.root / f"dangling-{entry}")
        (repository / entry).symlink_to(world.root / "missing")
        repositories[entry] = repository
    failures: dict[str, str] = {}

    for name, repository in repositories.items():
        with pytest.raises(KoraProtocolError) as refused:
            GitHeadReader.for_repositories({REPO: str(repository)}, os.get_exec_path())
        failures[name] = refused.value.code

    assert failures == dict.fromkeys(repositories, "vcs_config_invalid")


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if sys.argv[2] == "invalid-home":
        paths = {REPO: str(root / "orders.git")}
        with pytest.raises(KoraProtocolError) as failure:
            GitHeadReader.for_repositories(paths, os.get_exec_path())
        assert failure.value.code == "vcs_config_invalid"
    else:
        with captured(
            CONFORMANCE_COMPONENT, LoggingSettings(), "head-probe", utc_now
        ) as diagnostics:
            asyncio.run(check_isolation(root, diagnostics, sys.argv[2] == "team"))
