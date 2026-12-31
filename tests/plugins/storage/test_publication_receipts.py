import asyncio
import threading
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.storage_support import (
    BytesSource,
    operation,
    single_part,
    stage_release,
    stage_spec,
)
from kora.plugins.storage.files import RootAnchor
from kora.plugins.storage.local import LocalStorageConfiguration
from kora.plugins.storage.receipts import IssuedMutation
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import (
    StageRef,
    StageReleaseRequest,
    StageWrite,
    StorageLimits,
)
from kora.sqlite.driver import Connection
from tests.measurements.storage_lifetime_resources import process_ownership
from tests.plugins.storage.activity import StorageBarrierActivity
from tests.plugins.storage.configuration import local_configuration
from tests.plugins.storage.inspection import InspectedStorage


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
