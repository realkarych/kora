import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    attempt_dispatcher,
    fan_out_item,
    graph_state_entry,
    personal_notification_delivery,
)
from kora.graph import CompiledGraph, compile_graph
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTraceTurnsResponse,
)
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import CancelRunRequest
from kora.models.run_review import Assessment, ReviewCommand, ReviewReceipt
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.publisher.offline import Simulation
from kora.protocols.publisher import GitHubIssueTarget
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_repositories import PersonalRepositories
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import running_worker
from tests.api.personal_wave2_support import LOOP
from tests.api.support import lifespan
from tests.api.test_personal_publication import Tracker, action, fixture, submission
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.cli.test_video_modes import source as video_source
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.plugins.harness.codex.test_native_video import (
    INSPECTION_FAILURES,
    INSPECTION_SNAPSHOTS,
    ISOLATED_FAILURES,
    NATIVE_TURN_START,
    isolation_refusal_script,
)
from tests.plugins.harness.codex.test_selected_startup import PRIVATE_CANARY
from tests.plugins.harness.test_coding_media import JPEG_FRAME
from tests.plugins.harness.test_video import VIDEO
from tests.plugins.publisher.test_live import ISSUE, PAT, PR, ROOT
from tests.plugins.vcs.git_support import git
from tests.plugins.vcs.test_personal_worktree import checkout
from tests.support.github_host import Reply, response

__all__ = ["api_capture", "preparer", "storage_dir"]
GRAPHS = Path(__file__).resolve().parents[2] / "infra" / "graphs"
LABELS = ("type:enhancement", "type:design")


def definition(name: str) -> DeployRequest:
    result = compile_graph(GRAPHS / name / "graph.py")
    assert isinstance(result, CompiledGraph), result
    return DeployRequest(graph=name, ir=OpaqueObject(result.document), resources=())


async def start_run(
    client: KoraClient,
    name: str,
    key: str,
    params: JsonObject,
    *,
    target: str | None = None,
    fails: bool = False,
) -> str:
    request = (
        TriggerRequest(params=OpaqueObject(params))
        if target is None
        else TriggerRequest(params=OpaqueObject(params), rotation_target_id=target)
    )
    start = (await client.trigger("default", name, request, key)).response
    assert isinstance(start, AcceptedRun)
    async with asyncio.timeout(240):
        while True:
            events = (
                await client.list_run_events("default", start.run_id)
            ).response.items
            status = next(
                (
                    item.kind
                    for item in events
                    if item.kind in ("run.succeeded", "run.failed")
                ),
                None,
            )
            if status:
                assert status == ("run.failed" if fails else "run.succeeded"), [
                    (item.kind, item.node_path, item.reason) for item in events
                ]
                return start.run_id
            await asyncio.sleep(0.5)


async def _assess(client: KoraClient, run_id: str, expected: str) -> Assessment:
    command = ReviewCommand.model_validate(
        {
            "key": "recipe-check",
            "operation": {
                "action": "assess",
                "task_id": "sample",
                "expected": expected,
                "judge": False,
            },
        }
    )
    receipt = (await client.review_run("default", run_id, command)).response
    assert isinstance(receipt, ReviewReceipt)
    assert receipt.entry is not None
    assert receipt.entry.assessment is not None
    return receipt.entry.assessment


def project(root: Path) -> PersonalRepositories:
    checkout(root)
    repo = root / "demo"
    git(root, "branch", "-M", "master", cwd=repo)
    profile = {
        "argv": [sys.executable, "-c", "assert open('data').read()!='bad'"],
        "max_timeout_seconds": 1200,
    }
    return PersonalRepositories.configured(
        json.dumps(
            {
                "project": {
                    "path": str(repo),
                    "refs": ["master"],
                    "commands": {"verify_change": profile},
                }
            }
        ),
        "/usr/bin:/bin",
        root,
    )


@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
def test_coding_recipes_publish_the_reviewed_change_and_full_report(
    graph_name: str,
) -> None:
    request = definition(graph_name)

    nodes = child(request.ir, "graph", "nodes")
    publish = child(nodes, "publish", "inputs")
    edit = child(nodes, "edit", "inputs")
    review = child(nodes, "review", "inputs")

    for step in ("audit", "refute", "edit", "review"):
        assert child(nodes, step, "inputs", "scope") == {
            "type": "StructuredOutput",
            "from": "$params",
        }
    assert (
        edit["proof"]
        == review["proof"]
        == {
            "type": "StructuredOutput",
            "from": "refute",
            "output": "summary",
        }
    )
    assert child(nodes, "verify", "config")["cmd"] == ["kora-profile", "verify_change"]
    assert child(nodes, "verify", "config")["timeout_seconds"] == 1200
    assert publish["change"] == {"type": "VcsRef", "from": "edit", "output": "change"}
    assert review["tests_passed"] == child(nodes, "approved", "inputs", "tests_passed")
    assert review["tests_passed"] == {
        "type": "StructuredOutput",
        "from": "verify",
        "output": "report",
        "path": "passed",
    }
    assert publish["verification"] == {
        "type": "StructuredOutput",
        "from": "verify",
        "output": "report",
    }
    assert publish["review"] == {
        "type": "StructuredOutput",
        "from": "review",
        "output": "summary",
    }


