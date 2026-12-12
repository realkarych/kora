from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import kora_capture
from kora.executor.digests import object_digest
from kora.ir.cost import PriceRevision
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.runtime.local.agent_outputs import (
    StructuredCandidateMissing,
    prepare_agent_output_sources,
)
from kora.plugins.runtime.local.completed import recorded_exited
from kora.plugins.runtime.local.runtime import SessionFinalizationRead
from kora.protocols.agent_session_snapshot import (
    AgentSessionPriceMismatch,
    AgentSessionSourceMismatch,
)
from kora.protocols.harness import AgentExecution, SessionSpec
from kora.protocols.runtime import Workload
from kora.runner.identity import NativeIdentityReader
from kora.runner.registry import Completed
from kora.runner.session_result import FINALIZATION_NAME, RESULT_DIRECTORY, RESULT_NAME
from kora.testing.local import (
    TESTING_PRICE_TABLE,
    script_chunks,
    script_item,
    unless_busy,
)
from kora.testing.script import FakeScript
from tests.plugins.harness.fake.fake_support import result, tool_call, turn, usage
from tests.plugins.runtime.local.testing_support import attempt, composition
from tests.support.local_peers import until
from tests.support.local_runtime import protocol_error

__all__ = ["kora_capture"]

PRICES = PriceRevision.model_validate(
    TESTING_PRICE_TABLE.model_dump(mode="json")
    | {
        "prices": {
            "fake-model": {
                "input": "1",
                "cached_input": None,
                "cache_creation_5m": None,
                "cache_creation_1h": None,
                "output": "2",
                "reasoning": None,
            }
        }
    }
)


@asynccontextmanager
async def live_result(
    root: Path, capture: Capture, output: JsonObject | None
) -> AsyncGenerator[tuple[SessionFinalizationRead, Workload]]:
    steps = [
        turn("turn-1", "local output"),
        tool_call("Read", "denied-read", arguments={"file_path": "seed.txt"}),
        usage("turn-1", 1),
    ]
    if output is not None:
        steps.append(output)
    script = FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [*steps, result()],
        }
    )
    async with composition(root, capture) as local:
        runtime, ctx = local.runtime, local.ctx
        work = await local.workload("attempt-1", script)
        assert work.session_spec is not None
        spec = SessionSpec.model_validate(
            work.session_spec.model_dump(mode="json")
            | {"price_table": PRICES.model_dump(mode="json")}
        )
        request = AgentExecution.model_validate(
            {
                **work.execution_request,
                "policy_layers": {
                    "namespace": {"allow": [], "deny": []},
                    "node": {"allow": [], "deny": ["Read"]},
                },
            }
        ).model_dump(mode="json")
        work = work.model_copy(
            update={
                "execution_request": request,
                "execution_request_digest": object_digest(request),
                "session_spec": spec,
            }
        )
        handle = await runtime.submit(work, ctx)
        payload = script.serialise()
        await runtime.transfer_in(
            handle, script_item(payload), script_chunks(payload), ctx
        )
        await unless_busy(lambda: runtime.start(handle, ctx))
        read = await unless_busy(lambda: runtime.session_finalization(handle, ctx))
        try:
            path = attempt(local) / "control" / RESULT_DIRECTORY
            references = read.receipt.references
            sibling: JsonObject = {
                "format": "kora.local.session-finalization/1",
                "checked_result": references.checked_result.model_dump(mode="json"),
                "finalization": read.facts.model_dump(mode="json"),
            }
            for name, reference, expected in (
                (
                    RESULT_NAME,
                    references.checked_result,
                    read.observation.model_dump(mode="json"),
                ),
                (FINALIZATION_NAME, references.finalization, sibling),
            ):
                body = (path / name).read_bytes()
                assert body == canonical_bytes(expected)
                assert (reference.name, reference.size, reference.digest) == (
                    name,
                    len(body),
                    f"sha256:{sha256(body).hexdigest()}",
                )
            yield read, work
        finally:
            await unless_busy(lambda: runtime.quiescence(handle, ctx))
            entry = await runtime.entry(runtime.registry.key(handle.attempt_id))
            assert isinstance(entry, Completed)
            await until(lambda: recorded_exited(NativeIdentityReader(), entry.runner))
            await runtime.release(handle, ctx)
            assert not attempt(local).exists()
            error = await protocol_error(
                runtime.session_finalization(handle, ctx, receipt=read.receipt)
            )
            assert error.code == "attempt_retired"


