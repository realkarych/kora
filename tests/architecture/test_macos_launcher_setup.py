from __future__ import annotations

import asyncio
import io
import os
import signal
import sys
from pathlib import Path

import pytest

from scripts.ci.macos_launcher_setup import (
    Branch,
    Root,
    SetupFailure,
    prepare,
    signal_group,
)
from tests.support.https_fixture import Body, Stall, create_authority, https_server
from tests.support.local_peers import until

BRANCH = r"""
from pathlib import Path
import os
import signal
import sys

from scripts.ci.pi_sdk_manifest import write_manifest

name, mode, root_value = sys.argv[1:]
root = Path(root_value)
scratch = Path(os.environ["TMPDIR"])
out = Path(os.environ["GITHUB_ENV"])
assert not any(key.startswith("GITHUB_") and key != "GITHUB_ENV" for key in os.environ)
assert Path.home() == scratch / "home"
assert out == scratch.parent / f"{name}.env"
assert scratch.name == name
if mode in {"stubborn", "independent"}:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.alarm(20)
(root / (name + ".pid")).write_text(str(os.getpid()))
(root / (name + ".ready")).touch()
with (root / name).open("rb") as barrier:
    barrier.read(1)
if mode == "native":
    (root / "native" / "_native-tmp-occupied").mkdir()
if mode in {"fail", "fail-dirty", "independent"}:
    if mode == "fail-dirty":
        scratch.parent.chmod(0o755)
    raise SystemExit(4)
if mode == "remaining":
    (scratch.parent / "active").mkdir()
if mode == "cleanup":
    scratch.parent.chmod(0o755)
if name == "python":
    assert os.environ["DEVELOPER_DIR"] == "original"
    constraints = Path(os.environ["KORA_LAUNCHER_CONSTRAINTS"])
    (constraints / "constraints.txt").write_text("local")
    out.write_text(f"KORA_BUILD_CONSTRAINT_DIR={constraints}\n")
else:
    assert "DEVELOPER_DIR" not in os.environ
    stage = Path(os.environ["KORA_LAUNCHER_SDK"])
    for kind in ("ordinary", "mcp-witness"):
        target = stage / kind / "installed"
        target.mkdir(parents=True)
        (target / "entry.js").write_text(kind)
        digest = write_manifest(target.parent)
        if kind == "ordinary":
            (stage / "ordinary-manifest.sha256").write_text(digest + "\n")
    if mode == "digest":
        digest = "f" * 64
    paths = f"KORA_PI_SDK_STAGE={stage}/ordinary\n"
    paths += f"KORA_PI_MCP_WITNESS_MANIFEST_SHA256={digest}\n"
    if mode == "append":
        paths += "OTHER=bad\n"
    out.write_text(paths)
    if mode == "alias":
        os.link(out, root / "foreign")
"""


class Pair:
    def __init__(self, path: Path, python: str = "ok", sdk: str = "ok") -> None:
        self.path = path
        self.temp = path.resolve() / "runner"
        self.temp.mkdir()
        (path / "native").mkdir()
        self.stop = asyncio.Event()
        self.environment = path / "environment"
        self.outcomes = io.StringIO()
        self.branches: dict[str, Branch] = {}
        self.barriers: dict[str, int] = {}
        for name, mode in (("python", python), ("sdk", sdk)):
            os.mkfifo(path / name)
            self.barriers[name] = os.open(path / name, os.O_RDWR | os.O_NONBLOCK)
            self.branches[name] = Branch(
                name, (sys.executable, "-c", BRANCH, name, mode, str(path))
            )

    async def run(self, output: int | None = None) -> bool:
        try:
            with self.environment.open("ab", buffering=0) as stream:
                return await prepare(
                    self.temp,
                    stream.fileno() if output is None else output,
                    self.outcomes,
                    self.stop,
                    self.branches["python"],
                    self.branches["sdk"],
                    "original",
                    self.path / "native",
                )
        finally:
            for descriptor in self.barriers.values():
                os.close(descriptor)

    def release(self, *names: str) -> None:
        for name in names:
            os.write(self.barriers[name], b"x")

    async def ready(self) -> None:
        await until(
            lambda: all((self.path / f"{key}.ready").exists() for key in self.branches)
        )

    def assert_released(self, *retained: Path) -> None:
        for pid in self.path.glob("*.pid"):
            assert not signal_group(int(pid.read_text()), 0)
        assert set(self.temp.iterdir()) == set(retained)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["python", "sdk"])
