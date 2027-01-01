import asyncio
import sqlite3
import threading
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path
from types import CodeType, FrameType

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.storage_support import (
    BytesSource,
    acknowledge_stage,
    content_address,
    digest,
    operation,
    preparation_request,
    promotion_request,
    single_manifest,
    single_part,
    stage_release,
    stage_spec,
    write_single_part,
)
from kora.plugins.storage.files import RootAnchor
from kora.plugins.storage.local import LocalStorageConfiguration
from kora.plugins.storage.receipts import IssuedMutation, publication_receipts
from kora.plugins.storage.state import LocalState, row_values
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import (
    MAX_STORAGE_METADATA,
    ManifestPart,
    ManifestPrefix,
    PartSpec,
    PrefixCapture,
    StageManifest,
    StageRef,
    StageReleaseRequest,
    StageWrite,
    StorageLimits,
    StorageOperationRef,
)
from kora.sqlite.driver import Connection, Cursor
from tests.measurements.storage_lifetime_resources import process_ownership
from tests.plugins.storage.activity import StorageBarrierActivity
from tests.plugins.storage.configuration import local_configuration
from tests.plugins.storage.inspection import InspectedStorage
from tests.support.call_observation import within


@dataclass(frozen=True)
class Retired:
    stage: StageRef
    issued: tuple[IssuedMutation, ...]
    release: StageReleaseRequest


async def retire(storage: InspectedStorage, name: str, ctx: ProtocolContext) -> Retired:
    spec = stage_spec(storage.identity(), name, b"data")
    begin = operation(storage.identity(), name + "-begin", "begin_stage", spec)
    stage = await storage.begin_stage(begin, spec, ctx)
    close = operation(storage.identity(), name + "-retire", "retire_stage", stage)
    closed = await storage.retire_stage(close, stage, ctx)
    issued = (IssuedMutation(begin, spec, stage), IssuedMutation(close, stage, closed))
    request = stage_release(
        stage,
        ((begin, stage), (close, closed)),
        persisted_outcome_revision="outcome",
        issuance_closed=close.operation_id,
    )
    return Retired(stage, issued, request)


