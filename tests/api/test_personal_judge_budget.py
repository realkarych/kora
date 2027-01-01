import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.judge_worker import JudgeInstallation
from kora.api.review_judge import (
    PersonalProvider,
    PersonalReply,
    configured_judge,
    evaluate_request,
    judge_timeout,
)
from kora.api.run_result_route import RunResultRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.engine.judge import Citation, JudgeProfile, JudgeRequest, Verdict
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.run_review import Assessment
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.personal_dag_support import preparer, storage_dir
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, api_capture, client_for
from tests.api.test_custom_run_review import ROUTE, ROUTING, record
from tests.api.test_judge_actions import Peer
from tests.api.test_judge_settings import CHECK, change, deployed
from tests.api.test_live_benchmark import Harness, paired_operation
from tests.api.test_review_judge import CONFIG, Bridge, remote
from tests.api.test_run_review import (
    ASSESS,
    DRAFT,
    HEADERS,
    PATH,
    recorded,
)
from tests.engine.test_judge import request as judge_request
from tests.plugins.authentication.support import AuthorityClock
from tests.support.review_deadlines import ReviewLoop

__all__ = ["api_capture", "preparer", "storage_dir"]

BASE = Assessment(
    task_id="T1",
    checker="ci_decision.v1",
    check="pass",
    reason=None,
    step="triage",
    attempt_id="att",
    evidence="a" * 64,
    judge="unavailable",
    rubric="ci_quote.v1",
    needs_human_review=True,
)


@dataclass
class LocalJudge(PersonalProvider):
    inputs: int = 32256
    outputs: int = 512
    invalid: bool = False
    calls: list[JudgeRequest] = field(default_factory=list[JudgeRequest])

    @property
    def profile(self) -> JudgeProfile:
        return JudgeProfile(
            model="offline", harness="personal_pi_v1", settings_digest="a" * 64
        )

    async def evaluate(self, request: JudgeRequest) -> PersonalReply:
        self.calls.append(request)
        return PersonalReply(
            profile=self.profile,
            request_digest=request.digest,
            verdict=Verdict(
                label="supports",
                rationale="Verified",
                citations=tuple(
                    Citation(
                        ref=fact.ref,
                        quote="invented" if self.invalid else fact.excerpt[:16],
                    )
                    for fact in request.facts
                ),
            ),
            input_tokens=self.inputs,
            output_tokens=self.outputs,
            cost_microusd=None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("personal", "inputs", "outputs", "invalid", "expected"),
    [
        (True, 32256, 512, False, "supports"),
        (True, 32257, 512, False, "error"),
        (True, 10, 513, False, "error"),
        (True, 32256, 512, True, "error"),
        (False, 3584, 512, False, "supports"),
        (False, 3585, 512, False, "error"),
        (False, 10, 513, False, "error"),
    ],
)
async def test_only_personal_providers_get_the_larger_budget(
    personal: bool, inputs: int, outputs: int, invalid: bool, expected: str
) -> None:
    packet = judge_request()
    local = LocalJudge(inputs, outputs, invalid)
    bridge = Bridge(
        {"Content-Type": "application/json"}, inputs=inputs, outputs=outputs
    )
    provider = local if personal else remote(bridge, ("8.8.8.8",))
    start = asyncio.get_running_loop().time()
    timer = asyncio.timeout_at(start + (12 if personal else 5))

    async with timer:
        result = await evaluate_request(provider, packet, BASE, timer)

    assert result.judge == expected
    assert result.needs_human_review
    assert (result.input_tokens, result.output_tokens) == (inputs, outputs)
    assert bool(result.citation) == (expected == "supports")
    assert len(local.calls) + len(bridge.calls) == 1
    assert judge_timeout(provider) == (30 if personal else 3)
    assert timer.when() == start + (35 if personal else 5)


@pytest.mark.parametrize("interrupt", ["invocation", "route", "caller"])
def test_personal_turn_deadline_and_cancellation_release_the_only_call(
    interrupt: str,
) -> None:
    packet = judge_request()
    started = asyncio.Event()
    released = asyncio.Event()
    loop = ReviewLoop()

    class WaitingJudge(LocalJudge):
        async def evaluate(self, request: JudgeRequest) -> PersonalReply:
            self.calls.append(request)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()
            raise AssertionError

    provider = WaitingJudge()

    async def run() -> Assessment:
        elapsed = 8 if interrupt == "route" else 0
        async with asyncio.timeout(12 - elapsed) as timer:
            return await evaluate_request(provider, packet, BASE, timer)

    async def exercise() -> None:
        before = loop.time()
        task = asyncio.create_task(run())
        await asyncio.wait_for(started.wait(), 2)
        assert any(before + 30 <= when <= loop.time() + 30 for when in loop.deadlines)

        if interrupt == "caller":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif interrupt == "route":
            loop.advance = 28
            with pytest.raises(TimeoutError):
                await task
        else:
            loop.advance = 31
            result = await task
            assert result.judge == "unavailable"

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())

    assert released.is_set()
    assert provider.calls == [packet]