async def test_handoff_waits_for_both_real_processes(
    tmp_path: Path, first: str
) -> None:
    pair = Pair(tmp_path)
    second = "sdk" if first == "python" else "python"
    task = asyncio.create_task(pair.run())

    try:
        await pair.ready()
        pair.release(first)
        await until(lambda: pair.branches[first].status == "success")
        intermediate = pair.environment.read_text()
        pair.release(second)
        result = await asyncio.wait_for(task, 10)
    finally:
        pair.stop.set()
        await task

    assert result
    assert intermediate == ""
    values = dict(
        line.split("=", 1) for line in pair.environment.read_text().splitlines()
    )
    assert len(values) == 3
    assert pair.outcomes.getvalue().splitlines() == [
        "python=success",
        "sdk=success",
        "cleanup=success",
        "handoff=success",
    ]
    assert not list(pair.temp.glob("kora-launcher-*"))
    constraints = Path(values["KORA_BUILD_CONSTRAINT_DIR"])
    assert (constraints / "constraints.txt").read_text() == "local"
    sdk = Path(values["KORA_PI_SDK_STAGE"])
    for kind in ("ordinary", "mcp-witness"):
        assert (sdk.parent / kind / "installed/entry.js").read_text() == kind


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", ["python", "sdk", "both", "cancel"])
async def test_failed_setup_joins_sibling_and_keeps_failures(
    tmp_path: Path, failed: str
) -> None:
    mode = "independent" if failed == "both" else "fail"
    pair = Pair(tmp_path, mode, mode)
    task = asyncio.create_task(pair.run())

    try:
        await pair.ready()
        if failed == "cancel":
            pair.stop.set()
        elif failed == "both":
            pair.release("python", "sdk")
        else:
            pair.release(failed)
        result = await asyncio.wait_for(task, 12)
    finally:
        pair.stop.set()
        await task

    assert not result
    assert not pair.environment.read_bytes()
    assert "cleanup=success\nhandoff=failure" in pair.outcomes.getvalue()
    assert all(
        branch.status in {"failure", "cancelled"} for branch in pair.branches.values()
    )
    if failed == "both":
        assert all(branch.status == "failure" for branch in pair.branches.values())
    if failed in pair.branches:
        assert pair.branches[failed].status == "failure"
    pair.assert_released()


@pytest.mark.asyncio
async def test_second_launch_refusal_closes_first_group(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    pair.branches["sdk"] = Branch("sdk", (str(tmp_path / "absent"),))

    result = await asyncio.wait_for(pair.run(), 12)

    assert not result
    assert pair.branches["sdk"].status == "failure"
    assert pair.branches["python"].settled
    pair.assert_released()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["digest", "append", "alias", "remaining", "cleanup", "fail-dirty"]
)
async def test_invalid_publication_keeps_disputed_roots(
    tmp_path: Path, mode: str
) -> None:
    pair = Pair(tmp_path, sdk=mode)
    pair.release("python", "sdk")

    result = await pair.run()

    assert not result
    assert not pair.environment.read_bytes()
    assert "handoff=failure" in pair.outcomes.getvalue()
    if mode in {"remaining", "cleanup", "fail-dirty"}:
        assert "cleanup=failure" in pair.outcomes.getvalue()
        assert list(pair.temp.glob("kora-launcher-*"))
        if mode == "fail-dirty":
            assert "sdk=failure" in pair.outcomes.getvalue()
    else:
        pair.assert_released()
        if mode == "alias":
            assert (tmp_path / "foreign").read_text().startswith("KORA_PI_SDK_STAGE=")