@pytest.mark.asyncio
async def test_one_retired_stage_is_observed_at_exact_capacity(
    tmp_path: Path, kora_capture: Capture
) -> None:
    config = LocalStorageConfiguration(
        root=str(tmp_path / "store"), limits=StorageLimits(version=1, stage_slots=2)
    )
    provider = InspectedStorage(config)
    ctx = context_for(kora_capture)
    try:
        first = await retire(provider, "first", ctx)
        second = await retire(provider, "second", ctx)
        overflow = stage_spec(provider.identity(), "overflow", b"")
        begin = operation(provider.identity(), "additional", "begin_stage", overflow)
        state = provider.control_state()
        with state.transaction(write=True) as connection:
            connection.execute(
                "UPDATE receipts SET result='{' WHERE owner_key='second'"
            )

        view = await provider.observe_publication(first.stage, first.issued, ctx)
        with pytest.raises(KoraProtocolError, match="storage_capacity"):
            await provider.begin_stage(begin, overflow, ctx)
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await provider.observe_publication(second.stage, second.issued, ctx)
        before = provider.resource_counts()
        released = await provider.release_stage(first.release, ctx)
        after = provider.resource_counts()

        assert view.stage == first.stage
        assert view.metadata_digest() == first.release.mutation_set_digest
        assert before["stage_rows"] == 2
        assert before["receipts"] == 4
        assert released.state == "released"
        assert after["stage_rows"] == 1
        assert after["receipts"] == 2
        assert provider.epoch() == 1
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_invalid_issuance_is_refused_before_reading_any_store(
    tmp_path: Path, kora_capture: Capture
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    other = InspectedStorage(local_configuration(tmp_path / "other"))
    ctx = context_for(kora_capture)
    try:
        first = await retire(provider, "stage", ctx)
        second = await retire(provider, "another", ctx)
        foreign = await retire(other, "stage", ctx)
        begin, close = first.issued
        changed = begin.operation.model_copy(
            update={"request_digest": "sha256:" + "0" * 64}
        )
        collision = operation(
            provider.identity(),
            begin.operation.operation_id,
            "retire_stage",
            first.stage,
        )
        cases = (
            (first.stage, ()),
            (first.stage, (begin,)),
            (first.stage, first.issued * 3),
            (first.stage, (begin, replace(close, operation=collision))),
            (first.stage, (begin, replace(close, response=None))),
            (first.stage, (replace(begin, operation=changed), close)),
            (first.stage, (begin, second.issued[1])),
            (first.stage, (foreign.issued[0], close)),
            (second.stage, first.issued),
            (foreign.stage, foreign.issued),
        )
        gate = provider.control_state().root.try_lock("root")
        assert gate is not None

        with gate:
            for stage, issued in cases:
                with pytest.raises(KoraProtocolError, match="storage_conflict"):
                    await provider.observe_publication(stage, issued, ctx)
        view = await provider.observe_publication(first.stage, first.issued, ctx)

        assert view.metadata_digest() == first.release.mutation_set_digest
        assert provider.epoch() == other.epoch() == 0
    finally:
        await provider.aclose()
        await other.aclose()
    provider.assert_closed()
    other.assert_closed()


@pytest.mark.asyncio
async def test_competing_release_holds_the_stage_until_compaction(
    tmp_path: Path, kora_capture: Capture
) -> None:
    config = local_configuration(tmp_path / "store")
    provider = InspectedStorage(config)
    peer = InspectedStorage(config)
    ctx = context_for(kora_capture)
    barrier = StorageBarrierActivity("storage.release_stage.exclusive")
    try:
        item = await retire(provider, "stage", ctx)
        blocked = replace(ctx, activity=barrier)
        releasing = asyncio.create_task(peer.release_stage(item.release, blocked))

        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            with pytest.raises(KoraProtocolError, match="storage_busy"):
                await provider.observe_publication(item.stage, item.issued, ctx)
            pending = await provider.release_stage(item.release, ctx)
        finally:
            barrier.released.set()
        released = await releasing
        with pytest.raises(KoraProtocolError, match="storage_conflict"):
            await provider.observe_publication(item.stage, item.issued, ctx)
        replay = await provider.release_stage(item.release, ctx)

        assert pending.state == "pending"
        assert released == replay
        assert released.state == "released"
        assert provider.epoch() == 1
        assert provider.resource_counts()["receipts"] == 0
    finally:
        await peer.aclose()
        await provider.aclose()
    peer.assert_closed()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_interrupted_retirement_refuses_late_writes_and_recovers(
    tmp_path: Path, kora_capture: Capture
) -> None:
    config = local_configuration(tmp_path / "store")
    provider = InspectedStorage(config)
    ctx = context_for(kora_capture)
    barrier = StorageBarrierActivity("storage.retire_stage.exclusive")
    try:
        spec = stage_spec(provider.identity(), "stage", b"data")
        begin = operation(provider.identity(), "begin", "begin_stage", spec)
        stage = await provider.begin_stage(begin, spec, ctx)
        close = operation(provider.identity(), "retire", "retire_stage", stage)
        part = single_part(b"data")
        arguments = StageWrite(version=1, stage=stage, spec=part)
        write = operation(provider.identity(), "late", "write_part", arguments)
        source = BytesSource(b"data")
        interrupted = asyncio.create_task(
            provider.retire_stage(close, stage, replace(ctx, activity=barrier))
        )

        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            interrupted.cancel()
            with pytest.raises(asyncio.CancelledError):
                await interrupted
        finally:
            barrier.released.set()
    finally:
        await provider.aclose()
    reopened = InspectedStorage(config)
    try:
        pending = await reopened.observe(close, ctx)
        with pytest.raises(KoraProtocolError, match="storage_unavailable"):
            await reopened.write_part(write, stage, part, source, ctx)
        loss = StorageBarrierActivity("storage.retire_stage.admitted", on_exit=True)
        attempt = asyncio.create_task(
            reopened.retire_stage(close, stage, replace(ctx, activity=loss))
        )
        try:
            await asyncio.wait_for(loss.entered.wait(), 5)
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        finally:
            loss.released.set()
        response = await reopened.retire_stage(close, stage, ctx)
        issued = (
            IssuedMutation(begin, spec, stage),
            IssuedMutation(close, stage, response),
        )
        observed = await reopened.observe_publication(stage, issued, ctx)

        assert pending.state == "pending"
        assert source.closed
        assert not source.calls
        assert response.completed
        assert len(observed.receipts) == 2
        assert reopened.epoch() == 0
    finally:
        await reopened.aclose()
    provider.assert_closed()
    reopened.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [("root",), ("control-0", "control-1")])