@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
def test_coding_recipes_fit_explicit_codex_overrides_within_token_limit(
    graph_name: str,
    tmp_path: Path,
) -> None:
    source = (GRAPHS / graph_name / "graph.py").read_text(encoding="utf-8")
    overridden = source.replace(
        "from kora.harness import Codex",
        "from kora.harness import GPT_5_4, HIGH, Codex",
    ).replace(
        "Codex()",
        "Codex(model=GPT_5_4, effort=HIGH, temperature=0.2, "
        'disabled_features=["plugins", "apps"])',
    )
    path = tmp_path / "graph.py"
    path.write_text(overridden, encoding="utf-8")

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph), result


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
async def test_coding_recipes_deduplicate_verified_patches(
    graph_name: str,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    projects = project(root)
    repo = root / "demo"
    initial = git(root, "rev-parse", "HEAD", cwd=repo)
    request = definition(graph_name)
    turns: list[str] = []
    workspaces: list[AgentWorkspace] = []
    commits: list[str] = []
    patches: list[Path] = []
    phase = "bad"
    evidence = "unused"
    counterexample = "independent boundary case"
    scope: JsonObject = {"focus": "parsers"}

    def answer(prompt: str) -> tuple[str, None]:
        workspace = workspaces[-1].root
        commits.append(git(root, "rev-parse", "HEAD", cwd=workspace))
        if len(commits) == 1:
            git(root, "commit", "--allow-empty", "-m", "advance", cwd=repo)
            return "{}", None
        if prompt.startswith("Audit"):
            return json.dumps({"evidence": evidence, "verdict": "confirm"}), None
        if prompt.startswith("Independently"):
            return json.dumps({"evidence": counterexample, "verdict": "confirm"}), None
        if prompt.startswith("Implement"):
            (workspace / "data").write_text(phase)
            patches.append(workspace.with_suffix(".patch"))
        if prompt.startswith("Review"):
            assert (workspace / "data").read_text() == phase
            if phase == "withheld":
                return '{"evidence":"regression","verdict":"decline"}', None
        return '{"evidence":"confirmed","verdict":"confirm"}', None

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answer,
        turns,
        asyncio.Queue(),
        projects=projects,
        edit=workspaces.append,
    )

    try:
        with fixture(root, PR, api_capture) as (host, binding):
            service.bindings[PR.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                await client.deploy("default", request)
                bad = await start_run(client, request.graph, "bad", scope, fails=True)
                events = (await client.list_run_events("default", bad)).response.items
                failed_writes = len(host.writes)
                phase = "good"
                head = git(root, "rev-parse", "HEAD", cwd=repo)
                first = await start_run(client, request.graph, "good", scope)
                created = await action(client, first)
                writes = len(host.writes)
                git(root, "commit", "--allow-empty", "-m", "next", cwd=repo)
                other = git(root, "rev-parse", "HEAD", cwd=repo)
                evidence = "no callers found"
                second = await start_run(client, request.graph, "repeat", scope)
                reused = await action(client, second)
                repeat_writes = len(host.writes)
                phase = "other"
                third = await start_run(client, request.graph, "different", scope)
                distinct = await action(client, third)
                phase = "withheld"
                rejected = await start_run(client, request.graph, "withheld", scope)
                note = (await client.get_run_result("default", rejected)).response
                actions = (await client.list_run_actions("default", rejected)).response
    finally:
        await database.close_sqlite_serving()

    assert len(commits) == 20
    assert commits[:4] == [initial] * 4
    assert commits[4:8] == [head] * 3 + [created.bound_commit_sha]
    assert commits[8:12] == [other] * 3 + [reused.bound_commit_sha]
    assert commits[12:16] == [other] * 3 + [distinct.bound_commit_sha]
    assert commits[16:19] == [other] * 3
    assert commits[19] != other
    assert len({initial, head, other}) == 3
    assert any(e.node_path == "verify" and e.kind == "attempt.failed" for e in events)
    assert failed_writes == 0
    audits = [prompt for prompt in turns if prompt.startswith("Audit")]
    refutes = [prompt for prompt in turns if prompt.startswith("Independently")]
    edits = [prompt for prompt in turns if prompt.startswith("Implement")]
    reviews = [prompt for prompt in turns if prompt.startswith("Review")]
    assert (len(audits), len(refutes), len(edits), len(reviews)) == (6, 5, 5, 4)
    for prompt in (*audits, *refutes, *edits, *reviews):
        data = ObjectReader(prompt.rsplit("\n", 1)[-1]).object()
        bound_scope = child(data, "scope")
        assert bound_scope["focus"] == "parsers"
        assert ("_rotation" in bound_scope) is (graph_name == "component_hardening")
    for prompt in (*edits, *reviews):
        data = ObjectReader(prompt.rsplit("\n", 1)[-1]).object()
        assert data["proof"] == {"verdict": "confirm", "evidence": counterexample}
    for prompt in reviews:
        data = ObjectReader(prompt.rsplit("\n", 1)[-1]).object()
        assert data["tests_passed"] is True
        assert "stdout_tail" not in prompt
        assert "stderr_tail" not in prompt
    assert "unused" in reviews[0]
    assert "no callers found" in reviews[1]
    assert "no callers found" in reviews[2]
    _, original, repeat, different, _ = [path.read_bytes() for path in patches]
    assert original == repeat != different
    assert created.dedup_key == reused.dedup_key == sha256(original).hexdigest()
    assert distinct.dedup_key == sha256(different).hexdigest()
    assert distinct.dedup_key != created.dedup_key
    assert created.number == reused.number == 7
    assert created.publication_status == distinct.publication_status == "published"
    assert reused.publication_status == "reused"
    assert reused.deduplicated
    assert reused.observed_head_sha == created.bound_commit_sha
    assert reused.bound_commit_sha != reused.observed_head_sha
    assert repeat_writes == writes
    assert distinct.number == 8
    drafts = [body for path, body in host.writes if path == ROOT + "/pulls"]
    assert [body["draft"] for body in drafts] == [True, True]
    assert drafts[0]["head"] != drafts[1]["head"]
    assert note.output == {"reason": "regression"}
    assert not actions.items


@pytest.mark.asyncio
async def test_component_hardening(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("component_hardening")
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [
            '{"evidence":"candidate","verdict":"confirm"}',
            '{"verdict":"decline","evidence":"none"}',
        ]
        * 5,
        turns,
        asyncio.Queue(),
        projects=project(root),
        edit=lambda _: None,
    )
    order: list[str] = []
    actions: list[object] = []

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            preflight = await client.preflight("default", request)
            before = await client.get_rotation("default", request.graph)
            for index, target in enumerate((None, "cli", None, None, None)):
                run = await start_run(
                    client, request.graph, f"run-{index}", {}, target=target
                )
                snapshot = await client.get_rotation("default", request.graph)
                order.append(str(snapshot.document["next_target_id"]))
                actions.extend(
                    (await client.list_run_actions("default", run)).response.items
                )
    finally:
        await database.close_sqlite_serving()

    assert not preflight.response.installation.valid
    assert before.document["selection_count"] == 0
    assert order == ["ui", "ui", "cli", "api", "ui"]
    assert not actions
    assert len(turns) == 10
    for audit_prompt, refute_prompt, component in zip(
        turns[::2], turns[1::2], ("api", "cli", "ui", "cli", "api"), strict=True
    ):
        assert f'"id":"{component}"' in audit_prompt
        assert f'"id":"{component}"' in refute_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
async def test_coding_recipes_finish_cleanly_when_edit_declines_change(
    graph_name: str,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    checkout(root)
    repo = root / "demo"
    git(root, "branch", "-M", "master", cwd=repo)
    initial_data = (repo / "data").read_text()
    suite_profile = {
        "argv": [
            sys.executable,
            "-c",
            f"assert open('data').read() != {initial_data!r}",
        ],
        "max_timeout_seconds": 1200,
    }
    projects = PersonalRepositories.configured(
        json.dumps(
            {
                "project": {
                    "path": str(repo),
                    "refs": ["master"],
                    "commands": {"verify_change": suite_profile},
                }
            }
        ),
        "/usr/bin:/bin",
        root,
    )
    request = definition(graph_name)
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [
            '{"evidence":"confirmed candidate","verdict":"confirm"}',
            '{"evidence":"looks real","verdict":"confirm"}',
            '{"evidence":"leaving tree unchanged","verdict":"decline"}',
        ],
        turns,
        asyncio.Queue(),
        projects=projects,
        edit=lambda _: None,
    )

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            run_id = await start_run(
                client, request.graph, f"no-change-{graph_name}", {}
            )
            positive = await _assess(client, run_id, "confirm")
            events = (await client.list_run_events("default", run_id)).response.items
            result = (await client.get_run_result("default", run_id)).response
            actions = (await client.list_run_actions("default", run_id)).response.items
    finally:
        await database.close_sqlite_serving()

    assert len(turns) == 3
    assert positive.step == "refute"
    assert positive.check == "pass"
    assert result.output == {"reason": "leaving tree unchanged"}
    assert not actions
    assert any(
        e.kind == "branch.selected"
        and e.node_path == "edited"
        and e.selected_targets == ("no_change",)
        for e in events
    )
    assert not any(
        e.node_path in ("verify", "review", "publish", "withheld")
        and e.kind in ("attempt.started", "node.succeeded", "node.failed")
        for e in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_name", ["dead_code", "component_hardening"])
async def test_coding_filters_and_finding_assessments(
    graph_name: str,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition(graph_name)
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [
            '{"evidence":"no problem found","verdict":"decline"}',
            '{"evidence":"redundant guard","verdict":"confirm"}',
            '{"evidence":"required by a fixture","verdict":"decline"}',
        ],
        turns,
        asyncio.Queue(),
        projects=project(root),
        edit=lambda _: None,
    )
    invalid = ({"fokus": "typo"}, {"path": "a" * 1025}, {"focus": "f" * 1025})
    params: JsonObject = {"path": "data", "focus": "guard"}
    failures: list[ApiError] = []

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            for index, value in enumerate(invalid):
                with pytest.raises(ApiError) as refused:
                    await client.trigger(
                        "default",
                        graph_name,
                        TriggerRequest(params=OpaqueObject(value)),
                        f"invalid-{index}",
                    )
                failures.append(refused.value)
            before = (await client.list_runs("default", graph=graph_name)).response
            clean = await start_run(client, graph_name, "clean", {})
            declined = await start_run(client, graph_name, "declined", params)
            missing = await _assess(client, clean, "confirm")
            negative = await _assess(client, declined, "confirm")
            left = (await client.get_run_result("default", clean)).response
            right = (await client.get_run_result("default", declined)).response
            first = (await client.list_run_actions("default", clean)).response
            second = (await client.list_run_actions("default", declined)).response
    finally:
        await database.close_sqlite_serving()

    assert not before.items
    assert [(error.status, error.code) for error in failures] == [(422, "API003")] * 3
    assert left.output == {"reason": "no problem found"}
    assert right.output == {"reason": "required by a fixture"}
    assert not first.items
    assert not second.items
    assert missing.check == "incomplete"
    assert negative.check == "fail"
    assert negative.step == "refute"
    assert len(turns) == 3
    assert [text.split()[0] for text in turns] == ["Audit", "Audit", "Independently"]
    for prompt in turns[1:]:
        scope = child(ObjectReader(prompt.rsplit("\n", 1)[-1]).object(), "scope")
        assert scope["path"] == "data"
        assert scope["focus"] == "guard"
        if graph_name == "component_hardening":
            assert child(scope, "_rotation", "params")["path"] == "web/src"


class LabelTracker(Tracker):
    def get(self, path: str, authorization: str, origin: str) -> Reply:
        if (
            path.startswith(ROOT + "/labels/")
            and (label := unquote(path.rsplit("/", 1)[1])) in LABELS
        ):
            assert authorization == "Bearer " + PAT
            self.reads.append(path)
            return response(200, {"name": label})
        return super().get(path, authorization, origin)

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        result = super().post(path, authorization, payload)
        if path == ROOT + "/issues":
            assert self.issue is not None
            assert payload["labels"] == list(LABELS)
            self.issue["labels"] = [{"name": label} for label in LABELS]
            return response(201, self.issue)
        return result


@pytest.mark.asyncio
async def test_discovery_preflight_requires_media_and_harness(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("video_ideas")
    loop = submission(storage_dir / "loop.py", LOOP, "workflow")
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        [],
        asyncio.Queue(),
        environment={"HOME": str(storage_dir)},
    )
    del service.executables["codex"]

    try:
        async with (
            running_app(service.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            result = (await client.preflight("default", request)).response.installation
            nested = (await client.preflight("default", loop)).response.installation
    finally:
        await database.close_sqlite_serving()

    assert not result.valid
    assert any(
        error.node == "sources" and "KORA_MEDIA_ROOT" in str(error.hint)
        for error in result.errors
    )
    assert any("harness" in str(error.hint) for error in result.errors)
    assert any(
        error.path == ("graph", "subgraphs", "refine_body", "nodes", "seed", "config")
        and "harness" in str(error.hint)
        for error in nested.errors
    )


@pytest.mark.asyncio
async def test_native_video_preflight_checks_literal_formats(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    database = Database(settings, observe_sqlite_serving=True)
    media = storage_dir.resolve() / "media"
    media.mkdir()
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        [],
        asyncio.Queue(),
        environment={"HOME": str(storage_dir), "KORA_MEDIA_ROOT": str(media)},
    )
    executable = storage_dir / "unused"
    executable.write_bytes(b"recorded")
    executable.chmod(0o700)
    names = ("clip.mov", "clip.mkv", "clip.MP4", "clip.webm", "inputs.data.file")
    requests: list[DeployRequest] = []
    for index, name in enumerate(names):
        if not name.startswith("inputs."):
            (media / name).write_bytes(b"offline")
        code = video_source(
            "codex",
            f'media=["{name}"], media_mode=MediaMode.NATIVE, '
            'media_provider="video-understanding", mcp=True',
        )
        requests.append(submission(storage_dir / f"graph{index}.py", code, "repair"))

    try:
        async with (
            running_app(service.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            results = [
                (await client.preflight("default", request)).response.installation
                for request in requests
            ]
    finally:
        await database.close_sqlite_serving()

    assert [result.valid for result in results] == [False, False, True, True, True]
    for result in results[:2]:
        (error,) = result.errors
        assert error.code == "IR028"
        assert "MP4" in str(error.hint)
        assert "WebM" in str(error.hint)


@pytest.mark.parametrize(
    "refusal",
    [
        "missing-ack",
        "same-thread",
        "unsupported",
        "unsupported-exit",
        "history",
        "buffered-history",
        "premature-turn",
        "buffered-command",
        "buffered-message",
        "buffered-completion",
        "turn-command",
        "turn-message",
        "summary-message",
        *INSPECTION_FAILURES,
        *INSPECTION_SNAPSHOTS,
        *ISOLATED_FAILURES,
    ],
)
@pytest.mark.asyncio
async def test_native_isolation_refusal_never_repeats_inspection(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, refusal: str
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    media = storage_dir.resolve() / "media"
    media.mkdir()
    source = media / "clip.mp4"
    source.write_bytes(VIDEO)
    log = storage_dir / "inspections"
    staged: list[Path] = []

    def record(workspace: AgentWorkspace) -> None:
        assert workspace.video
        assert workspace.video.source
        staged.append(workspace.video.source)

    code = "from kora.policy import Retry, RetryOn\n" + video_source(
        "codex",
        'media=["clip.mp4"], media_mode=MediaMode.NATIVE, '
        'media_provider="video-understanding", mcp=True, '
        "retry=Retry(max_attempts=2, retry_on=[RetryOn.HARNESS_ERROR])",
    )
    request = submission(storage_dir / "graph.py", code, "repair")
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ["{}", "{}"],
        [],
        asyncio.Queue(),
        edit=record,
        codex_script=isolation_refusal_script(log, refusal),
        environment={"HOME": str(storage_dir), "KORA_MEDIA_ROOT": str(media)},
    )

    try:
        async with (
            running_app(service.application(preparer)) as url,
            running_worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            await client.deploy("default", request)
            run = await start_run(client, "repair", "refused", {}, fails=True)
            events = (await client.list_run_events("default", run)).response.items
    finally:
        await database.close_sqlite_serving()

    assert len(staged) == 1
    assert log.read_text().splitlines() == [str(staged[0])]
    assert PRIVATE_CANARY not in str(events)
    assert PRIVATE_CANARY not in str(api_capture.finish())
    assert [item.reason for item in events if item.kind == "attempt.failed"] == [
        "config_error"
    ]
    assert not staged[0].exists()
    assert source.read_bytes() == VIDEO


@pytest.mark.asyncio
async def test_cancel_unacknowledged_native_turn_releases_the_only_slot(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    media = storage_dir.resolve() / "media"
    media.mkdir()
    source = media / "clip.mp4"
    source.write_bytes(VIDEO)
    marker = storage_dir / "waiting"
    script = (
        NATIVE_TURN_START
        + f"""
import signal
if not os.path.exists({str(marker)!r}):
    with open({str(marker)!r}, "x") as waiting:
        waiting.write(str(os.getpid()))
    signal.pause()
turn, usage = responses["turn"].splitlines()
respond(14, json.loads(turn)["result"])
print(usage, flush=True)
send("answer")
"""
    )
    code = video_source(
        "codex",
        'media=["clip.mp4"], media_mode=MediaMode.NATIVE, '
        'media_provider="video-understanding", mcp=True',
    )
    request = submission(storage_dir / "graph.py", code, "repair")
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    staged: list[Path] = []

    def record(workspace: AgentWorkspace) -> None:
        assert workspace.video
        assert workspace.video.source
        staged.append(workspace.video.source.parent)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ["{}", '{"tested":true}'],
        [],
        delivered,
        edit=record,
        codex_script=script,
        environment={"HOME": str(storage_dir), "KORA_MEDIA_ROOT": str(media)},
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            running_worker(service),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await client.deploy("default", request)
            first = (
                await client.trigger(
                    "default",
                    "repair",
                    TriggerRequest(params=OpaqueObject({})),
                    "first",
                )
            ).response
            assert isinstance(first, AcceptedRun)
            async with asyncio.timeout(30):
                while not marker.exists() or not marker.stat().st_size:
                    await asyncio.sleep(0.01)
            pid = int(marker.read_text())
            os.kill(pid, 0)
            preview = await client.preview_run_cancellation("default", first.run_id)

            async with asyncio.timeout(10):
                receipt = await client.cancel_run(
                    "default",
                    first.run_id,
                    CancelRunRequest(revision=preview.response.revision),
                )
                cancelled = await delivered.get()
                after = await client.preview_run_cancellation("default", first.run_id)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            async with database.read_transaction() as reader:
                closed = (
                    await reader.execute(
                        select(
                            attempt_dispatcher.c.closed_at,
                            attempt_dispatcher.c.evidence,
                        ).where(attempt_dispatcher.c.attempt_id == cancelled.attempt_id)
                    )
                ).one()
            async with asyncio.timeout(30):
                second = await start_run(client, "repair", "second", {})
                finished = await delivered.get()
    finally:
        await database.close_sqlite_serving()

    assert receipt.response.status == "cancellation_requested"
    assert after.response.run_status == "cancelled"
    assert after.response.outstanding_attempts == 0
    assert closed.closed_at is not None
    assert closed.evidence is not None
    assert first.run_id == "run_" + cancelled.run_id
    assert second == "run_" + finished.run_id
    assert len(staged) == 2
    assert all(not path.exists() for path in staged)
    assert source.read_bytes() == VIDEO


def test_video_ideas_declares_required_channel_directories() -> None:
    path = GRAPHS / "video_ideas" / "graph.py"

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph), compiled
    params = child(compiled.document, "graph", "params")
    assert params["required"] == ["channels"]
    channels = child(params, "properties", "channels")
    assert channels["type"] == "array"
    assert channels["items"] == {"type": "string"}
    assert channels["maxItems"] == 32
    assert '["talks", "demos"]' in str(channels["description"])


@pytest.mark.asyncio
async def test_video_ideas_validates_channels_before_creating_a_run(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    request = definition("video_ideas")
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    media = root / "media"
    media.mkdir()
    for name in ("talks", "demos"):
        (media / name).mkdir()
    for name in ("unused", "ffprobe", "ffmpeg"):
        (root / name).symlink_to(sys.executable)
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        turns,
        asyncio.Queue(),
        projects=PersonalRepositories(search_path=str(root)),
        environment={"KORA_MEDIA_ROOT": str(media), "HOME": str(root)},
    )
    publisher = Simulation(
        GitHubIssueTarget.model_validate(
            ISSUE.model_dump() | {"allowed_labels": LABELS}
        )
    )
    service.bindings[publisher.target.name] = publisher.binding()
    app = service.application(preparer)
    invalid = (
        OpaqueObject(),
        OpaqueObject({"channels": "talks"}),
        OpaqueObject({"channels": [1]}),
        OpaqueObject({"channels": [f"channel-{i}" for i in range(33)]}),
    )
    failures: list[ApiError] = []

    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            await client.deploy("default", request)
            for index, params in enumerate(invalid):
                with pytest.raises(ApiError) as refused:
                    await client.trigger(
                        "default",
                        request.graph,
                        TriggerRequest(params=params),
                        f"bad-{index}",
                    )
                failures.append(refused.value)
            before = (await client.list_runs("default", graph=request.graph)).response
            async with running_worker(service):
                empty = await start_run(
                    client, request.graph, "empty", {"channels": []}
                )
                normal = await start_run(
                    client, request.graph, "normal", {"channels": ["talks", "demos"]}
                )
    finally:
        await database.close_sqlite_serving()

    assert not before.items
    assert all((error.status, error.code) == (422, "API003") for error in failures)
    details = [child(error.body, "error", "details") for error in failures]
    assert [(issue["field_path"], issue["rule"]) for issue in details] == [
        ("params.channels", "required"),
        ("params.channels", "type"),
        ("params.channels[0]", "type"),
        ("params.channels", "maxItems"),
    ]
    assert empty != normal
    assert not turns
    assert not publisher.pages


def _video_claims(
    delivered: asyncio.Queue[WorkerClaim], run_id: str
) -> dict[str, WorkerClaim]:
    claims = [
        claim
        for claim in (delivered.get_nowait() for _ in range(delivered.qsize()))
        if claim.run_id == run_id[4:]
        and (
            claim.resolved_config.get("media_mode") == "frames"
            or claim.node_path == "curate"
        )
    ]
    by_path = {claim.node_path: claim for claim in claims}
    assert len(by_path) == len(claims)
    return by_path


async def _verified_turns_trace(
    client: KoraClient, run_id: str, claim: WorkerClaim
) -> AttemptTraceTurnsResponse:
    page = (
        await client.attempt_trace(
            "default", run_id, "att_" + claim.attempt_id, view="turns"
        )
    ).response
    assert isinstance(page, AttemptTraceTurnsResponse)
    assert page.attempt_id == "att_" + claim.attempt_id
    assert page.node_path == claim.node_path
    assert page.status == "succeeded"
    assert page.availability == "present"
    assert page.turns
    return page


@dataclass(frozen=True)
class VideoTrial:
    client: KoraClient
    database: Database
    host: Tracker
    media: Path
    prompts: list[str]
    staged: list[Path]
    delivered: asyncio.Queue[WorkerClaim]


@asynccontextmanager
async def _video_trial(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    proposals: list[JsonObject],
    *,
    mention: bool = False,
) -> AsyncGenerator[VideoTrial, None]:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    request = definition("video_ideas")
    if mention:
        source = (GRAPHS / "video_ideas" / "graph.py").read_text()
        request = submission(
            root / "notify.py",
            source.replace(
                "notify_inbox=True,", 'notify_inbox=True, notify_mentions=["alice"],'
            ),
            "video_ideas",
        )
    media = root / "media"
    media.mkdir()
    (media / "demo").mkdir()
    (media / "demo" / "clip.mp4").mkdir()
    (media / "demo" / "link.mp4").symlink_to("1.mp4")
    tools = root / "bin"
    tools.mkdir()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    prompts: list[str] = []
    staged: list[Path] = []

    def inspect(space: AgentWorkspace) -> None:
        if space.video is None:
            assert not space.images
            assert not space.skills
            assert not space.mcp
            return
        assert space.video.source is None
        assert not space.media
        assert not space.skills
        assert not space.mcp_servers
        assert not space.mcp
        (frame,) = space.images
        assert frame.stat().st_mode & 0o777 == 0o400
        assert frame.read_bytes() == JPEG_FRAME
        assert list(frame.parent.iterdir()) == [frame]
        staged.append(frame)

    def answer(prompt: str) -> tuple[str, None]:
        if "Curate only product improvements" in prompt:
            return json.dumps({"ideas": proposals}, ensure_ascii=False), None
        if '"id":"demo/0.mp4"' in prompt or '"id":"demo/5-' in prompt:
            return '{"ideas":[]}', None
        return '{"ideas":[{"observation":"0.000000 s: Menu needs two clicks."}]}', None

    target = GitHubIssueTarget.model_validate(
        ISSUE.model_dump() | {"allowed_labels": LABELS}
    )
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answer,
        prompts,
        delivered,
        projects=PersonalRepositories(search_path=str(tools)),
        edit=inspect,
        environment={"KORA_MEDIA_ROOT": str(media), "HOME": str(root)},
    )
    try:
        with fixture(root, target, api_capture, LabelTracker) as (host, binding):
            service.bindings[target.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                missing = await client.preflight("default", request)
                assert not missing.response.installation.valid
                assert "ffmpeg" in str(missing.response.installation.errors)
                for name, script in (
                    (
                        "ffprobe",
                        r'print("[FRAME]\n0.000000\n1280\n720\nyuv420p\n[/FRAME]")',
                    ),
                    ("ffmpeg", f"import sys\nsys.stdout.buffer.write({JPEG_FRAME!r})"),
                ):
                    program = tools / name
                    program.write_text(f"#!{sys.executable}\n{script}\n")
                    program.chmod(0o700)
                executable = storage_dir / "unused"
                executable.write_bytes(b"recorded")
                executable.chmod(0o700)
                ready = await client.preflight("default", request)
                assert ready.response.installation.valid, ready.response.installation
                version = (
                    await client.deploy("default", request)
                ).response.graph_version_id
                installed = await kora(
                    [
                        "extensions",
                        "install",
                        version,
                        "checked",
                        str(GRAPHS / "video_ideas" / "checked.py"),
                        "--json",
                    ],
                    {"KORA_STATE_DIR": str(storage_dir)},
                )
                assert installed.code == 0

                yield VideoTrial(
                    client, database, host, media, prompts, staged, delivered
                )
    finally:
        await database.close_sqlite_serving()


def _shortcut(*sources: str) -> JsonObject:
    return {
        "title": "Add shortcuts",
        "key": "shortcuts",
        "problem": "The menu needs two clicks.",
        "example": "Open a saved run with a shortcut.",
        "verify": "A single key opens the highlighted run.",
        "sources": list(sources),
    }


@pytest.mark.asyncio
async def test_video_ideas_retry_after_invalid_citation(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    proposals = [_shortcut("1.1", "1.2")]
    params: JsonObject = {
        "channels": ["demo"],
        "author_context": {
            "project": "Searchable run history",
            "ideas": [{"idea": "Sidebar badges", "status": "rejected"}],
        },
    }
    async with _video_trial(storage_dir, api_capture, preparer, proposals) as trial:
        client, prompts = trial.client, trial.prompts
        clip = trial.media / "demo" / "1.mp4"
        clip.write_bytes(VIDEO + b"1")

        rejected = await start_run(
            client, "video_ideas", "bad-reference", params, fails=True
        )
        failed = (await client.list_run_events("default", rejected)).response
        actions = (await client.list_run_actions("default", rejected)).response
        async with trial.database.read_snapshot() as reader:
            marked = await reader.scalar(select(graph_state_entry.c.entry_key))

        assert any(
            event.node_path == "checked" and event.kind == "node.failed"
            for event in failed.items
        )
        assert not actions.items
        assert not trial.host.writes
        assert marked is None
        assert len(prompts) == 2
        assert '"id":"demo/1.mp4"' in prompts[0]
        assert "Searchable run history" not in prompts[0]
        assert "Searchable run history" in prompts[1]
        assert "Sidebar badges" in prompts[1]
        assert "rejected" in prompts[1]

        proposals[:] = [_shortcut("1.1")]

        retry = await start_run(client, "video_ideas", "retry", params)
        verified = await _assess(client, retry, "pass")

        assert verified.check == "pass"
        assert trial.host.issue is not None
        assert len(prompts) == 4
        assert '"id":"demo/1.mp4"' in prompts[2]
        assert "demo/1.mp4" in str(trial.host.issue["body"])
        assert len(trial.host.writes) == 1

        proposals.clear()
        (trial.media / "demo" / "later.mp4").write_bytes(VIDEO + b"L")

        omitted = await start_run(client, "video_ideas", "omitted", params)
        skipped = await _assess(client, omitted, "pass")
        omissions = (await client.list_run_actions("default", omitted)).response
        empty = await start_run(client, "video_ideas", "empty", params)
        empty_ideas = await _assess(client, empty, "pass")

    assert skipped.check == empty_ideas.check == "incomplete"
    assert not omissions.items
    assert len(prompts) == 6
    assert '"id":"demo/later.mp4"' in prompts[4]
    assert "Curate only product improvements" in prompts[5]
    assert len(trial.host.writes) == 1
    assert not any(path.exists() for path in trial.staged)


@pytest.mark.asyncio
async def test_video_ideas(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    proposal = _shortcut("1.1", "9.1")
    proposal["problem"] = "Быстрый поиск. " * 15
    proposal["example"] = "Открыть меню. " * 22
    proposal["verify"] = "A single key opens the highlighted run. " + "Проверка. " * 26
    proposals = [proposal] * 3
    names = ["0.mp4", "1.mp4", *(f"{n}-{'x' * 230}.mp4" for n in range(2, 10))]
    params: JsonObject = {"channels": ["demo"]}
    invalid_path = "analysis__item0"
    async with _video_trial(
        storage_dir, api_capture, preparer, proposals, mention=True
    ) as trial:
        client, database, host = trial.client, trial.database, trial.host
        media, delivered = trial.media, trial.delivered
        (media / "demo" / names[0]).write_bytes(b"invalid")
        for index, name in enumerate(names[1:], 1):
            (media / "demo" / name).write_bytes(VIDEO + bytes([index]))

        run = await start_run(client, "video_ideas", "first", params)
        async with asyncio.timeout(35):
            while (await action(client, run)).notification_status != "delivered":
                await asyncio.sleep(0.05)
        inbox = await client.list_personal_inbox("default", status="unread")
        async with database.read_snapshot() as reader:
            seen = set(await reader.scalars(select(graph_state_entry.c.entry_key)))
            items = {
                row.child_node_prefix: (
                    row.entry_key,
                    row.status,
                    row.error_class,
                )
                for row in await reader.execute(
                    select(
                        fan_out_item.c.child_node_prefix,
                        fan_out_item.c.entry_key,
                        fan_out_item.c.status,
                        fan_out_item.c.error_class,
                    ).where(
                        fan_out_item.c.run_id == run[4:],
                        fan_out_item.c.state_key == "seen_videos",
                    )
                )
            }
            delivery = (
                (await reader.execute(select(personal_notification_delivery)))
                .mappings()
                .one()
            )
        checked_ideas = await _assess(client, run, "pass")
        first_frames = _video_claims(delivered, run)
        curator = first_frames.pop("curate")
        selection = await _verified_turns_trace(client, run, curator)
        invalid_claim = first_frames[invalid_path]
        invalid_outline = (
            await client.attempt_trace(
                "default", run, "att_" + invalid_claim.attempt_id
            )
        ).response
        assert isinstance(invalid_outline, AttemptTraceOutlineResponse)
        with pytest.raises(ApiError) as refused:
            await client.attempt_trace(
                "default",
                run,
                "att_" + invalid_claim.attempt_id,
                view="turns",
            )
        valid_traces = {
            path: await _verified_turns_trace(client, run, claim)
            for path, claim in first_frames.items()
            if path != invalid_path
        }
        (media / "demo" / "0.mp4").write_bytes(VIDEO + b"0")
        again = await start_run(client, "video_ideas", "again", params)
        ((repaired_path, repaired_claim),) = _video_claims(delivered, again).items()
        repaired_trace = await _verified_turns_trace(client, again, repaired_claim)

    valid_paths = {f"analysis__item{i}" for i in range(1, 10)}
    assert set(first_frames) == {invalid_path, *valid_paths}
    assert set(valid_traces) == valid_paths
    assert repaired_path == "analysis__item0"
    assert invalid_outline.attempt_id == "att_" + invalid_claim.attempt_id
    assert invalid_outline.node_path == invalid_path
    assert invalid_outline.status == "failed"
    assert invalid_outline.error_class == "harness_error"
    assert invalid_outline.request_state == "prepared"
    assert invalid_outline.sections["prompt"].availability == "present"
    assert invalid_outline.sections["turns"].availability == "unavailable"
    assert invalid_outline.sections["raw_output"].availability == "unavailable"
    assert invalid_outline.turn_count is None
    assert str(media) not in invalid_outline.model_dump_json()
    assert (refused.value.status, refused.value.code) == (404, "API001")
    assert child(refused.value.body, "error", "details") == {
        "reason": "trace_unavailable"
    }
    label = "Image 1 at 0.000000 s SHA-256 " + sha256(JPEG_FRAME).hexdigest()
    assert selection.node_path == "curate"
    assert checked_ideas.step == "checked"
    assert checked_ideas.check == "pass"
    assert all(
        claim.resolved_config["tools"] is False
        for claim in (curator, repaired_claim, *first_frames.values())
    )
    turns = trial.prompts
    assert any('"id":"demo/1.mp4"' in prompt for prompt in turns[:9])
    assert "Curate only product improvements" in turns[9]
    assert str(media) not in turns[9]
    assert str(media) not in selection.model_dump_json()
    for text in (
        *turns[:9],
        turns[10],
        *(page.model_dump_json() for page in valid_traces.values()),
        repaired_trace.model_dump_json(),
    ):
        assert label in text
        assert "Video mode frames. Audio was not inspected." in text
        assert str(media) not in text
    assert seen == {f"demo/{name}" for name in names[1:]}
    assert items == {
        invalid_path: ("demo/0.mp4", "failed", "harness_error"),
        **{
            f"analysis__item{i}": (f"demo/{names[i]}", "succeeded", None)
            for i in range(1, 10)
        },
    }
    assert len(turns) == 11
    assert '"id":"demo/0.mp4"' in turns[10]
    assert not any(path.exists() for path in trial.staged)
    assert host.issue is not None
    body = str(host.issue["body"])
    assert "A single key opens the highlighted run." in body
    assert "demo/1.mp4   0.000000 s: Menu needs two clicks." in body
    assert f"demo/{names[9]}   0.000000 s: Menu needs two clicks." in body
    assert "demo/0.mp4" not in body
    assert str(media) not in body
    assert len(inbox.response.items) == 1
    assert len(host.comments) == 1
    assert "@alice" in str(host.comments)
    assert delivery["attempts"] == 2
    assert sum(path == ROOT + "/issues" for path, _ in host.writes) == 1