@pytest.mark.asyncio
async def test_broken_handoff_does_not_remove_disputed_outputs(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    pair.release("python", "sdk")
    read, write = os.pipe()
    os.close(read)

    try:
        result = await pair.run(write)
    finally:
        os.close(write)

    assert not result
    assert "cleanup=success\nhandoff=failure" in pair.outcomes.getvalue()
    assert list(pair.temp.glob("kora-pi-sdk.*/ordinary/manifest.json"))
    assert list(pair.temp.glob("kora-constraints-*/constraints.txt"))


def test_directory_replacement_cannot_authorize_removal(tmp_path: Path) -> None:
    root = Root.create(tmp_path, "scratch-")
    root.path.rename(tmp_path / "original")
    root.path.mkdir(mode=0o700)
    foreign = root.path / "foreign"
    foreign.touch()

    with pytest.raises(SetupFailure):
        root.remove()

    assert foreign.exists()


@pytest.mark.asyncio
async def test_cancellation_reaps_a_nested_acquisition_group(tmp_path: Path) -> None:
    pair = Pair(tmp_path, python="stubborn")
    ledger = pair.temp / "kora-acquisition-budget"
    ledger.write_text("17.000\n")
    record = tmp_path / "nested.pid"
    command = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.alarm(20)\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "Path(sys.argv[2]).touch()\n"
        "signal.pause()\n"
    )
    pair.branches["sdk"] = Branch(
        "sdk",
        (
            sys.executable,
            "scripts/ci/acquire.py",
            "run",
            "30",
            "--",
            sys.executable,
            "-c",
            command,
            str(record),
            str(tmp_path / "sdk.ready"),
        ),
    )
    task = asyncio.create_task(pair.run())

    try:
        await pair.ready()
        pair.stop.set()
        result = await asyncio.wait_for(task, 14)
    finally:
        pair.stop.set()
        await task

    assert not result
    assert not pair.environment.read_bytes()
    assert "cleanup=success" in pair.outcomes.getvalue()
    assert 17 < float(ledger.read_text()) < 240
    pair.assert_released(ledger)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_successful_leader_cannot_leave_live_children(
    tmp_path: Path, nested: bool
) -> None:
    pair = Pair(tmp_path)
    child = tmp_path / "child"
    program = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpgrp()))\n"
        "if not os.fork():\n"
        "    signal.alarm(20)\n"
        "    signal.pause()\n"
    )
    args = (sys.executable, "-c", program, str(child))
    if nested:
        args = (sys.executable, "scripts/ci/acquire.py", "run", "30", "--", *args)
    pair.branches["sdk"] = Branch("sdk", args)

    result = await asyncio.wait_for(pair.run(), 14)

    assert not result
    assert pair.branches["sdk"].status == "failure"
    assert not signal_group(int(child.read_text()), 0)
    assert not pair.environment.read_bytes()
    assert "cleanup=success" in pair.outcomes.getvalue()
    retained = [pair.temp / "kora-acquisition-budget"] if nested else []
    pair.assert_released(*retained)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["SIGINT", "SIGTERM", "cleanup", "cancel-cleanup", "partial", "sent", "broken"],
)
async def test_interrupted_controller_releases_both_sessions(
    tmp_path: Path, mode: str
) -> None:
    await controller_trial(tmp_path, mode)
    if mode == "broken":
        full = tmp_path / "full"
        full.mkdir()
        await controller_trial(full, "full")


async def controller_trial(tmp_path: Path, mode: str) -> None:
    pair = Pair(tmp_path)
    environment = tmp_path / "job"
    outcomes = tmp_path / "outcomes"
    code = (
        "import asyncio, os, resource, signal, sys\n"
        "from scripts.ci.macos_launcher_setup import Branch, main\n"
        "def observe(frame, event, operation):\n"
        "    if event == 'c_return' and operation is os.write:\n"
        "        sys.setprofile(None)\n"
        "        signal.raise_signal(signal.SIGTERM)\n"
        "def cleanup(event, arguments):\n"
        "    if event != 'shutil.rmtree':\n"
        "        return\n"
        "    if sys.argv[3] == 'cancel-cleanup':\n"
        "        signal.raise_signal(signal.SIGINT)\n"
        "    if sys.argv[3] == 'cleanup':\n"
        "        resource.setrlimit(resource.RLIMIT_NOFILE, (1, 1))\n"
        "    if sys.argv[3] == 'partial':\n"
        "        resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))\n"
        "    if sys.argv[3] == 'sent':\n"
        "        sys.setprofile(observe)\n"
        "sys.addaudithook(cleanup)\n"
        "def branch(name):\n"
        "    args = (sys.executable, '-c', sys.argv[1], name, 'ok', sys.argv[2])\n"
        "    return Branch(name, args)\n"
        "raise SystemExit(asyncio.run(main(branch('python'), branch('sdk'))))"
    )
    read, write = os.pipe()
    if mode == "full":
        os.set_blocking(write, False)
        for _ in range(1024):
            try:
                os.write(write, bytes(4096))
            except BlockingIOError:
                break
        else:
            pytest.fail("The diagnostic pipe did not fill")
        os.set_blocking(write, True)
    else:
        os.close(read)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        code,
        BRANCH,
        str(tmp_path),
        mode,
        stderr=write if mode in {"broken", "full"} else asyncio.subprocess.PIPE,
        env={
            **os.environ,
            "RUNNER_TEMP": str(pair.temp),
            "KORA_LAUNCHER_DEVELOPER": "original",
            "GITHUB_ENV": str(environment),
            "GITHUB_OUTPUT": str(outcomes),
        },
    )

    os.close(write)
    try:
        await pair.ready()
        if mode == "broken":
            pair.release("python")
            group = int((tmp_path / "python.pid").read_text())
            await until(lambda: not signal_group(group, 0))
            process.send_signal(signal.SIGTERM)
        elif mode in {"SIGINT", "SIGTERM"}:
            process.send_signal(signal.Signals[mode])
        else:
            pair.release("python", "sdk")
        _, diagnostics = await asyncio.wait_for(process.communicate(), 14)
    finally:
        if mode == "full":
            os.close(read)
        for descriptor in pair.barriers.values():
            os.close(descriptor)
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), 14)

    assert process.returncode == (0 if mode == "full" else 1), diagnostics
    states = outcomes.read_text()
    if mode == "full":
        assert states.splitlines() == [
            "python=success",
            "sdk=success",
            "cleanup=success",
            "handoff=success",
        ]
    if mode in {"partial", "sent", "full"}:
        values = environment.read_bytes()
        if mode == "partial":
            assert len(values) == 128
            assert diagnostics is not None
            assert b"failed during publication" in diagnostics
            assert "handoff=failure" in states
        else:
            assert len(values.splitlines()) == 3
            assert "handoff=success" in states
        assert "cleanup=success" in states
        (sdk,) = pair.temp.glob("kora-pi-sdk.*")
        (constraints,) = pair.temp.glob("kora-constraints-*")
        assert (sdk / "ordinary/manifest.json").exists()
        assert (constraints / "constraints.txt").exists()
        pair.assert_released(sdk, constraints)
        return
    assert environment.read_bytes() == b""
    if mode == "cleanup":
        assert "cleanup=failure\nhandoff=failure" in states
        assert list(pair.temp.glob("kora-launcher-*"))
        return
    assert "cleanup=success\nhandoff=failure" in states
    pair.assert_released()


