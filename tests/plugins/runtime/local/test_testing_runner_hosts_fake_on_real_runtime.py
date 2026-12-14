import json
from functools import partial
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import kora_capture
from kora.ir import ErrorClass
from kora.ir.json import parse_json_object
from kora.observability.catalog import RESERVED_KEYS
from kora.plugins.runtime.local.completed import recorded_exited
from kora.protocols.runtime import SessionResultObservation
from kora.runner.identity import NativeIdentityReader
from kora.runner.registry import Completed
from kora.testing.local import script_chunks, script_item, unless_busy
from kora.testing.script import FakeScript
from tests.plugins.harness.fake.fake_support import result, turn
from tests.plugins.runtime.local.test_command import journal_events
from tests.plugins.runtime.local.test_completion import completed_entry
from tests.plugins.runtime.local.testing_support import (
    attempt,
    completed_script,
    composition,
    records,
    transfer_outcomes,
)
from tests.support.local_peers import until

__all__ = ["kora_capture"]


@pytest.mark.asyncio
async def test_testing_runner_hosts_fake_on_real_runtime_agent(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path, kora_capture) as local:
        source = completed_script()
        item = script_item(source.serialise())

        handle = await local.run_agent("attempt-1", source)
        result = await unless_busy(
            lambda: local.runtime.session_observation(handle, local.ctx)
        )
        await unless_busy(lambda: local.runtime.quiescence(handle, local.ctx))
        entry = completed_entry(local.runtime)
        await until(lambda: recorded_exited(NativeIdentityReader(), entry.runner))
        status = await local.runtime.status(handle, local.ctx)
        events = records(local)
        transfer = [event for event in events if event.kind == "transfer.materialised"]
        prepared = next(
            event for event in events if event.kind == "runner.workspace_prepared"
        )
        session = next(event for event in events if event.kind == "runner.session_spec")

        assert ("materialised", "INFO") in transfer_outcomes(local)
        assert isinstance(result, SessionResultObservation)
        assert result.result.stop_reason == "completed"
        assert status.exit_code == 0
        assert len(transfer) == 1
        assert transfer[0].data == {
            "name": item.name,
            "size": item.size,
            "sha256": item.sha256,
        }
        assert prepared.data["commit"] == local.commit
        assert transfer[0].i < session.i
        assert prepared.i < session.i
        script = attempt(local) / "control/script/script.json"
        assert script.read_bytes() == source.serialise()
        assert not script.is_relative_to(
            Path((await local.workload("attempt-1", source)).workspace.root)
        )


@pytest.mark.asyncio
async def test_testing_runner_correlates_fake_harness_diagnostics(
    tmp_path: Path, kora_capture: Capture
) -> None:
    attempts = (("attempt-1", "candidate-a", 7), ("attempt-2", "candidate-b", 8))
    completion_event = "harness.fake.session_finished"
    components = {
        "runner.agent.session_started": "runner.agent",
        "runner.agent.session_finished": "runner.agent",
        completion_event: "harness.fake",
    }
    identities = NativeIdentityReader()

    async with composition(tmp_path, kora_capture) as local:
        for attempt_id, marker, score in attempts:
            candidate_text = json.dumps(
                {"event": completion_event, "attempt_id": marker}
            )
            source = FakeScript.model_validate(
                {
                    "end": "completed",
                    "on_interrupt": "acknowledge",
                    "steps": [
                        turn("message-1", candidate_text),
                        {
                            "kind": "output",
                            "source": "structured_output",
                            "value": {"score": score},
                        },
                        result(),
                    ],
                }
            )

            handle = await local.run_agent(attempt_id, source)
            await unless_busy(partial(local.runtime.quiescence, handle, local.ctx))
            registry = local.runtime.registry
            entry = registry.entry(registry.key(handle.attempt_id))
            assert isinstance(entry, Completed)
            await until(partial(recorded_exited, identities, entry.runner))
            observation = await local.runtime.session_observation(handle, local.ctx)
            directory = attempt(local, attempt_id)
            log = (directory / "runner.log").read_text(encoding="utf-8")
            diagnostics = [
                parse_json_object(json.loads(line)) for line in log.splitlines()
            ]
            journal = journal_events(directory / "journal.jsonl")
            await local.runtime.release(handle, local.ctx)

            assert handle.attempt_id == attempt_id
            for event, component in components.items():
                matching = [
                    (
                        record.get("attempt_id"),
                        record.get("component"),
                        record.get("level"),
                    )
                    for record in diagnostics
                    if record.get("event") == event
                ]
                assert matching == [(attempt_id, component, "INFO")], event
            assert all(
                candidate_marker not in log for _, candidate_marker, _ in attempts
            )
            assert all(
                other_attempt == attempt_id or other_attempt not in log
                for other_attempt, _, _ in attempts
            )
            assert [
                event.data.get("text") for event in journal if event.kind == "turn"
            ] == [candidate_text]
            assert isinstance(observation, SessionResultObservation)
            assert observation.result.stop_reason == "completed"
            assert observation.result.output is not None
            assert observation.result.output.source == "structured_output"
            assert observation.result.output.value == {"score": score}
            assert not directory.exists()