async def test_observation_never_bypasses_root_or_control_leases(
    tmp_path: Path, kora_capture: Capture, names: tuple[str, ...]
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        item = await retire(provider, "stage", ctx)
        with ExitStack() as held:
            for name in names:
                lease = provider.control_state().root.try_lock(name)
                assert lease is not None
                held.enter_context(lease)

            with pytest.raises(KoraProtocolError, match="storage_busy"):
                await provider.observe_publication(item.stage, item.issued, ctx)
        observed = await provider.observe_publication(item.stage, item.issued, ctx)

        assert observed.metadata_digest() == item.release.mutation_set_digest
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_single_control_read_holds_root_through_sync_and_joins_on_close(
    tmp_path: Path, kora_capture: Capture, cancel: bool
) -> None:
    config = local_configuration(tmp_path / "store")
    ctx = context_for(kora_capture)
    initial = InspectedStorage(config)
    try:
        item = await retire(initial, "stage", ctx)
    finally:
        await initial.aclose()
    before = process_ownership()
    provider = InspectedStorage(config)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    resume = threading.Event()
    commits = 0
    syncs = 0

    def observe(frame: FrameType, event: str, _: object) -> None:
        nonlocal commits, syncs
        if event != "call":
            return
        if frame.f_code is Connection.commit.__code__:
            commits += 1
        if frame.f_code is RootAnchor.synchronize_directory.__code__:
            syncs += 1
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

    previous = threading.getprofile()
    threading.setprofile(observe)
    try:
        task = asyncio.create_task(
            provider.observe_publication(item.stage, item.issued, ctx)
        )

        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not task.done()
            with pytest.raises(KoraProtocolError, match="storage_busy"):
                provider.epoch()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            resume.set()
        if not cancel:
            view = await task
            assert view.metadata_digest() == item.release.mutation_set_digest
    finally:
        threading.setprofile(previous)
        await provider.aclose()
    after = process_ownership()
    retry = InspectedStorage(config)
    try:
        recovered = await retry.observe_publication(item.stage, item.issued, ctx)
    finally:
        await retry.aclose()

    assert commits == syncs == 1
    assert after == before
    assert recovered.metadata_digest() == item.release.mutation_set_digest
    provider.assert_closed()
    retry.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "reserved"), [("open", 0), ("sealed", 0), ("retiring", 0), ("retired", 1)]
)
async def test_receipts_require_a_fully_retired_stage(
    tmp_path: Path, kora_capture: Capture, state: str, reserved: int
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        item = await retire(provider, "stage", ctx)
        with provider.control_state().transaction(write=True) as connection:
            connection.execute(
                "UPDATE stages SET state=?, reserved=?", (state, reserved)
            )

        with pytest.raises(KoraProtocolError, match="storage_conflict"):
            await provider.observe_publication(item.stage, item.issued, ctx)
        counts = provider.resource_counts()

        assert counts["stage_rows"] == 1
        assert counts["reserved_bytes"] == reserved
        assert counts["receipts"] == 2
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("edge", ["call", "return"])
async def test_failed_observation_barrier_never_delivers_receipts(
    tmp_path: Path, kora_capture: Capture, edge: str
) -> None:
    config = local_configuration(tmp_path / "store")
    ctx = context_for(kora_capture)
    initial = InspectedStorage(config)
    try:
        item = await retire(initial, "stage", ctx)
    finally:
        await initial.aclose()
    provider = InspectedStorage(config)
    interrupted = False

    def interrupt(frame: FrameType, event: str, _: object) -> None:
        nonlocal interrupted
        if event == edge and frame.f_code is RootAnchor.synchronize_directory.__code__:
            interrupted = True
            raise OSError("interrupted directory synchronization")

    previous = threading.getprofile()
    threading.setprofile(interrupt)
    try:
        with pytest.raises(KoraProtocolError, match="storage_io"):
            await provider.observe_publication(item.stage, item.issued, ctx)
    finally:
        threading.setprofile(previous)
        await provider.aclose()
    retry = InspectedStorage(config)
    try:
        recovered = await retry.observe_publication(item.stage, item.issued, ctx)

        assert interrupted
        assert recovered.metadata_digest() == item.release.mutation_set_digest
        assert retry.epoch() == 0
    finally:
        await retry.aclose()
    provider.assert_closed()
    retry.assert_closed()


@contextmanager
def receipt_widths(method: CodeType) -> Generator[list[tuple[int, ...]]]:
    widths: list[tuple[int, ...]] = []

    def octets(value: object) -> int:
        if isinstance(value, str):
            return len(value.encode())
        return len(value) if isinstance(value, bytes) else 0

    def observe(frame: FrameType, event: str, value: object) -> None:
        if (
            event == "return"
            and frame.f_code is Cursor.fetchone.__code__
            and within(frame.f_back, (method,))
        ):
            row = row_values(value)
            if row is not None:
                widths.append(tuple(octets(field) for field in row))

    previous = threading.getprofile()
    threading.setprofile(observe)
    try:
        yield widths
    finally:
        threading.setprofile(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE receipts SET operation_id=printf('%0255d', 0) || 'é'",
        "UPDATE receipts SET semantic=hex(zeroblob(32768))",
        "UPDATE receipts SET operation=printf('%016385d', 0)",
        "UPDATE receipts SET arguments=printf('%016383d', 0) || 'é'",
        "UPDATE receipts SET result=printf('%016385d', 0)",
        "UPDATE receipts SET details=printf('%016385d', 0)",
        "UPDATE receipts SET publication=printf('%016385d', 0)",
        "UPDATE receipts SET address_digest=printf('%072d', 0)",
        "UPDATE receipts SET address_digest='short'",
        "UPDATE receipts SET publication_ready=2",
        "UPDATE receipts SET publication_ready=0.5",
        "UPDATE receipts SET operation_id=CAST(operation_id AS BLOB)",
        "UPDATE receipts SET semantic=CAST(semantic AS BLOB)",
        "UPDATE receipts SET operation=CAST(operation AS BLOB)",
        "UPDATE receipts SET arguments=CAST(arguments AS BLOB)",
        "UPDATE receipts SET result=CAST(result AS BLOB)",
        "UPDATE receipts SET details=zeroblob(65536)",
        "UPDATE receipts SET publication=zeroblob(65536)",
        "UPDATE receipts SET address_digest=zeroblob(65536)",
        "UPDATE receipts SET publication_ready=zeroblob(65536)",
        "UPDATE receipts SET operation_id=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET semantic=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET operation=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET arguments=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET result=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET details=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET publication=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET address_digest=CAST(zeroblob(70) || x'ff' AS TEXT)",
        "UPDATE receipts SET publication_ready=CAST(x'ff' AS TEXT)",
        None,
    ],
)
async def test_publication_bounds_receipts_before_materializing_corrupt_metadata(
    tmp_path: Path, kora_capture: Capture, change: str | None
) -> None:
    config = local_configuration(tmp_path / "store")
    ctx = context_for(kora_capture)
    initial = InspectedStorage(config)
    try:
        item = await retire(initial, "stage", ctx)
        with initial.control_state().transaction(write=True) as connection:
            if change is None:
                connection.executemany(
                    "INSERT INTO receipts (operation_id, owner_kind, owner_key, "
                    "semantic, operation, arguments, result) "
                    "SELECT ?1, owner_kind, owner_key, ?1, operation, arguments, "
                    "result FROM receipts WHERE semantic='begin'",
                    (("zzz-1",), ("zzz-2",)),
                )
            else:
                connection.execute(change + " WHERE semantic='begin'")
        before = initial.resource_counts()
    finally:
        await initial.aclose()
    provider = InspectedStorage(config)
    try:
        with receipt_widths(publication_receipts.__code__) as widths:
            with pytest.raises(KoraProtocolError, match="storage_integrity"):
                await provider.observe_publication(item.stage, item.issued, ctx)
        after = provider.resource_counts()

        receipts = [row for row in widths if len(row) == 9]
        assert len(receipts) == min(before["receipts"], len(item.issued) + 1)
        assert all(
            max(key, semantic) <= 256
            and max(metadata) <= MAX_STORAGE_METADATA
            and address in (0, 71)
            and ready == 0
            for key, semantic, *metadata, address, ready in receipts
        )
        assert after == before
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    initial.assert_closed()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_publication_accepts_all_metadata_fields_at_the_byte_limit(
    tmp_path: Path, kora_capture: Capture
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        identity = provider.identity()
        spec = stage_spec(identity, "stage", b"data")
        begin = operation(identity, "begin", "begin_stage", spec)
        stage = await provider.begin_stage(begin, spec, ctx)
        part = single_part(b"data")
        arguments = StageWrite(version=1, stage=stage, spec=part)
        write = operation(identity, "write", "write_part", arguments)
        written = await provider.write_part(
            write, stage, part, BytesSource(b"data"), ctx
        )
        manifest = single_manifest(stage, part, written.part_identity)
        seal = operation(identity, "seal", "seal_stage", manifest)
        sealed = await provider.seal_stage(seal, stage, manifest, ctx)
        promote = promotion_request(
            identity, "p" * 256, sealed, content_address(identity, spec.payload_digest)
        )
        promoted = await provider.promote(promote, ctx)
        close = operation(identity, "retire", "retire_stage", stage)
        closed, retirement = await provider.retire_with_receipts(close, stage, ctx)
        issued = (
            IssuedMutation(begin, spec, stage),
            IssuedMutation(write, arguments, written),
            IssuedMutation(seal, manifest, sealed),
            IssuedMutation(promote.operation, promote.arguments, promoted),
            IssuedMutation(close, stage, closed),
        )
        with provider.control_state().transaction(write=True) as connection:
            sizes = connection.execute(
                "UPDATE receipts SET operation=printf('%-*s', ?1, operation), "
                "arguments=printf('%-*s', ?1, arguments), "
                "result=printf('%-*s', ?1, result), "
                "details=printf('%-*s', ?1, details), "
                "publication=printf('%-*s', ?1, publication) WHERE semantic='promote' "
                "RETURNING octet_length(operation_id), octet_length(operation), "
                "octet_length(arguments), octet_length(result), octet_length(details), "
                "octet_length(publication)",
                (MAX_STORAGE_METADATA,),
            ).fetchone()

        observed = await provider.observe_publication(
            stage, issued, ctx, retirement=retirement
        )

        assert sizes == (256,) + (MAX_STORAGE_METADATA,) * 5
        assert observed == retirement
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE receipts SET operation_id=printf('%0257d', 0)",
        "UPDATE receipts SET operation_id=hex(zeroblob(32768))",
        "UPDATE receipts SET operation=printf('%016385d', 0)",
        "UPDATE receipts SET result=printf('%016385d', 0)",
        "UPDATE receipts SET operation=zeroblob(65536)",
        "UPDATE receipts SET result=zeroblob(65536)",
        "UPDATE receipts SET operation_id=CAST(operation_id AS BLOB)",
        "UPDATE receipts SET operation=CAST(operation AS BLOB)",
        "UPDATE receipts SET result=CAST(result AS BLOB)",
        "UPDATE receipts SET operation_id=NULL",
        "UPDATE receipts SET result=NULL",
        "UPDATE receipts SET operation='{'",
        "UPDATE receipts SET result='{'",
        "UPDATE receipts SET operation_id=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET operation=CAST(x'ff' AS TEXT)",
        "UPDATE receipts SET result=CAST(x'ff' AS TEXT)",
        None,
    ],
    ids=[
        "long-key",
        "huge-key",
        "long-operation",
        "long-result",
        "huge-operation-blob",
        "huge-result-blob",
        "key-blob",
        "operation-blob",
        "result-blob",
        "null-key",
        "null-result",
        "malformed-operation",
        "malformed-result",
        "invalid-key-utf8",
        "invalid-operation-utf8",
        "invalid-result-utf8",
        "too-many-receipts",
    ],
)
async def test_release_bounds_receipts_before_materializing_corrupt_metadata(
    tmp_path: Path, kora_capture: Capture, change: str | None
) -> None:
    config = local_configuration(tmp_path / "store")
    ctx = context_for(kora_capture)
    initial = InspectedStorage(config)
    try:
        item = await retire(initial, "stage", ctx)
        await initial.observe_publication(item.stage, item.issued, ctx)
        with initial.control_state().transaction(write=True) as connection:
            if change is None:
                connection.executemany(
                    "INSERT INTO receipts (operation_id, owner_kind, owner_key, "
                    "semantic, operation, arguments, result) "
                    "SELECT ?1, owner_kind, owner_key, ?1, "
                    "json_set(operation, '$.operation_id', ?1), arguments, "
                    "json_set(result, '$.operation.operation_id', ?1) "
                    "FROM receipts WHERE semantic='begin'",
                    ((f"extra-{index}",) for index in range(22)),
                )
            else:
                connection.execute(change + " WHERE semantic='begin'")
        before = initial.resource_counts()
    finally:
        await initial.aclose()
    provider = InspectedStorage(config)
    try:
        with receipt_widths(LocalState.mutation_set.__code__) as widths:
            with pytest.raises(KoraProtocolError, match="storage_integrity"):
                await provider.release_stage(item.release, ctx)
        after = provider.resource_counts()

        assert len(widths) == min(before["receipts"], 23)
        assert all(
            key <= 256 and max(operation, result) <= MAX_STORAGE_METADATA
            for key, operation, result in widths
        )
        assert after == before
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    initial.assert_closed()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retained", "change"),
    [
        (False, "UPDATE receipts SET semantic=printf('%0257d', 0)"),
        (False, "UPDATE receipts SET semantic=''"),
        (False, "UPDATE receipts SET semantic=CAST(semantic AS BLOB)"),
        (False, "UPDATE receipts SET semantic=CAST(x'ff' AS TEXT)"),
        (False, "UPDATE receipts SET operation=printf('%016385d', 0)"),
        (False, "UPDATE receipts SET operation=CAST(operation AS BLOB)"),
        (False, "UPDATE receipts SET operation=CAST(x'ff' AS TEXT)"),
        (False, "UPDATE receipts SET operation='{'"),
        (False, "UPDATE receipts SET result=printf('%016385d', 0)"),
        (False, "UPDATE receipts SET result=CAST(result AS BLOB)"),
        (False, "UPDATE receipts SET result=CAST(x'ff' AS TEXT)"),
        (False, "UPDATE receipts SET result=''"),
        (False, "UPDATE receipts SET result='{'"),
        (False, "UPDATE receipts SET details=printf('%016385d', 0)"),
        (False, "UPDATE receipts SET details=CAST(details AS BLOB)"),
        (False, "UPDATE receipts SET details=CAST(x'ff' AS TEXT)"),
        (False, "UPDATE receipts SET details=''"),
        (False, "UPDATE receipts SET details='{'"),
        (True, "UPDATE receipts SET semantic='part-' || hex(zeroblob(32768))"),
        (True, "UPDATE receipts SET semantic=''"),
        (True, "UPDATE receipts SET semantic=CAST(semantic AS BLOB)"),
        (True, "UPDATE receipts SET semantic=CAST(x'706172742dff' AS TEXT)"),
        (True, "UPDATE receipts SET arguments=printf('%016385d', 0)"),
        (True, "UPDATE receipts SET arguments=CAST(arguments AS BLOB)"),
        (True, "UPDATE receipts SET arguments=CAST(x'ff' AS TEXT)"),
        (True, "UPDATE receipts SET arguments=''"),
        (True, "UPDATE receipts SET arguments='{'"),
        (False, 23),
        (False, 24),
        (True, 23),
        (True, 24),
    ],
)
async def test_stage_reads_bound_receipts_before_cleanup_or_accounting(
    tmp_path: Path, kora_capture: Capture, retained: bool, change: str | int
) -> None:
    root = tmp_path / "store"
    config = local_configuration(root)
    ctx = context_for(kora_capture)
    initial = InspectedStorage(config)
    try:
        stage, _, _ = await write_single_part(
            initial, "stage", b"data", ctx, begin_id="begin", part_id="part"
        )
        close = operation(initial.identity(), "retire", "retire_stage", stage)
        count = 2 if retained else 3
        with initial.control_state().transaction(write=True) as connection:
            if isinstance(change, int):
                connection.executemany(
                    "INSERT INTO receipts (operation_id, owner_kind, owner_key, "
                    "semantic, operation, arguments, result) "
                    "SELECT ?1, owner_kind, owner_key, ?1, operation, arguments, "
                    "result FROM receipts WHERE semantic='part-0'",
                    ((f"part-{index + 1}",) for index in range(change - count)),
                )
                count = change
            else:
                connection.execute(change + " WHERE semantic='part-0'")
    finally:
        await initial.aclose()
    provider = InspectedStorage(config)
    state = provider.control_state()
    method = (
        LocalState.retained_stage_bytes if retained else LocalState.stage_observations
    )

    def account() -> int:
        with state.transaction(synchronize=False) as connection:
            return state.retained_stage_bytes(connection, stage)

    try:
        attempt = (
            provider.io(account, control=True)
            if retained
            else provider.retire_stage(close, stage, ctx)
        )
        with receipt_widths(method.__code__) as widths:
            with pytest.raises(KoraProtocolError, match="storage_integrity"):
                await attempt
        after = provider.resource_counts()

        assert len(widths) == min(count, 23)
        assert all(
            key <= 256 and max(fields) <= MAX_STORAGE_METADATA
            for key, *fields in widths
        )
        assert after["receipts"] == count
        assert after["reserved_bytes"] == 8
        assert (root / "stages" / "0" / "part-0").read_bytes() == b"data"
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    initial.assert_closed()
    provider.assert_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read", [LocalState.stage_observations, LocalState.retained_stage_bytes]
)
async def test_stage_read_preserves_a_stricter_connection_limit(
    tmp_path: Path,
    kora_capture: Capture,
    read: Callable[[LocalState, Connection, StageRef], object],
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        stage, _, _ = await write_single_part(
            provider, "stage", b"data", ctx, begin_id="begin", part_id="part"
        )
        state = provider.control_state()
        with state.transaction(synchronize=False) as connection:
            connection.set_length_limit(4096)

            read(state, connection, stage)
            permitted = connection.execute("SELECT length(zeroblob(4096))").fetchone()

            assert permitted == (4096,)
            with pytest.raises(sqlite3.DataError):
                connection.execute("SELECT zeroblob(4097)")
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_pending_stage_read_preserves_nulls_and_allows_large_reservation_row(
    tmp_path: Path, kora_capture: Capture
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        spec = stage_spec(provider.identity(), "stage", b"data")
        begin = operation(provider.identity(), "begin", "begin_stage", spec)
        stage = await provider.begin_stage(begin, spec, ctx)
        arguments = StageWrite(version=1, stage=stage, spec=single_part(b"data"))
        write = operation(provider.identity(), "write", "write_part", arguments)
        state = provider.control_state()
        with state.transaction(write=True) as connection:
            state.register(
                connection, write, arguments, "stage", stage.stage_id, "part-0"
            )
            connection.execute(
                "UPDATE stages SET spec=printf('%-*s', ?, spec)",
                (MAX_STORAGE_METADATA,),
            )

        with state.transaction(write=True) as connection:
            _, pending = state.stage_observations(connection, stage)
            retained = state.retained_stage_bytes(connection, stage)
            state.reserve_stage(connection, stage, 2 * retained)
        request = await acknowledge_stage(provider, stage, (begin, write), ctx)
        released = await provider.release_stage(request, ctx)

        assert pending[0] == "part-0"
        assert pending[1].operation == write
        assert pending[1].state == "pending"
        assert pending[1].result is pending[2] is None
        assert retained == 4
        assert released.state == "released"
    finally:
        await provider.aclose()
    provider.assert_closed()


@pytest.mark.asyncio
async def test_corrupt_key_rolls_back_retirement_until_repaired(
    tmp_path: Path, kora_capture: Capture
) -> None:
    provider = InspectedStorage(local_configuration(tmp_path / "store"))
    ctx = context_for(kora_capture)
    try:
        spec = stage_spec(provider.identity(), "stage", b"data")
        begin = operation(provider.identity(), "begin", "begin_stage", spec)
        stage = await provider.begin_stage(begin, spec, ctx)
        close = operation(provider.identity(), "retire", "retire_stage", stage)
        state = provider.control_state()
        with state.transaction(write=True) as connection:
            connection.execute("UPDATE receipts SET operation_id=CAST(x'ff' AS TEXT)")

        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await provider.retire_stage(close, stage, ctx)
        pending = await provider.observe(close, ctx)
        with state.transaction(write=True) as connection:
            record = state.stage(connection, stage)
            connection.execute(
                "UPDATE receipts SET operation_id='begin' WHERE semantic='begin'"
            )
        retry = await provider.retire_stage(close, stage, ctx)

        assert pending.state == "pending"
        assert record is not None
        assert record[1:3] == ("retiring", 2 * spec.total_size)
        assert retry.completed
        assert provider.epoch() == 0
    finally:
        await provider.aclose()
    provider.assert_closed()


async def prepare_full_stage(
    provider: InspectedStorage, ctx: ProtocolContext
) -> tuple[StageRef, tuple[StorageOperationRef, ...]]:
    identity = provider.identity()
    spec = stage_spec(identity, "s" * (256 - len("-retire")), b"a" * 15 + b"bc")
    begin = operation(identity, "b" * 256, "begin_stage", spec)
    stage = await provider.begin_stage(begin, spec, ctx)

    def piece(index: int, payload: bytes) -> tuple[PartSpec, StorageOperationRef]:
        part = PartSpec(
            version=1,
            index=index,
            byte_offset=index,
            size=len(payload),
            digest=digest(payload),
            final=index == 15,
        )
        write = operation(
            identity,
            f"{index:0256d}",
            "write_part",
            StageWrite(version=1, stage=stage, spec=part),
        )
        return part, write

    issued = [begin]
    parts: list[ManifestPart] = []
    for index in range(15):
        part, write = piece(index, b"a")
        issued.append(write)
        saved = await provider.write_part(write, stage, part, BytesSource(b"a"), ctx)
        parts.append(
            ManifestPart(version=1, spec=part, part_identity=saved.part_identity)
        )
    part, failed = piece(15, b"bc")
    with pytest.raises(KoraProtocolError, match="storage_conflict"):
        await provider.write_part(failed, stage, part, BytesSource(b"b"), ctx)
    capture = operation(
        identity,
        "c" * 256,
        "capture_prefix",
        PrefixCapture(version=1, stage=stage, source_spec=part, count=1),
    )
    prefix = await provider.capture_prefix(
        capture, stage, part, 1, BytesSource(b"bc"), ctx
    )
    manifest = StageManifest(
        version=1,
        stage=stage,
        parts=tuple(parts),
        prefix=ManifestPrefix(
            version=1,
            source_spec=part,
            count=prefix.count,
            digest=prefix.digest,
            private_identity=prefix.private_identity,
        ),
    )
    seal = operation(identity, "s" * 256, "seal_stage", manifest)
    sealed = await provider.seal_stage(seal, stage, manifest, ctx)
    request = preparation_request(identity, "p" * 256, sealed, 1, digest(b"p"))
    prepared = await provider.prepare_content(request, BytesSource(b"p"), ctx)
    promotion = promotion_request(
        identity,
        "m" * 256,
        prepared,
        content_address(identity, prepared.payload_digest),
    )
    await provider.promote(promotion, ctx)
    return stage, (
        *issued,
        failed,
        capture,
        seal,
        request.operation,
        promotion.operation,
    )


@pytest.mark.asyncio
async def test_retire_observe_and_release_all_22_receipts_at_metadata_limits(
    tmp_path: Path, kora_capture: Capture
) -> None:
    identities = count()
    provider = InspectedStorage(
        local_configuration(tmp_path / "store"),
        new_identity=lambda: f"{next(identities):0256d}",
    )
    ctx = context_for(kora_capture)
    try:
        stage, issued = await prepare_full_stage(provider, ctx)
        state = provider.control_state()
        with state.transaction(write=True) as connection:
            sizes = connection.execute(
                "UPDATE receipts SET operation=printf('%-*s', ?, operation), "
                "result=printf('%-*s', ?, result) WHERE semantic='begin' "
                "RETURNING octet_length(operation_id), octet_length(operation), "
                "octet_length(result)",
                (MAX_STORAGE_METADATA, MAX_STORAGE_METADATA),
            ).fetchone()
            connection.execute(
                "UPDATE receipts SET arguments=printf('%-*s', ?, arguments), "
                "details=printf('%-*s', ?, details) WHERE semantic='part-0'",
                (MAX_STORAGE_METADATA, MAX_STORAGE_METADATA),
            )

        request = await acknowledge_stage(provider, stage, issued, ctx)
        with state.transaction(synchronize=False) as connection:
            retained = state.retained_stage_bytes(connection, stage)
        before = provider.resource_counts()
        released = await provider.release_stage(request, ctx)
        after = provider.resource_counts()

        assert sizes == (256, MAX_STORAGE_METADATA, MAX_STORAGE_METADATA)
        assert before["receipts"] == 22
        assert retained == 18
        assert not (tmp_path / "store" / "stages" / "0").exists()
        assert released.state == "released"
        assert after["receipts"] == after["stage_rows"] == 0
        assert provider.epoch() == 1
    finally:
        await provider.aclose()
    provider.assert_closed()