@pytest.mark.asyncio
async def test_unreadable_marker_still_stops_the_known_groups(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    task = asyncio.create_task(pair.run())
    displaced = pair.temp / "displaced"

    try:
        await pair.ready()
        (scratch,) = pair.temp.glob("kora-launcher-*")
        scratch.rename(displaced)
        scratch.touch()
        pair.stop.set()
        result = await asyncio.wait_for(task, 12)
    finally:
        pair.stop.set()
        await task

    assert not result
    assert "cleanup=failure" in pair.outcomes.getvalue()
    assert scratch.is_file()
    assert displaced.is_dir()
    for pid in tmp_path.glob("*.pid"):
        assert not signal_group(int(pid.read_text()), 0)


@pytest.mark.asyncio
async def test_unsettled_native_build_cannot_claim_cleanup(tmp_path: Path) -> None:
    pair = Pair(tmp_path, python="native")
    pair.release("python", "sdk")

    result = await pair.run()

    assert not result
    assert "cleanup=failure" in pair.outcomes.getvalue()
    assert (tmp_path / "native/_native-tmp-occupied").is_dir()
    assert not pair.environment.read_bytes()
    pair.assert_released()


FETCH = r"""
import asyncio, hashlib, sys
from pathlib import Path
from scripts.ci.acquire import Artifact, job_ledger, main

root, url, mode = sys.argv[1:]
store = Path(root) / "store"
artifact = Artifact(url, "archive", 4, hashlib.sha256(b"good").hexdigest(), None, 15)
async def pause(seconds):
    if mode == "pause":
        (Path(root) / "paused").touch()
        await asyncio.Event().wait()
raise SystemExit(asyncio.run(main(
    ["fetch", str(store), "fixture"], {"fixture": artifact},
    Path(root) / "authorities.pem", pause, sys.stdout, sys.stderr, job_ledger()
)))
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["transfer", "pause", "integrity", "http", "budget"])
async def test_cold_sdk_acquisition_preserves_release_and_reason(
    tmp_path: Path, mode: str, capfd: pytest.CaptureFixture[str]
) -> None:
    pair = Pair(tmp_path)
    ledger = pair.temp / "kora-acquisition-budget"
    ledger.write_text("240.000" if mode == "budget" else "17.000")
    reply: Body | Stall = Body(403, b"")
    if mode == "transfer":
        reply = Stall(4)
    if mode == "integrity":
        reply = Body(200, b"evil")
    authority = create_authority(tmp_path)
    with https_server(authority, [reply]) as origin:
        pair.branches["sdk"] = Branch(
            "sdk",
            (sys.executable, "-c", FETCH, str(tmp_path), origin.url("/private"), mode),
        )

        task = asyncio.create_task(pair.run())
        try:
            if mode == "transfer":
                await until(lambda: bool(origin.requests))
                pair.stop.set()
            elif mode == "pause":
                await until(lambda: (tmp_path / "paused").exists())
                pair.stop.set()
            result = await asyncio.wait_for(task, 15)
        finally:
            pair.stop.set()
            await task

    diagnostics = capfd.readouterr().err
    assert not result
    assert "cleanup=success" in pair.outcomes.getvalue()
    assert not pair.environment.read_bytes()
    assert not list((tmp_path / "store").iterdir())
    assert len(origin.requests) == {"budget": 0, "http": 3}.get(mode, 1)
    if mode != "budget":
        assert 17 < float(ledger.read_text()) < 240
    else:
        assert float(ledger.read_text()) >= 240
    reason = {
        "transfer": "interrupted",
        "pause": "interrupted",
        "http": "http 403",
    }.get(mode, mode)
    assert f"SDK acquisition failed during fetch {reason}" in diagnostics
    assert "/private" not in diagnostics
    pair.assert_released(ledger)
