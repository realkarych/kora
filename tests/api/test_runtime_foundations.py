import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ApiError, KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_patch_payload, node_instance
from kora.engine.report_inputs import SummarySource
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_workspace import (
    CommandProfile,
    authorize_command,
    command_argv,
    repository_grant,
    revision_name,
)
from kora.ir.json import JsonObject
from kora.ir.node import ExecutionFailureReason
from kora.ir.vcs_ref import checked_projection
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import CancelRunRequest
from kora.models.run_events import RunEvent
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.evidence import EvidenceScope, TerminationReceipt
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.feedback_report import FeedbackInvalid
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.report_process import (
    CommandTail,
    CommandTimeout,
    ReportProcessError,
    run_trusted,
)
from kora.standalone.report_result import ReportRequest, ReportResult
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.test_compile_coding import graph_source
from tests.db.closing import WriterCutoffLoop
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.harness.codex.test_personal import local_closure
from tests.plugins.vcs.git_support import git
from tests.plugins.vcs.test_personal_worktree import ATTEMPT, checkout

__all__ = ["preparer", "api_capture", "storage_dir"]


def source() -> str:
    agent = graph_source("codex", {"repo": "site", "rev": "HEAD"})
    return (
        agent.replace(
            "PARAMS, Harness", "PARAMS, StructuredOutput, VcsRef, Harness"
        ).replace(
            "output_schema=Status,",
            'output_schema=Status, outputs=[StructuredOutput("summary"), '
            'VcsRef("change")],',
        )
        + """
    check = node.command("verify", profile="suite",
        workspace=change.change, timeout_seconds=300)
    review = node.agent("review", harness=Harness.CODEX, prompt="Review",
        inputs=[Input("change", change.change), Input("evidence", check.report)],
        output_schema=Status)
"""
    )


def test_compile_handoff(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source())

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph), compiled.diagnostics.errors
    assert compiled.document["graph"]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_edit_checkout_and_verify_change(tmp_path: Path, empty: bool) -> None:
    root = tmp_path.resolve()
    repositories, request = checkout(root)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 60
    repo, space = await repositories.prepare(
        request, ATTEMPT, stop=stop, deadline=deadline
    )
    if not empty:
        (space.root / "data").write_text("changed")
    patch, change = await repo.save_change(
        space.root, deadline=deadline, stop=stop, publish=True
    )
    assert change is not None
    digest = sha256(patch).hexdigest()

    _, fresh = await repositories.prepare(
        request,
        ATTEMPT[:-1] + "W",
        stop=stop,
        deadline=deadline,
        change=change,
        patch_sha256=digest,
    )
    space.root.with_suffix(".patch").write_bytes(b"tampered")
    with pytest.raises(WorktreeError):
        await repositories.prepare(
            request,
            ATTEMPT[:-1] + "X",
            stop=stop,
            deadline=deadline,
            change=change,
            patch_sha256=digest,
        )

    assert fresh.root != space.root
    assert (fresh.root / "data").read_text() == ("original\n" if empty else "changed")
    assert (change.commit == change.base_commit) == empty
    assert change.changed_paths == (() if empty else ("data",))
    assert (change.diff_stat == "") == empty


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True])
async def test_command_verifies_change_and_saved_binding(
    tmp_path: Path, corrupt: bool
) -> None:
    root = tmp_path.resolve()
    repositories, project = checkout(root)
    closure = local_closure(root)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 60
    repo, space = await repositories.prepare(
        project, ATTEMPT[:-1] + "X", deadline=deadline, stop=stop
    )
    (space.root / "data").write_text("verified")
    patch, change = await repo.save_change(
        space.root, deadline=deadline, stop=stop, publish=True
    )
    assert change is not None
    digest = sha256(patch).hexdigest()
    config: JsonObject = {
        "workspace": {
            "repo": project.repo,
            "rev": project.rev,
            "from_ref": "inputs.change",
        },
        "cmd": ["kora-profile", "read"],
        "timeout_seconds": 60,
    }
    worker = WorkerClaim.model_construct(
        attempt_id=ATTEMPT,
        resolved_rev=project.rev,
        resolved_config=OpaqueObject(config),
    )
    command = CommandProfile("read", ("/bin/cat", "data"), 60)
    source = SummarySource(
        "run",
        "version",
        "verify",
        (),
        {},
        config=config,
        resolved_rev=project.rev,
        patch_sha256=digest,
    )
    summaries: dict[str, JsonObject] = {
        "change": {**checked_projection(change), "patch_sha256": digest}
    }
    request = ReportRequest(source, summaries, command=command)
    if corrupt:
        space.root.with_suffix(".patch").write_bytes(b"corrupt")

    if corrupt:
        with pytest.raises(ReportProcessError) as refusal:
            await run_trusted(
                worker, command, summaries, repositories, deadline, stop, closure
            )

        assert (
            refusal.value.execution_reason
            == ExecutionFailureReason.WORKSPACE_UNAVAILABLE
        )
        assert not (repo.parent / ("kora-" + ATTEMPT)).exists()
        return
    raw, duration = await run_trusted(
        worker, command, summaries, repositories, deadline, stop, closure
    )
    result, _ = ReportResult(raw, duration).checked(request)

    assert result["stdout_tail"] == "verified"
    assert result["change_commit"] == change.commit
    assert result["patch_sha256"] == digest
    for key in (
        "base_commit",
        "change_commit",
        "patch_sha256",
        "command_digest",
        "repo",
    ):
        with pytest.raises(FeedbackInvalid):
            request.verify_saved({**result, key: "incorrect"}, command.digest)
    with pytest.raises(FeedbackInvalid):
        request.verify_saved({**result, "passed": False}, command.digest)


