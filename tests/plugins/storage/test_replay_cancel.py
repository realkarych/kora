import asyncio
import gc
import weakref
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.storage_support import (
    BytesSource,
    preparation_request,
    seal_repeated,
    single_part,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import PartRef, PreparedContentRef
from tests.measurements.storage_lifetime_workload import InterruptedSource
from tests.plugins.storage.configuration import local_configuration
from tests.plugins.storage.inspection import InspectedStorage


def test_refused_replay_releases_supplied_bytes_without_cyclic_collection(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async def scenario() -> None:
        provider = InspectedStorage(local_configuration(tmp_path / "store"))
        context = context_for(kora_capture)
        source = BytesSource(b"x" * 65536)
        reference = weakref.ref(source)
        collecting = gc.isenabled()
        try:
            upload = await seal_repeated(provider, "replay", 65536, context)
            part = single_part(b"k" * 65536)

            gc.disable()
            try:
                await provider.write_part(
                    upload.operations[1], upload.content.stage, part, source, context
                )
            except KoraProtocolError as error:
                reason = error.code
            else:
                raise AssertionError("replay accepted changed bytes")
            closed = source.closed
            del source
        finally:
            try:
                await provider.aclose()
                released = reference() is None
            finally:
                if collecting:
                    gc.enable()

        assert reason == "storage_conflict"
        assert closed
        assert released
        provider.assert_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["write_part", "prepare_content"])
def test_artifact_storage_replay_validates_supplied_bytes_on_cancel(
    tmp_path: Path, kora_capture: Capture, kind: str
) -> None:
    async def scenario() -> None:
        configuration = local_configuration(tmp_path / "store")
        provider = InspectedStorage(configuration)
        context = context_for(kora_capture)
        try:
            upload = await seal_repeated(provider, "replay", 65536, context)
            request = preparation_request(
                provider.identity(),
                "prepare",
                upload.content,
                65536,
                upload.content.payload_digest,
            )
            from kora.conformance.storage_support import RepeatedSource

            if kind == "prepare_content":
                await provider.prepare_content(request, RepeatedSource(65536), context)
                selected = request.operation
            else:
                selected = upload.operations[1]
            before = await provider.observe(selected, context)
            directory = tmp_path / "store" / "stages" / "0"
            inodes = {
                path.name: (path.stat().st_ino, path.stat().st_size)
                for path in directory.iterdir()
            }
            inventory = provider.resource_counts()
            source = InterruptedSource(65536, True, lambda: None)

            async def replay() -> PartRef | PreparedContentRef:
                if kind == "prepare_content":
                    return await provider.prepare_content(request, source, context)
                return await provider.write_part(
                    selected,
                    upload.content.stage,
                    single_part(b"k" * 65536),
                    source,
                    context,
                )

            pending = asyncio.create_task(replay())
            try:
                await asyncio.wait_for(source.entered.wait(), 5)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            finally:
                source.released.set()
                await provider.aclose()
            recovered = InspectedStorage(configuration)
            try:
                after = await recovered.observe(selected, context)
                settled = recovered.resource_counts()
                actual = {
                    path.name: (path.stat().st_ino, path.stat().st_size)
                    for path in directory.iterdir()
                }
            finally:
                await recovered.aclose()
        finally:
            await provider.aclose()

        assert source.closed
        assert source.offset == 65536
        assert before == after
        assert inodes == actual
        assert inventory == settled
        provider.assert_closed()
        recovered.assert_closed()

    asyncio.run(scenario())
