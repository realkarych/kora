import asyncio
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType

import pytest

from kora.models.worker_claims import WorkerClaim
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.sqlite.driver import Connection
from kora.standalone.agent_artifacts import AgentArtifacts
from tests.api.support import api_capture, storage_dir
from tests.api.test_agent_artifacts import claim, ctx
from tests.plugins.storage.activity import StorageBarrierActivity
from tests.plugins.storage.configuration import local_configuration
from tests.plugins.storage.inspection import InspectedStorage

__all__ = ["api_capture", "claim", "ctx", "storage_dir"]

PAYLOAD = b'{"prompt":"work"}'


@dataclass
class InterruptPublication:
    provider: InspectedStorage
    boundary: str
    cancel: bool = False
    delete: str | None = None

    @asynccontextmanager
    async def span(self, name: str) -> AsyncGenerator[None]:
        state = self.provider.control_state()
        if name == self.boundary:
            if self.cancel:
                raise asyncio.CancelledError
            gate = state.root.try_lock("root")
            assert gate is not None
            with gate:
                yield
            return
        if name == "storage.observe_publication.admitted" and self.delete is not None:
            with state.transaction(write=True) as connection:
                connection.execute(
                    "DELETE FROM receipts WHERE semantic=?", (self.delete,)
                )
        yield