@pytest.mark.asyncio
async def test_live_local_and_remote_refs(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _, initial = checkout(root)
    path = root / "demo"
    mirror = root / "remote.git"
    git(root, "clone", "--bare", str(path), str(mirror))
    git(root, "remote", "add", "origin", mirror.as_uri(), cwd=path)

    def configured(upstream: bool) -> PersonalRepositories:
        entry = {
            "path": str(path),
            "refs": ["HEAD"],
            **({"upstream": True} if upstream else {}),
        }
        return PersonalRepositories.configured(
            json.dumps({"site": entry}), "/usr/bin:/bin", root, state=root
        )

    local = configured(False).repositories[0]
    remote = configured(True).repositories[0]
    first = await local.resolve("HEAD")
    git(root, "commit", "-am", "next", cwd=path)
    before = git(root, "show-ref", cwd=path)

    second = await local.resolve("HEAD")
    upstream = await remote.resolve("HEAD")
    mirror.rename(root / "gone")
    unavailable = await remote.resolve("HEAD")
    _, space = await PersonalRepositories((remote,)).prepare(
        replace(initial, rev="HEAD", resolved_rev=upstream),
        ATTEMPT,
        deadline=asyncio.get_running_loop().time() + 30,
        stop=asyncio.Event(),
    )

    assert git(root, "rev-parse", "HEAD", cwd=space.root) == upstream
    assert (space.root / "data").read_text() == "original\n"
    assert first == initial.rev == upstream
    assert second != first
    assert second == git(root, "rev-parse", "HEAD", cwd=path)
    assert unavailable is None
    assert before == git(root, "show-ref", cwd=path)


@pytest.mark.asyncio
async def test_live_handoff_command_and_review(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    _, request = checkout(root)
    ready = root / "verification-ready"
    release = root / "verification-release"
    os.mkfifo(ready, 0o600)
    os.mkfifo(release, 0o600)
    config = {
        "site": {
            "path": str(root / "demo"),
            "refs": ["HEAD"],
            "commands": {
                "suite": {
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; "
                        "assert Path('data').read_text()=='tested'; "
                        "import sys; open(sys.argv[1],'w').write('R'); "
                        "assert open(sys.argv[2]).read(1)=='Y'; print('PASS')",
                        str(ready),
                        str(release),
                    ],
                    "max_timeout_seconds": 600,
                }
            },
        }
    }
    repositories = PersonalRepositories.configured(
        json.dumps(config), "/usr/bin:/bin", root
    )
    graph = storage_dir / "graph.py"
    graph.write_text(source())
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph)
    submission = DeployRequest(
        graph="repair", ir=OpaqueObject(compiled.document), resources=()
    )
    turns: list[str] = []
    workspaces: list[Path] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()

    def edit(workspace: AgentWorkspace) -> None:
        if not workspaces:
            (workspace.root / "data").write_text("tested")
            git(root, "commit", "-am", "next", cwd=root / "demo")
        workspaces.append(workspace.root)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"tested":true}'] * 2,
        turns,
        delivered,
        projects=repositories,
        edit=edit,
    )
    app = service.application(preparer)
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    ready_fd = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
    release_fd = os.open(release, os.O_RDWR | os.O_NONBLOCK)
    loop.add_reader(ready_fd, started.set)

    async def current_lease() -> datetime:
        async with database.read_transaction() as reader:
            lease = (
                await reader.execute(
                    select(attempt.c.lease_until).where(attempt.c.status == "claimed")
                )
            ).scalar_one()
            assert isinstance(lease, datetime)
            return lease

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            run = (await cli.trigger("default", "repair", pinned, "first")).response
            assert isinstance(run, AcceptedRun)
            async with running_worker(service), asyncio.timeout(90):
                claims: list[WorkerClaim] = []
                active = None
                initial = renewed = clock.now()
                for stage in range(3):
                    if stage == 1:
                        await started.wait()
                        loop.remove_reader(ready_fd)
                        assert os.read(ready_fd, 1) == b"R"
                        active = await cli.prune_worktrees()
                        initial = await current_lease()
                        clock.moment += timedelta(seconds=10)
                        async with asyncio.timeout(15):
                            while (renewed := await current_lease()) == initial:
                                await asyncio.sleep(0.05)
                        os.write(release_fd, b"Y")
                    item = await delivered.get()
                    claims.append(item)
                    async with database.read_transaction() as reader:
                        state = (
                            await reader.execute(
                                select(attempt.c.status, attempt.c.error).where(
                                    attempt.c.id == item.attempt_id
                                )
                            )
                        ).one()
                    assert state[0] == "succeeded", state
            result = (await cli.get_run_result("default", run.run_id)).response
            reviewed = (workspaces[1] / "data").read_text()
            recent = await cli.prune_worktrees(older_than_seconds=1)
            preview = await cli.prune_worktrees(dry_run=True)
            present = all(space.is_dir() for space in workspaces)
            removed = await cli.prune_worktrees()
            repeated = await cli.prune_worktrees()
            saved = (await cli.get_run_result("default", run.run_id)).response
            async with database.transaction() as writer:
                await writer.execute(
                    update(attempt_patch_payload)
                    .where(attempt_patch_payload.c.attempt_id == claims[0].attempt_id)
                    .values(payload=b"corrupt")
                )
            with pytest.raises(ApiError) as refusal:
                await cli.get_run_result("default", run.run_id)
    finally:
        loop.remove_reader(ready_fd)
        os.close(ready_fd)
        os.close(release_fd)
        await database.close_sqlite_serving()

    assert active is not None
    assert active.response.worktrees == 0
    assert renewed == initial + timedelta(seconds=10)
    assert refusal.value.status == 503
    assert refusal.value.code == "API011"
    assert result.output == saved.output == {"tested": True}
    assert [item.resolved_rev for item in claims] == [request.rev] * 3
    assert len(set(workspaces)) == 2
    assert reviewed == "tested"
    assert "PASS" in turns[1]
    assert recent.response.worktrees == repeated.response.worktrees == 0
    assert preview.response.worktrees == removed.response.worktrees == 3
    assert present
    assert not any(
        space.exists() or space.with_suffix(".patch").exists() for space in workspaces
    )
    assert (root / "demo" / "private").read_text() == "left in the source checkout"
    assert "refs/heads/kora/" not in git(root, "show-ref", cwd=root / "demo")