@pytest.mark.asyncio
async def test_testing_runner_counts_dropped_harness_observations(
    tmp_path: Path, kora_capture: Capture
) -> None:
    marker = "discarded-turn-contents"
    diagnostic = "runner.agent.observations_dropped"
    source = FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [
                turn("message-1"),
                turn("message-2"),
                turn("message-3", marker),
                turn("message-4", marker),
                result(),
            ],
        }
    )
    attempt_id = "attempt-1"
    async with composition(tmp_path, kora_capture) as local:
        workload = await local.workload(attempt_id, source)
        limited = workload.model_copy(
            update={"limits": {**workload.limits, "max_events": 2}}
        )
        buffer = source.serialise()
        handle = await local.runtime.submit(limited, local.ctx)
        await local.runtime.transfer_in(
            handle, script_item(buffer), script_chunks(buffer), local.ctx
        )
        await unless_busy(lambda: local.runtime.start(handle, local.ctx))
        await unless_busy(lambda: local.runtime.quiescence(handle, local.ctx))
        entry = completed_entry(local.runtime)
        await until(lambda: recorded_exited(NativeIdentityReader(), entry.runner))
        observation = await local.runtime.session_observation(handle, local.ctx)
        directory = attempt(local)
        output = (directory / "runner.log").read_text(encoding="utf-8")
        log = [parse_json_object(json.loads(line)) for line in output.splitlines()]
        journal = records(local)
        await local.runtime.release(handle, local.ctx)

        assert isinstance(observation, SessionResultObservation)
        assert observation.result.turns == 2
        assert observation.result.stop_reason == "max_events"
        assert observation.result.error_class is ErrorClass.EVENTS_EXHAUSTED
        assert observation.journal_complete
        assert [
            event.data["message_id"] for event in journal if event.kind == "turn"
        ] == [
            "message-1",
            "message-2",
        ]
        assert diagnostic not in {event.kind for event in journal}
        assert marker not in output
        assert not directory.exists()
        [record] = [record for record in log if record.get("event") == diagnostic]
        assert record.keys() == RESERVED_KEYS | {"attempt_id", "category", "count"}
        assert record["attempt_id"] == attempt_id
        assert record["component"] == "runner.agent"
        assert record["level"] == "INFO"
        assert record["category"] == "turn"
        assert record["count"] == 2


@pytest.mark.asyncio
async def test_testing_runner_hosts_fake_on_real_runtime_command(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path, kora_capture) as local:
        before = {
            str(path.relative_to(local.remote)): path.read_bytes()
            for path in local.remote.rglob("*")
            if path.is_file()
        }

        handle = await local.run_command("attempt-1")
        observation = await unless_busy(
            lambda: local.runtime.command_observation(handle, local.ctx)
        )
        await unless_busy(lambda: local.runtime.quiescence(handle, local.ctx))
        after = {
            str(path.relative_to(local.remote)): path.read_bytes()
            for path in local.remote.rglob("*")
            if path.is_file()
        }

        assert observation.exit_code == 0
        assert before == after
