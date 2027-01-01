import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.ir.agent_session import AgentSession
from kora.ir.json import JsonObject
from kora.ir.structured_json import encode_snapshot
from kora.ir.structured_output import StructuredOutput
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import ClaimExecutionContext, WorkerClaim
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal_result import source_digest
from kora.plugins.storage.content_files import content_path
from kora.plugins.storage.local import LocalArtifactStorage
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import GrantBinding
from kora.protocols.storage_models import ContentRef
from kora.standalone.agent_artifacts import (
    AgentArtifact,
    AgentArtifactError,
    AgentArtifacts,
)
from kora.standalone.personal_harness import VERSIONS
from tests.api.support import api_capture, storage_dir
from tests.engine.graph_inventory_cases import (
    complete_inventory,
    entries,
    inventory_arguments,
)
from tests.engine.graph_output_cases import child, output_document
from tests.ir.agent_session_cases import dense, fixture, metadata
from tests.ir.command_result_cases import fixture as command_result
from tests.plugins.storage.activity import StorageBarrierActivity
from tests.plugins.storage.configuration import local_configuration
from tests.protocols.runtime_documents import grant

__all__ = ["api_capture", "storage_dir"]


@pytest.fixture
def claim() -> WorkerClaim:
    document = output_document()
    node = child(document, "graph", "nodes", "producer")
    outputs = child(node, "outputs")
    outputs["summary"] = outputs.pop("value")
    config = child(node, "config")
    config["harness"] = "codex"
    config["output_schema"] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }
    contracts = entries(complete_inventory(inventory_arguments(document)))
    return WorkerClaim.model_construct(
        namespace_id="namespace-1",
        run_id="run-1",
        attempt_id="attempt-1",
        node_path="producer",
        execution_context=ClaimExecutionContext(
            version=1,
            kind="agent",
            graph_version_id="graph-1",
            execution_contract_digest="c" * 64,
            execution_semantics="kora.execution.v1",
            runtime="local",
            vcs="git",
            protected_paths=(),
            retry_policy=OpaqueObject(),
        ),
        resolved_config=OpaqueObject(config),
        price_table_id="price-example",
        current_grant=GrantBinding.model_validate(grant(1)),
        output_contract=tuple(OpaqueObject(entry) for entry in contracts),
    )


@pytest.fixture
def ctx(api_capture: Capture, claim: WorkerClaim) -> ProtocolContext:
    return replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest="sha256:" + "d" * 64,
    )


@pytest.fixture
def session(claim: WorkerClaim) -> JsonObject:
    value = fixture("subscription-null-usd")
    metadata(value)["harness"] = "codex"
    metadata(value)["installed_version"] = CODEX_VERSION
    child(metadata(value), "provenance")["worker_id"] = claim.current_grant.worker_id
    value["transcript"] = {"capture": "unavailable"}
    return value


async def save(
    store: AgentArtifacts,
    ctx: ProtocolContext,
    claim: WorkerClaim,
    summary: JsonObject,
    session: JsonObject,
) -> tuple[AgentArtifact, AgentArtifact]:
    assert ctx.request_digest is not None
    model = "example-model"
    binding = source_digest(
        claim.attempt_id,
        claim.node_path,
        ctx.request_digest,
        model,
        sha256(encode_snapshot(summary)).hexdigest(),
        sha256(encode_snapshot(session)).hexdigest(),
    )
    return await store.save(
        ctx, claim, summary, session, model=model, source_binding_digest=binding
    )


async def read(
    store: AgentArtifacts, ctx: ProtocolContext, item: AgentArtifact
) -> JsonObject:
    return await store.read(
        ctx,
        storage_ref=item.storage_ref,
        size=item.size,
        type_name=item.type_name,
        payload_digest=item.payload_digest,
    )


async def inventory(root: Path, ctx: ProtocolContext) -> tuple[int, int]:
    storage = LocalArtifactStorage(local_configuration(root))
    try:
        stages = await storage.scan("stages", None, 8, ctx)
        content = await storage.scan("content", None, 8, ctx)
        return len(stages.entries), len(content.entries)
    finally:
        await storage.aclose()