@pytest.mark.asyncio
async def test_moving_head_retry_and_new_run(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    _, request = checkout(root)
    config = {"site": {"path": str(root / "demo"), "refs": ["HEAD", "missing"]}}
    repositories = PersonalRepositories.configured(
        json.dumps(config), "/usr/bin:/bin", root
    )
    graph = storage_dir / "retry.py"
    graph.write_text(
        graph_source("codex", {"repo": "site", "rev": "HEAD"})
        .replace("from kora.graph", "from kora.policy import Retry\nfrom kora.graph")
        .replace(
            "output_schema=Status,",
            "output_schema=Status, retry=Retry(max_attempts=2),",
        )
    )
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph)
    submission = DeployRequest(
        graph="repair", ir=OpaqueObject(compiled.document), resources=()
    )
    turns: list[str] = []
    workspaces: list[Path] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()

    def advance(workspace: AgentWorkspace) -> None:
        if not workspaces:
            git(root, "commit", "-am", "next", cwd=root / "demo")
        workspaces.append(workspace.root)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ["{}", '{"tested":true}', '{"tested":true}'],
        turns,
        delivered,
        projects=repositories,
        edit=advance,
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            async with running_worker(service), asyncio.timeout(90):
                await cli.trigger("default", "repair", pinned, "first")
                first = await delivered.get()
                retry = await delivered.get()
                await cli.trigger("default", "repair", pinned, "second")
                second = await delivered.get()
                graph.write_text(
                    graph_source("codex", {"repo": "site", "rev": "missing"})
                )
                broken = compile_graph(graph)
                assert isinstance(broken, CompiledGraph)
                bad = (
                    await cli.deploy(
                        "default",
                        DeployRequest(
                            graph="repair",
                            ir=OpaqueObject(broken.document),
                            resources=(),
                        ),
                    )
                ).response
                await cli.trigger(
                    "default",
                    "repair",
                    TriggerRequest(
                        params=OpaqueObject({}), graph_version=bad.graph_version_id
                    ),
                    "missing",
                )
                unavailable = await delivered.get()
                events = (
                    await cli.list_run_events("default", "run_" + unavailable.run_id)
                ).response.items
                async with database.read_transaction() as reader:
                    failure = (
                        await reader.execute(
                            select(attempt.c.status, attempt.c.error).where(
                                attempt.c.id == unavailable.attempt_id
                            )
                        )
                    ).one()
    finally:
        await database.close_sqlite_serving()

    assert first.run_id == retry.run_id != second.run_id
    assert first.resolved_rev == retry.resolved_rev == request.rev
    assert (
        second.resolved_rev
        == git(root, "rev-parse", "HEAD", cwd=root / "demo")
        != request.rev
    )
    assert len(set(workspaces)) == 3
    assert [(path / "data").read_text() for path in workspaces] == [
        "original\n",
        "original\n",
        "personal change\n",
    ]
    assert unavailable.resolved_rev is None
    assert failure[0] == "failed"
    assert any(item.reason == "workspace_unavailable" for item in events)