@dataclass
class LoseSealReply:
    provider: InspectedStorage
    settled: bool
    removed: bool = False

    @asynccontextmanager
    async def span(self, name: str) -> AsyncGenerator[None]:
        if name == "storage.seal_stage.registered" and not self.settled:
            raise asyncio.CancelledError
        if name == "storage.retire_stage.admitted":
            with self.provider.control_state().transaction(write=True) as connection:
                row = connection.execute(
                    "DELETE FROM receipts WHERE semantic='seal' "
                    "RETURNING json_extract(result, '$.state')"
                ).fetchone()
                self.removed = row == ("settled" if self.settled else None,)
        yield
        if name == "storage.seal_stage.admitted":
            raise OSError("lost seal response")


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", [False, True], ids=["registered", "settled"])
async def test_lost_seal_reply_and_receipt_before_retirement_block_release(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, settled: bool
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    activity = LoseSealReply(provider, settled)
    context = replace(ctx, activity=activity)
    store = AgentArtifacts(root)
    try:
        with pytest.raises(KoraProtocolError) as refused:
            await store.save_request(context, claim, PAYLOAD)
        counts = provider.resource_counts()

        assert activity.removed
        assert refused.value.code == "storage_integrity"
        assert counts["stage_rows"] == 1
        assert counts["receipts"] == 3
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["busy", "cancelled"])
async def test_unregistered_write_preserves_failure_and_releases_stage(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, cancel: bool
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    activity = InterruptPublication(
        provider, "storage.write_part.admitted", cancel=cancel
    )
    context = replace(ctx, activity=activity)
    store = AgentArtifacts(root)
    try:
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await store.save_request(context, claim, PAYLOAD)
        else:
            with pytest.raises(KoraProtocolError, match="storage_busy"):
                await store.save_request(context, claim, PAYLOAD)
        counts = provider.resource_counts()

        assert counts["stage_rows"] == counts["receipts"] == 0
        assert counts["reserved_bytes"] == counts["content_rows"] == 0
        assert provider.epoch() == 1
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", ["begin", "part-0", "seal", "retire"])
async def test_unregistered_promotion_still_requires_every_acknowledged_receipt(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, semantic: str
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    activity = InterruptPublication(
        provider, "storage.promote.admitted", delete=semantic
    )
    context = replace(ctx, activity=activity)
    store = AgentArtifacts(root)
    try:
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await store.save_request(context, claim, PAYLOAD)
        counts = provider.resource_counts()

        assert counts["stage_rows"] == 1
        assert counts["receipts"] == 3
        assert counts["content_rows"] == 0
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_busy_destination_releases_every_stage_and_allows_retry(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    original = await store.save_request(ctx, claim, PAYLOAD)
    provider = InspectedStorage(local_configuration(root))
    attempts = provider.control_state().root.manifest.limits.stage_slots + 1
    try:
        async with await provider.get(original.storage_ref, ctx) as reader:
            for _ in range(attempts):
                with pytest.raises(KoraProtocolError, match="storage_busy"):
                    await store.save_request(ctx, claim, PAYLOAD)
            blocked = provider.resource_counts()
            content = await reader.read(len(PAYLOAD))
        retry = await store.save_request(ctx, claim, PAYLOAD)
        released = provider.resource_counts()

        assert content == PAYLOAD
        assert retry == original
        for counts in (blocked, released):
            assert counts["stage_rows"] == counts["receipts"] == 0
            assert counts["reserved_bytes"] == 0
            assert counts["content_rows"] == 1
        assert provider.epoch() == attempts + 2
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_deduplicated_promotion_needs_no_new_inode(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext
) -> None:
    root = storage_dir / "store"
    store = AgentArtifacts(root)
    original = await store.save_request(ctx, claim, PAYLOAD)
    provider = InspectedStorage(local_configuration(root))
    barrier = StorageBarrierActivity("storage.retire_stage.admitted", on_exit=True)
    context = replace(ctx, activity=barrier)
    try:
        task = asyncio.create_task(store.save_request(context, claim, PAYLOAD))

        try:
            await asyncio.wait_for(barrier.entered.wait(), timeout=10)
            with provider.control_state().transaction() as connection:
                evidence = connection.execute(
                    "SELECT publication_ready, json_extract(details, '$.inode'), "
                    "json_extract(result, '$.result.created_object') FROM receipts "
                    "WHERE semantic='promote'"
                ).fetchone()
        finally:
            barrier.released.set()
        duplicate = await task
        counts = provider.resource_counts()

        assert evidence == (0, None, 0)
        assert duplicate == original
        assert counts["stage_rows"] == counts["receipts"] == 0
        assert counts["content_rows"] == 1
        assert provider.epoch() == 2
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "contents"),
    [("storage.promote.registered", 0), ("storage.promote.effect_persisted", 1)],
)
async def test_lost_reply_still_requires_the_registered_receipt(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    boundary: str,
    contents: int,
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    activity = InterruptPublication(provider, boundary, cancel=True, delete="promote")
    context = replace(ctx, activity=activity)
    store = AgentArtifacts(root)
    try:
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await store.save_request(context, claim, PAYLOAD)
        counts = provider.resource_counts()

        assert counts["stage_rows"] == 1
        assert counts["receipts"] == 4
        assert counts["content_rows"] == contents
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "remaining"),
    [
        ("DELETE FROM receipts WHERE semantic='seal'", 4),
        (
            "INSERT INTO receipts (operation_id, owner_kind, owner_key, semantic, "
            "operation, arguments, result) SELECT 'zzz', owner_kind, owner_key, "
            "'extra', operation, arguments, result FROM receipts WHERE semantic='seal'",
            6,
        ),
        ("UPDATE receipts SET result=NULL WHERE semantic='begin'", 5),
        ("UPDATE receipts SET result='{' WHERE semantic='retire'", 5),
        ("UPDATE receipts SET operation='{}' WHERE semantic='promote'", 5),
        ("UPDATE receipts SET arguments='{}' WHERE semantic='part-0'", 5),
        ("UPDATE receipts SET details='{}' WHERE semantic='part-0'", 5),
        (
            "UPDATE receipts SET publication=CAST(publication AS BLOB) "
            "WHERE semantic='promote'",
            5,
        ),
        (
            "UPDATE receipts SET address_digest=CAST(address_digest AS BLOB) "
            "WHERE semantic='promote'",
            5,
        ),
        (
            "UPDATE receipts SET address_digest='sha256:' || hex(zeroblob(32)) "
            "WHERE semantic='promote'",
            5,
        ),
        ("UPDATE receipts SET publication_ready=0 WHERE semantic='promote'", 5),
        (
            "UPDATE receipts SET details=json_set(details, '$.inode', NULL) "
            "WHERE semantic='promote'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, "
            "'$.result.content.object_incarnation', 'replaced'), "
            "publication=json_set(publication, '$.object_incarnation', 'replaced') "
            "WHERE semantic='promote'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, '$.state', 'pending', "
            "'$.effects_closed', json('false')) WHERE semantic='seal'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, '$.result.stage.stage_id', "
            "'foreign') WHERE semantic='part-0'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, '$.result.created_object', "
            "json('false')) WHERE semantic='promote'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, "
            "'$.result.closed_to_mutations', json('false')) WHERE semantic='retire'",
            5,
        ),
        (
            "UPDATE receipts SET result=json_set(result, '$.operation.request_digest', "
            "'sha256:' || hex(zeroblob(32))) WHERE semantic='begin'",
            5,
        ),
        (
            "UPDATE receipts SET operation=json_set(operation, '$.request_digest', "
            "'sha256:' || hex(zeroblob(32))) WHERE semantic='seal'",
            5,
        ),
        (
            "UPDATE receipts SET result=(SELECT result FROM receipts "
            "WHERE semantic='begin') WHERE semantic='part-0'",
            5,
        ),
    ],
    ids=[
        "missing",
        "extra",
        "unsettled",
        "malformed",
        "corrupt-operation",
        "corrupt-arguments",
        "corrupt-file-identity",
        "publication-blob",
        "address-blob",
        "wrong-address",
        "unready",
        "missing-ready-inode",
        "changed-response-digest",
        "pending-with-result",
        "foreign-result",
        "changed-attribution",
        "open-retirement",
        "changed-observation",
        "changed-request",
        "duplicate-result",
    ],
)
async def test_changed_receipt_blocks_publication_and_compaction(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    change: str,
    remaining: int,
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    barrier = StorageBarrierActivity("storage.retire_stage.admitted", on_exit=True)
    context = replace(ctx, activity=barrier)
    store = AgentArtifacts(root)
    try:
        task = asyncio.create_task(store.save_request(context, claim, PAYLOAD))

        try:
            await asyncio.wait_for(barrier.entered.wait(), timeout=10)
            with provider.control_state().transaction(write=True) as connection:
                connection.execute(change)
        finally:
            barrier.released.set()
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await task
        counts = provider.resource_counts()

        assert counts["stage_rows"] == 1
        assert counts["receipts"] == remaining
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        (
            "UPDATE receipts SET result=json_set(result, "
            "'$.result.content.object_incarnation', 'replaced') "
            "WHERE semantic='promote'",
            "storage_conflict",
        ),
        (
            "UPDATE receipts SET result=json_set(result, '$.state', 'pending', "
            "'$.effects_closed', json('false')) WHERE semantic='seal'",
            "storage_integrity",
        ),
        (
            "UPDATE receipts SET operation=json_set(operation, '$.request_digest', "
            "'sha256:' || hex(zeroblob(32))) WHERE semantic='part-0'",
            "storage_integrity",
        ),
        ("UPDATE receipts SET result=NULL WHERE semantic='seal'", "storage_integrity"),
        (
            "UPDATE receipts SET operation_id='zzz' WHERE semantic='part-0'",
            "storage_integrity",
        ),
    ],
    ids=[
        "changed-result",
        "pending-with-result",
        "changed-operation",
        "lost-result",
        "changed-primary-key",
    ],
)
async def test_release_rechecks_the_observed_result_before_advancing_epoch(
    storage_dir: Path, claim: WorkerClaim, ctx: ProtocolContext, change: str, error: str
) -> None:
    root = storage_dir / "store"
    provider = InspectedStorage(local_configuration(root))
    barrier = StorageBarrierActivity(
        "storage.observe_publication.admitted", on_exit=True
    )
    context = replace(ctx, activity=barrier)
    store = AgentArtifacts(root)
    try:
        task = asyncio.create_task(store.save_request(context, claim, PAYLOAD))

        try:
            await asyncio.wait_for(barrier.entered.wait(), timeout=10)
            with provider.control_state().transaction(write=True) as connection:
                connection.execute(change)
        finally:
            barrier.released.set()
        with pytest.raises(KoraProtocolError, match=error):
            await task
        counts = provider.resource_counts()

        assert counts["stage_rows"] == 1
        assert counts["receipts"] == 5
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("edge", ["call", "return"])
@pytest.mark.parametrize(
    ("transition", "committed"),
    [
        ("begin", 1),
        ("register-part", 2),
        ("part-identity", 3),
        ("part", 4),
        ("register-seal", 5),
        ("seal", 6),
        ("register-promotion", 7),
        ("promotion-identity", 8),
        ("ready", 9),
        ("promote", 10),
        ("close-admission", 11),
        ("retire", 12),
        ("release", 13),
    ],
)
async def test_interruption_at_each_publication_commit(
    storage_dir: Path,
    claim: WorkerClaim,
    ctx: ProtocolContext,
    transition: str,
    committed: int,
    edge: str,
) -> None:
    root = storage_dir / "store"
    config = local_configuration(root)
    initial = InspectedStorage(config)
    await initial.aclose()
    store = AgentArtifacts(root)
    writes = 0
    interrupted = False

    def interrupt(frame: FrameType, event: str, _: object) -> None:
        nonlocal writes, interrupted
        if (
            interrupted
            or event != edge
            or frame.f_code is not Connection.commit.__code__
        ):
            return
        caller = frame.f_back
        if caller is not None and caller.f_locals.get("write") is True:
            writes += 1
            if writes == committed:
                interrupted = True
                raise OSError("lost storage response")

    previous = threading.getprofile()
    threading.setprofile(interrupt)
    try:
        with pytest.raises(KoraProtocolError) as refused:
            await store.save_request(ctx, claim, PAYLOAD)
    finally:
        threading.setprofile(previous)
    reopened = InspectedStorage(config)
    try:
        counts = reopened.resource_counts()
        epoch = reopened.epoch()
        inventory = await reopened.scan("stages", None, 8, ctx)
    finally:
        await reopened.aclose()

    durable = committed - int(edge == "call")
    if transition in {"close-admission", "retire", "release"}:
        retained = {10: 4, 11: 5, 12: 5, 13: 0}[durable]
    else:
        retained = 0
    assert interrupted
    assert refused.value.code == "storage_io"
    assert len(inventory.entries) == counts["stage_rows"] == int(retained > 0)
    assert counts["receipts"] == retained
    assert counts["content_rows"] == int(committed >= 10)
    assert epoch == int(not retained and durable > 0)
    if retained:
        expected = {10: "sealed", 11: "retiring"}.get(durable, "retired")
        assert inventory.entries[0].state == expected
        assert counts["reserved_bytes"] == (
            0 if expected == "retired" else 2 * len(PAYLOAD)
        )
    reopened.assert_closed()