@pytest.mark.asyncio
async def test_artifacts_validate_both_outputs_and_survive_replay(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, session: JsonObject
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    summary: JsonObject = {"text": "Б" * 40_000}
    expected = (
        StructuredOutput(summary).canonical_bytes(),
        AgentSession(session).canonical_bytes(),
    )

    first, second = await asyncio.gather(
        save(store, ctx, claim, summary, session),
        save(store, ctx, claim, summary, session),
    )
    reopened = AgentArtifacts(root)
    loaded = [await read(reopened, ctx, item) for item in first]
    counts = await inventory(root, ctx)

    assert first == second
    assert counts == (0, 2)
    assert loaded == [summary, session]
    assert [item.output_name for item in first] == ["summary", "session"]
    assert [item.type_name for item in first] == ["StructuredOutput", "AgentSession"]
    for item, payload in zip(first, expected, strict=True):
        assert item.run_id == claim.run_id
        assert item.attempt_id == claim.attempt_id
        assert item.contract_digest == next(
            entry["contract_digest"]
            for entry in claim.output_contract
            if entry["path"]
            == ["graph", "nodes", "producer", "outputs", item.output_name]
        )
        assert item.digest == item.payload_digest == sha256(payload).hexdigest()
        assert item.size == len(payload)
        assert item.digest_selection == {"fields": [""]}
        assert item.validation_result == {
            "outcome": "valid",
            "execution_contract_digest": "c" * 64,
            "worker_id": claim.current_grant.worker_id,
            "model": "example-model",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "schema",
        "output_schema",
        "contract",
        "path",
        "producer",
        "session",
        "version",
        "price",
        "attempt",
        "transcript",
    ],
)
async def test_artifacts_reject_invalid_pair_before_storage(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    session: JsonObject,
    fault: str,
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    summary: JsonObject = {"text": "result"}
    if fault == "schema":
        summary["text"] = 7
    elif fault == "output_schema":
        claim.resolved_config["output_schema"] = {}
    elif fault == "contract":
        claim.output_contract[1]["contract_digest"] = "f" * 64
    elif fault == "path":
        claim.output_contract[0]["path"] = [
            "graph",
            "nodes",
            "other",
            "outputs",
            "session",
        ]
    elif fault == "producer":
        child(metadata(session), "provenance")["worker_id"] = "other"
    elif fault == "session":
        metadata(session)["duration_ms"] = -1
    elif fault == "version":
        metadata(session)["installed_version"] = "0.1.0"
    elif fault == "price":
        metadata(session)["price_table_id"] = "other"
    elif fault == "attempt":
        ctx = replace(ctx, attempt_id="other")
    else:
        session["transcript"] = fixture()["transcript"]

    with pytest.raises(AgentArtifactError):
        await save(store, ctx, claim, summary, session)

    assert not root.exists()


@pytest.mark.asyncio
async def test_artifact_read_checks_reference_bounds_and_same_length_corruption(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, session: JsonObject
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    item, other = await save(store, ctx, claim, {"text": "result"}, session)
    ref = ContentRef.model_validate_json(item.storage_ref)
    file = root.joinpath(*content_path(ref.address))

    for changed in (
        replace(item, storage_ref=other.storage_ref),
        replace(item, size=item.size + 1),
        replace(item, size=1_048_577),
        replace(item, payload_digest="0" * 64),
        replace(item, storage_ref="../outside"),
        replace(item, type_name="AgentSession"),
    ):
        with pytest.raises(AgentArtifactError):
            await read(store, ctx, changed)
    file.write_bytes(b'{"text":"change"}')
    with pytest.raises(AgentArtifactError):
        await read(store, ctx, item)
    retained = await read(store, ctx, other)

    assert file.stat().st_size == item.size
    assert retained == session


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["StructuredOutput", "AgentSession", "CommandResult"])
async def test_stored_payload_checks_canonical_bytes_even_with_a_matching_digest(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, kind: str
) -> None:
    store = AgentArtifacts(storage_dir / "store")
    value: JsonObject = {"text": "answer"}
    if kind == "AgentSession":
        value = dense()
    elif kind == "CommandResult":
        value = command_result()
    raw = encode_snapshot(value)
    valid = await store.save_trace(ctx, claim, raw)
    padded = await store.save_trace(ctx, claim, raw + b" ")
    wrong = await store.save_trace(ctx, claim, b"[]")

    async def read_content(ref: ContentRef) -> JsonObject:
        return await store.read(
            ctx,
            storage_ref=ref.canonical_bytes().decode("ascii"),
            size=ref.total_size,
            type_name=kind,
            payload_digest=ref.address.payload_digest.removeprefix("sha256:"),
        )

    for invalid in (padded, wrong):
        with pytest.raises(AgentArtifactError):
            await read_content(invalid)
    first = await read_content(valid)
    first.clear()
    again = await read_content(valid)

    assert again == value


class FailedWrite:
    def __init__(self, operation: str) -> None:
        self.operation = operation

    @asynccontextmanager
    async def span(self, name: str) -> AsyncGenerator[None]:
        if name == self.operation:
            raise OSError("interrupted write")
        yield
        if name == f"storage.{self.operation}.admitted":
            raise OSError("failed write")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "begin_stage",
        "write_part",
        "seal_stage",
        "storage.write_part.effect_persisted",
        "storage.promote.registered",
    ],
)
async def test_artifact_storage_failure_releases_stage(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    session: JsonObject,
    operation: str,
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    failing = replace(ctx, activity=FailedWrite(operation))

    with pytest.raises(KoraProtocolError) as error:
        await save(store, failing, claim, {"text": "result"}, session)
    counts = await inventory(root, ctx)

    assert error.value.code == "storage_io"
    assert counts == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["begin_stage", "write_part", "seal_stage", "promote", "retire_stage"]
)
async def test_cancelled_artifact_save_joins_mutation_and_releases_stage(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    session: JsonObject,
    boundary: str,
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    barrier = StorageBarrierActivity(f"storage.{boundary}.admitted", on_exit=True)
    blocked = replace(ctx, activity=barrier)

    task = asyncio.create_task(save(store, blocked, claim, {"text": "result"}, session))
    try:
        await asyncio.wait_for(barrier.entered.wait(), timeout=10)
        task.cancel()
    finally:
        barrier.released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    counts = await inventory(root, ctx)

    assert counts == (0, int(boundary in {"promote", "retire_stage"}))


@pytest.mark.asyncio
async def test_cancelled_read_releases_storage_and_allows_reopen(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, session: JsonObject
) -> None:
    store = AgentArtifacts(storage_dir / "store")
    item, _ = await save(store, ctx, claim, {"text": "result"}, session)
    barrier = StorageBarrierActivity("storage.reader.read")
    blocked = replace(ctx, activity=barrier)

    task = asyncio.create_task(read(store, blocked, item))
    try:
        await asyncio.wait_for(barrier.entered.wait(), timeout=10)
        task.cancel()
        await asyncio.wait_for(barrier.close_started.wait(), timeout=10)
    finally:
        barrier.released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    retained = await read(store, ctx, item)

    assert retained == {"text": "result"}


@pytest.mark.asyncio
async def test_sealed_request_is_bounded_and_replays_the_same_reference(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    request = b'{"prompt":"work"}'

    with pytest.raises(AgentArtifactError):
        await store.save_request(ctx, claim, b"x" * 1_048_577)
    with pytest.raises(AgentArtifactError):
        await store.save_request(replace(ctx, run_id="wrong"), claim, request)
    saved = await store.save_request(ctx, claim, request)
    replay = await store.save_request(ctx, claim, request)
    counts = await inventory(root, ctx)

    assert saved == replay
    assert saved.digest == "sha256:" + sha256(request).hexdigest()
    assert (saved.version, saved.payload_state, saved.retention_class) == (
        1,
        "present",
        "combined",
    )
    assert (
        root.joinpath(*content_path(saved.storage_ref.address)).read_bytes() == request
    )
    assert counts == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "case"),
    [
        (harness, case)
        for harness in ("codex", "pi")
        for case in ("verified", "missing", "unexpected", "second_turn")
    ]
    + [("pi", "wrong_model")],
)
async def test_personal_output_requires_the_requested_tool_profile(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    session: JsonObject,
    harness: str,
    case: str,
) -> None:
    assert ctx.request_digest is not None
    root = storage_dir / "store"
    model = "example-model"
    claim.resolved_config.update(harness=harness, model=model)
    if case == "wrong_model":
        claim.resolved_config["model"] = "selected-model"
    if case != "unexpected":
        claim.resolved_config["tools"] = False
    metadata(session).update(
        harness=harness,
        turns=2 if case == "second_turn" else 1,
        installed_version=VERSIONS[harness],
    )
    summary: JsonObject = {"text": "ok"}
    binding = source_digest(
        claim.attempt_id,
        claim.node_path,
        ctx.request_digest,
        model,
        sha256(encode_snapshot(summary)).hexdigest(),
        sha256(encode_snapshot(session)).hexdigest(),
        harness=harness,
        tools_disabled=case != "missing",
    )
    store = AgentArtifacts(root)

    if case == "verified":
        saved = await store.save(
            ctx, claim, summary, session, model=model, source_binding_digest=binding
        )
        reopened = AgentArtifacts(root)
        loaded = [await read(reopened, ctx, item) for item in saved]

        assert loaded == [summary, session]
        assert await inventory(root, ctx) == (0, 2)
    else:
        with pytest.raises(AgentArtifactError):
            await store.save(
                ctx, claim, summary, session, model=model, source_binding_digest=binding
            )

        assert await inventory(root, ctx) == (0, 0)