@pytest.mark.parametrize(
    "ref",
    [
        "-option",
        "a..b",
        "refs/tags/x",
        "HEAD~2",
        "bad ref",
        "x/**",
        "x[abc]",
        "a.lock",
        "@{1}",
        "a\\nb",
    ],
)
def test_invalid_ref_names_are_not_grants(ref: str) -> None:
    grant: JsonObject = {"refs": [ref]}

    with pytest.raises(ValueError, match="Invalid repository ref"):
        repository_grant("site", grant, team=False)

    assert not revision_name(ref)


def test_profiles_and_personal_literals_require_separate_authorization() -> None:
    entry: JsonObject = {
        "refs": ["HEAD"],
        "commands": {"suite": {"argv": ["pytest", "-q"], "max_timeout_seconds": 300}},
    }
    personal = repository_grant(
        "site", {"refs": ["HEAD"], "commands": True}, team=False
    )
    team = repository_grant("site", entry, team=True)
    request: JsonObject = {
        "workspace": {"repo": "site", "rev": "HEAD"},
        "timeout_seconds": 300,
        "cmd": ["kora-profile", "suite"],
    }
    literal: JsonObject = {**request, "cmd": ["pytest", "-q"]}

    profile = authorize_command(request, (team,), team=True)
    direct = authorize_command(literal, (personal,), team=False)

    assert profile.argv == direct.argv == ("pytest", "-q")
    with pytest.raises(ValueError, match="Command not authorized"):
        authorize_command(literal, (team,), team=True)
    with pytest.raises(ValueError, match="Command not authorized"):
        authorize_command({**request, "timeout_seconds": 301}, (team,), team=True)
    with pytest.raises(ValueError, match="Invalid command profiles"):
        repository_grant("site", {"refs": ["HEAD"], "commands": True}, team=True)
    with pytest.raises(ValueError, match="Use a direct executable"):
        command_argv(["/bin/sh", "-c", "pytest"])