@pytest.mark.parametrize(
    ("mode", "seconds"),
    [("off", 5), ("https", 5), ("worker", 15), ("benchmark", 12), ("personal", 12)],
)
def test_review_deadline_only_extends_on_personal_dispatch(
    database_settings: DatabaseSettings, api_capture: Capture, mode: str, seconds: int
) -> None:
    loop = ReviewLoop()

    class SlowJudge(LocalJudge):
        async def evaluate(self, request: JudgeRequest) -> PersonalReply:
            loop.advance += 20
            await asyncio.sleep(0)
            return await super().evaluate(request)

    provider = SlowJudge()
    check: JsonObject = {
        "action": "assess",
        "task_id": "T1",
        "expected": "get_upstream_log",
    }
    requests: list[tuple[JsonObject | None, int]] = [(None, 5), (DRAFT, seconds)]
    if mode == "personal":
        requests.extend(
            [
                ({"key": "plain", "operation": check}, 12),
                ({"key": "skip", "operation": check | {"judge": False}}, 12),
                (ASSESS, 35),
                (ASSESS, 12),
            ]
        )
    responses: list[bytes] = []

    async def exercise(database: Database) -> None:
        saved = await recorded(database)
        app = create_application(
            StaticTokenAuthenticator({}, database),
            api_capture.diagnostics,
            AuthorityClock(),
            RequestIds(),
            run_result=RunResultRoute(database, saved.read),
            review_provider=provider
            if mode == "personal"
            else configured_judge(CONFIG)
            if mode == "https"
            else None,
            judge_installation=JudgeInstallation({}, Peer())
            if mode == "worker"
            else None,
            benchmark_provider=Harness() if mode == "benchmark" else None,
        )
        path = PATH.format(run=saved.request.cases[0].baseline_run_id)
        async with client_for(app) as client:
            if mode in ("benchmark", "personal"):
                operation = await paired_operation(client, path, saved)
                requests.insert(2, ({"key": "compare", "operation": operation}, 12))
            for command, limit in requests:
                loop.deadlines.clear()
                before = loop.time()
                initial = loop.advance

                response = (
                    await client.get(path, headers=HEADERS)
                    if command is None
                    else await client.post(path, json=command, headers=HEADERS)
                )
                after = loop.time() - (loop.advance - initial)

                assert response.status_code == 200, response.text
                assert any(
                    before + limit <= when <= after + limit for when in loop.deadlines
                )
                assert any(
                    before + 35 <= when <= after + 35 for when in loop.deadlines
                ) == (limit == 35)
                responses.append(response.content)

    async def run() -> None:
        database = Database(database_settings)
        try:
            await exercise(database)
        finally:
            await database.close()

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(run())

    if mode == "personal":
        assert responses[-2] == responses[-1]
        assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_saved_consent_checks_each_complete_utf8_source_before_dispatch(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    provider = LocalJudge()
    size = len(
        canonical_bytes({"inputs": {"parcel": {"country": "FR", "address": ""}}})
    )
    address = "é" + "x" * (2048 - size - len("é".encode()))
    async with deployed(database, storage_dir, api_capture, preparer) as test:
        accepted, too_big = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING.replace("country: str", "country: str\n    address: str"),
            {"route": ROUTE},
            (
                {"country": "FR", "address": address},
                {"country": "FR", "address": address + "!"},
            ),
        )
        assert test.issued.cli_credential
        owner = authorization(test.issued.cli_credential)
        test.service.judge_installation = None
        test.service.review_provider = provider
        path = PATH.format(run=accepted)
        async with client_for(test.service.application(preparer)) as client:
            initial = (await client.get(path, headers=owner)).json()["judge_settings"]
            saved = await client.post(
                path, headers=owner, json=change(initial["revision"], inputs=True)
            )
            revision = saved.json()["judge_settings"]["revision"]
            command = {
                "key": "check",
                "operation": CHECK | {"judge_revision": revision},
            }

            result = await client.post(path, headers=owner, json=command)
            replay = await client.post(path, headers=owner, json=command)
            blocked = await client.post(
                PATH.format(run=too_big), headers=owner, json=command
            )

    assert result.json()["entry"]["assessment"]["judge"] == "supports"
    assert replay.content == result.content
    assert blocked.json()["entry"]["assessment"]["judge"] == "insufficient_evidence"
    [packet] = provider.calls
    output, inputs = packet.facts
    assert output.source == "step_output"
    assert inputs.source == "step_input"
    assert len(inputs.excerpt.encode()) == 2048