@pytest.mark.asyncio
async def test_prepare_both_sources_from_one_live_result(
    tmp_path: Path, kora_capture: Capture
) -> None:
    output: JsonObject = {
        "kind": "output",
        "source": "structured_output",
        "value": {"score": 7, "label": "private-candidate"},
    }
    async with live_result(tmp_path, kora_capture, output) as (read, work):
        prepare = partial(prepare_agent_output_sources, read, worker_id="local-worker")
        sources = prepare(work, PRICES)
        facts = read.facts
        spec = work.session_spec
        assert spec is not None
        assert facts.attempt_id == work.attempt_id == sources.attempt_id
        assert facts.execution_domain_id == work.execution_domain_id
        assert facts.submitter.dispatcher_id == work.dispatcher_id
        assert facts.submitter.process == work.dispatcher_process
        assert facts.request_digest == object_digest(work.execution_request)
        assert facts.session_spec_digest == object_digest(spec.model_dump(mode="json"))
        assert sources.node_path == "graph.node"
        binding = canonical_bytes(
            {
                "facts": facts.model_dump(mode="json"),
                "references": read.receipt.references.model_dump(mode="json"),
            }
        )
        assert sources.source_binding_digest == sha256(binding).hexdigest()
        observed = read.observation.result
        assert observed.harness == "fake"
        (row,) = observed.usage
        assert observed.denials.total == 1
        expected_session = canonical_bytes(
            {
                "metadata": {
                    "harness": "claude",
                    "installed_version": "fake-1",
                    "session_id": observed.session_id,
                    "billing_class": None,
                    "usage": [
                        row.model_dump(mode="json", exclude={"source"})
                        | {"usd_estimate": "0.000025"}
                    ],
                    "usage_coverage": observed.usage_coverage.model_dump(mode="json"),
                    "price_table_id": PRICES.id,
                    "turns": 1,
                    "duration_ms": facts.duration_ms,
                    "stop_reason": "completed",
                    "provenance": {"worker_id": "local-worker", "image_digest": None},
                },
                "denials": observed.denials.model_dump(mode="json")
                | {"complete": True},
                "transcript": {"capture": "unavailable"},
            }
        )
        for changed in (
            {"attempt_id": "other"},
            {"execution_domain_id": "other"},
            {"dispatcher_id": "other"},
            {"dispatcher_process": None},
            {"execution_request_digest": object_digest({})},
            {
                "execution_request": {
                    **work.execution_request,
                    "node_path": "graph.other",
                }
            },
            {"session_spec": spec.model_copy(update={"prompt": "another prompt"})},
        ):
            with pytest.raises(AgentSessionSourceMismatch):
                prepare(work.model_copy(update=changed), PRICES)
        with pytest.raises(AgentSessionPriceMismatch):
            prepare(work, TESTING_PRICE_TABLE)
        candidate = observed.output
        assert candidate is not None
        cast(JsonObject, candidate.value)["score"] = 8
        with pytest.raises(AgentSessionSourceMismatch) as mismatch:
            prepare(work, PRICES)
        assert "private-candidate" not in str(mismatch.value)

    for source, expected in (
        (sources.summary, b'{"label":"private-candidate","score":7}'),
        (sources.session, expected_session),
    ):
        assert source.payload == expected
        assert source.size == len(expected)
        assert source.digest == sha256(expected).hexdigest()
        assert source.digest not in repr(source)
    diagnostics = repr(kora_capture.finish())
    assert "private-candidate" not in diagnostics
    assert sources.source_binding_digest not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["structured_output", "result_text", None])
async def test_distinguish_structured_null_text_and_absence(
    tmp_path: Path, kora_capture: Capture, kind: str | None
) -> None:
    output: JsonObject | None = None
    if kind is not None:
        output = {"kind": "output", "source": kind, "value": None}
    async with live_result(tmp_path, kora_capture, output) as (read, work):
        prepare = partial(
            prepare_agent_output_sources, read, work, PRICES, worker_id="local-worker"
        )
        candidate = read.observation.result.output
        assert (candidate.source if candidate is not None else None) == kind
        if kind == "structured_output":
            assert prepare().summary.payload == b"null"
        else:
            with pytest.raises(StructuredCandidateMissing):
                prepare()