@pytest.mark.parametrize("interrupt", ["cancel", "stop", "timeout"])
def test_trusted_command_retires_process_group(tmp_path: Path, interrupt: str) -> None:
    root = tmp_path.resolve()
    repositories, project = checkout(root)
    closure = local_closure(root)
    loop = WriterCutoffLoop()
    ready = root / "ready"
    os.mkfifo(ready, 0o600)
    stop = asyncio.Event()
    config = OpaqueObject(
        {
            "workspace": {"repo": "site", "rev": project.rev},
            "cmd": ["kora-profile", "test"],
            "timeout_seconds": 300,
        }
    )
    worker = WorkerClaim.model_construct(
        attempt_id=ATTEMPT, resolved_rev=project.rev, resolved_config=config
    )
    command = CommandProfile(
        "test",
        (
            sys.executable,
            "-c",
            "import signal, sys; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            "open(sys.argv[1],'w').write('R'); signal.pause()",
            str(ready),
        ),
        300,
    )

    async def exercise() -> None:
        fd = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
        started = asyncio.Event()
        loop.add_reader(fd, started.set)
        deadline = loop.time() + 300
        task = asyncio.create_task(
            run_trusted(worker, command, {}, repositories, deadline, stop, closure)
        )
        try:
            await asyncio.wait_for(started.wait(), 30)
            assert os.read(fd, 1) == b"R"
            if interrupt == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif interrupt == "timeout":
                loop.advance_to(deadline)
                with pytest.raises(CommandTimeout):
                    await task
            else:
                stop.set()
                with pytest.raises(ReportProcessError):
                    await task
        finally:
            loop.remove_reader(fd)
            os.close(fd)
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())

    assert closure.evidence is not None
    assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert closure.evidence.runtime.scope == EvidenceScope.LEADER_GROUP


def test_log_tail_is_bounded_utf8_and_redacted() -> None:
    tail = CommandTail()

    tail.append(
        ("Ж" * 60000 + " Authorization: Bearer private-value token=hidden").encode()
        + bytes([255])
    )
    value = tail.text()

    assert len(value.encode()) <= 32768
    assert "hidden" not in value
    assert "private-value" not in value
    assert "[redacted]" in value


@pytest.mark.asyncio
async def test_prune_skips_user_worktrees_even_with_matching_names(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    repositories, request = checkout(root)
    repo = repositories.repositories[0]
    lookalike = repo.parent / ("kora-" + ATTEMPT)
    lookalike.parent.mkdir(mode=0o700, parents=True)
    git(
        root,
        "worktree",
        "add",
        "-b",
        "kora/" + ATTEMPT,
        str(lookalike),
        request.rev,
        cwd=repo.source,
    )
    file = lookalike / "user-data"
    file.write_text("mine")

    cleaned = await repositories.prune(
        request.repo, request.rev, request.rev, ATTEMPT, None, False
    )

    assert not cleaned
    assert file.read_text() == "mine"
    assert git(root, "rev-parse", "kora/" + ATTEMPT, cwd=repo.source) == request.rev


@pytest.mark.asyncio
async def test_literal_registered_command_with_output_file(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    _, project = checkout(root)
    repositories = PersonalRepositories.configured(
        json.dumps(
            {"site": {"path": str(root / "demo"), "refs": ["HEAD"], "commands": True}}
        ),
        "/usr/bin:/bin",
        root,
    )
    graph = storage_dir / "command.py"
    script = "import json; json.dump(dict(tested=True),open('report.json','w'))"
    graph.write_text(
        graph_source("codex", None).split("    change =")[0]
        + f"""
    verify = node.command(
        "verify",cmd=[{sys.executable!r},"-c",{script!r}],workspace=("site","HEAD"),
        output_file="report.json",output_schema=Status,
    )
"""
    )
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph), compiled
    submission = DeployRequest(
        graph="repair", ir=OpaqueObject(compiled.document), resources=()
    )
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        [],
        delivered,
        projects=repositories,
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            run = (await cli.trigger("default", "repair", pinned, "first")).response
            assert isinstance(run, AcceptedRun)
            async with running_worker(service):
                worker = await asyncio.wait_for(delivered.get(), 40)
            result = (await cli.get_run_result("default", run.run_id)).response
    finally:
        await database.close_sqlite_serving()

    assert worker.resolved_config["workspace"] == {"repo": "site", "rev": "HEAD"}
    assert worker.resolved_config["timeout_seconds"] == 90
    assert result.output["passed"] is True
    assert result.output["base_commit"] == project.rev
    assert result.output["change_commit"] is None
    assert result.output["patch_sha256"] is None
    assert result.output["output"] == {"tested": True}


@pytest.mark.asyncio
async def test_concurrent_first_time_bare_mirror_init_resolves_cleanly(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    _, project = checkout(root)
    origin = root / "origin.git"
    git(root, "clone", "--bare", str(root / "demo"), str(origin))
    git(root, "remote", "add", "origin", str(origin), cwd=root / "demo")
    git(root, "fetch", "origin", cwd=root / "demo")
    repositories = PersonalRepositories.configured(
        json.dumps(
            {
                "site": {
                    "path": str(root / "demo"),
                    "refs": ["origin/master"],
                    "upstream": {"remote": "origin"},
                }
            }
        ),
        "/usr/bin:/bin",
        root / "state",
    )

    repo = repositories.repositories[0]

    first, second = await asyncio.gather(
        repo.resolve("origin/master"),
        repo.resolve("origin/master"),
    )

    assert first == second == project.rev


def test_trusted_command_budget_above_default_stall_limit_is_not_clamped() -> None:
    from kora.models.worker_claims import ClaimExecutionContext
    from kora.standalone.team_http_worker_loop import compute_budget

    claim = WorkerClaim.model_construct(
        attempt_id=ATTEMPT,
        execution_context=ClaimExecutionContext.model_construct(kind="command"),
        resolved_config=OpaqueObject(
            {
                "cmd": ["kora-profile", "test"],
                "timeout_seconds": 1200,
                "workspace": {"repo": "site", "rev": "HEAD"},
            }
        ),
    )

    budget = compute_budget(claim, 120.0, "900000000", renewable=True)

    assert budget == 1200.0


@pytest.mark.asyncio
async def test_command_profile_branch_select_whole_report_retry_and_cancel(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    _, _ = checkout(root)
    counter = root / "attempts.count"
    started_flag = root / "slow.started"
    stdout_marker = "PRIVATE_COMMAND_STDOUT_LINE_"
    retry_script = (
        f"from pathlib import Path; import sys; "
        f"p = Path({str(counter)!r}); "
        f"n = int(p.read_text()) if p.exists() else 0; "
        f"p.write_text(str(n + 1)); "
        f"sys.exit(1) if n == 0 else print({stdout_marker!r} * 220)"
    )
    ok_script = f"print({stdout_marker!r} * 220)"
    slow_script = (
        f"from pathlib import Path; import signal; "
        f"Path({str(started_flag)!r}).write_text('ready'); "
        f"signal.pause()"
    )
    repositories = PersonalRepositories.configured(
        json.dumps(
            {
                "site": {
                    "path": str(root / "demo"),
                    "refs": ["HEAD"],
                    "commands": {
                        "suite": {
                            "argv": [sys.executable, "-c", retry_script],
                            "max_timeout_seconds": 90,
                        },
                        "whole": {
                            "argv": [sys.executable, "-c", ok_script],
                            "max_timeout_seconds": 90,
                        },
                        "slow": {
                            "argv": [sys.executable, "-c", slow_script],
                            "max_timeout_seconds": 90,
                        },
                        "tests": {
                            "argv": [sys.executable, "-c", "print('kept')"],
                            "max_timeout_seconds": 90,
                        },
                        "fallback": {
                            "argv": [sys.executable, "-c", "print('rejected')"],
                            "max_timeout_seconds": 90,
                        },
                    },
                }
            }
        ),
        "/usr/bin:/bin",
        root,
    )
    select_graph = storage_dir / "select_branch.py"
    select_graph.write_text(
        """from pydantic import BaseModel

from kora.graph import Input, Runtime, branch, graph, node, select
from kora.harness import Codex
from kora.policy import Retry, RetryOn


class Verdict(BaseModel):
    kept: bool


@graph(namespace="default", runtime=Runtime.LOCAL)
def release_select() -> None:
    check = node.command(
        "check",
        repo="site",
        rev="HEAD",
        profile="suite",
        retry=Retry(max_attempts=2, retry_on=[RetryOn.COMMAND_FAILED]),
    )
    keep = node.agent(
        "keep",
        harness=Codex(),
        prompt="Confirm status.",
        inputs=[Input("ok", select(check.report, "passed"))],
        output_schema=Verdict,
    )
    reject = node.command("reject", repo="site", rev="HEAD", profile="fallback")
    branch(
        "dispatch",
        inputs=[
            Input("ok", select(check.report, "passed")),
            Input("code", select(check.report, "exit_code")),
        ],
        when="inputs.ok && inputs.code == 0",
        then=keep,
        otherwise=reject,
    )
"""
    )
    whole_graph = storage_dir / "whole_branch.py"
    whole_graph.write_text(
        """from kora.graph import Input, Runtime, branch, graph, node


@graph(namespace="default", runtime=Runtime.LOCAL)
def release_whole() -> None:
    check = node.command("check", repo="site", rev="HEAD", profile="whole")
    keep = node.command("keep", repo="site", rev="HEAD", profile="tests")
    reject = node.command("reject", repo="site", rev="HEAD", profile="fallback")
    branch(
        "dispatch",
        inputs=[Input("check", check.report)],
        when="inputs.check.passed && inputs.check.exit_code == 0",
        then=keep,
        otherwise=reject,
    )
"""
    )
    cancel_graph = storage_dir / "cancel_branch.py"
    cancel_graph.write_text(
        """from kora.graph import Input, Runtime, branch, graph, node, select


@graph(namespace="default", runtime=Runtime.LOCAL)
def release_cancel() -> None:
    check = node.command("check", repo="site", rev="HEAD", profile="slow")
    keep = node.command("keep", repo="site", rev="HEAD", profile="tests")
    reject = node.command("reject", repo="site", rev="HEAD", profile="fallback")
    branch(
        "dispatch",
        inputs=[Input("ok", select(check.report, "passed"))],
        when="inputs.ok",
        then=keep,
        otherwise=reject,
    )
"""
    )
    compiled_select = compile_graph(select_graph)
    compiled_whole = compile_graph(whole_graph)
    compiled_cancel = compile_graph(cancel_graph)
    assert isinstance(compiled_select, CompiledGraph), compiled_select
    assert isinstance(compiled_whole, CompiledGraph), compiled_whole
    assert isinstance(compiled_cancel, CompiledGraph), compiled_cancel

    turns: list[str] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"kept":true}'],
        turns,
        delivered,
        projects=repositories,
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()

            async def deploy_and_trigger(
                name: str, compiled: CompiledGraph, key: str
            ) -> AcceptedRun:
                version = (
                    await cli.deploy(
                        "default",
                        DeployRequest(
                            graph=name,
                            ir=OpaqueObject(compiled.document),
                            resources=(),
                        ),
                    )
                ).response
                accepted = (
                    await cli.trigger(
                        "default",
                        name,
                        TriggerRequest(
                            params=OpaqueObject({}),
                            graph_version=version.graph_version_id,
                        ),
                        key,
                    )
                ).response
                assert isinstance(accepted, AcceptedRun)
                return accepted

            async def wait_for_event(run_id: str, kind: str) -> tuple[RunEvent, ...]:
                while True:
                    items = (
                        await cli.list_run_events("default", run_id)
                    ).response.items
                    if any(item.kind == kind for item in items):
                        return items
                    await asyncio.sleep(0.05)

            async with running_worker(service), asyncio.timeout(90):
                run_select = await deploy_and_trigger(
                    "release_select", compiled_select, "select-run"
                )
                for _ in range(3):
                    await delivered.get()
                select_events = await wait_for_event(run_select.run_id, "run.succeeded")
                select_result = (
                    await cli.get_run_result("default", run_select.run_id)
                ).response

                run_whole = await deploy_and_trigger(
                    "release_whole", compiled_whole, "whole-run"
                )
                for _ in range(2):
                    await delivered.get()
                whole_events = await wait_for_event(run_whole.run_id, "run.succeeded")
                whole_result = (
                    await cli.get_run_result("default", run_whole.run_id)
                ).response

                run_cancel = await deploy_and_trigger(
                    "release_cancel", compiled_cancel, "cancel-run"
                )
                while not started_flag.exists():
                    await asyncio.sleep(0.05)
                preview = (
                    await cli.preview_run_cancellation("default", run_cancel.run_id)
                ).response
                await cli.cancel_run(
                    "default",
                    run_cancel.run_id,
                    CancelRunRequest(revision=preview.revision),
                )
                await delivered.get()
                cancel_events = await wait_for_event(run_cancel.run_id, "run.cancelled")
            async with database.read_transaction() as reader:
                cancelled_attempts = list(
                    (
                        await reader.scalars(
                            select(node_instance.c.node_path)
                            .join(
                                attempt,
                                attempt.c.node_instance_id == node_instance.c.id,
                            )
                            .where(
                                node_instance.c.run_id
                                == run_cancel.run_id.removeprefix("run_")
                            )
                        )
                    ).all()
                )
    finally:
        await database.close_sqlite_serving()

    assert counter.read_text() == "2"
    assert select_result.output == {"kept": True}
    assert any(
        item.kind == "branch.selected" and item.selected_targets == ("keep",)
        for item in select_events
    )
    assert any(
        item.kind == "node.skipped" and item.node_path == "reject"
        for item in select_events
    )
    assert len(turns) == 1
    assert stdout_marker not in turns[0]
    assert whole_result.output["passed"] is True
    assert any(
        item.kind == "branch.selected" and item.selected_targets == ("keep",)
        for item in whole_events
    )
    assert any(
        item.kind == "node.skipped" and item.node_path == "reject"
        for item in whole_events
    )
    assert not any(item.kind == "branch.selected" for item in cancel_events)
    assert not any(
        item.node_path in ("keep", "reject")
        and (
            item.kind in ("node.queued", "node.running")
            or item.kind.startswith("attempt.")
        )
        for item in cancel_events
    )
    assert cancelled_attempts == ["check"]
