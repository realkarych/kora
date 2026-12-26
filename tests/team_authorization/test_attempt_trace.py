import pytest

from kora.api.routes import RouteName
from kora.client.team_http_worker import TeamHttpWorkerClient
from kora.conformance.capture import Capture
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
)
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_http_worker import (
    open_http_worker,
    report_http_turn,
)
from tests.team_authorization.test_team_worker import ANSWER, PARAMS, TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_team_only_exposes_server_validated_failure_to_transcript_reader(
    case: TeamCase, api_capture: Capture
) -> None:
    rejected = "private-worker-output"
    case.runner.answer = {**ANSWER, "M1": rejected}
    async with open_http_worker(case) as harness:
        attempt_id = harness.claim.attempt_id
        path = RouteName.ATTEMPT_TRACE.format(
            ns="default", run=harness.run_id, attempt="att_" + attempt_id
        )
        operator = {"authorization": "Bearer " + harness.user_token}
        reader = await case.login(harness.browser, "colleague")
        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker:
            await worker.seal(attempt_id, harness.seal_request())
            result = await report_http_turn(case, harness)

            completion = await worker.complete(
                attempt_id, harness.complete_request(result=result)
            )
        denied = await harness.browser.get(path, headers=operator)
        outline = await harness.browser.get(path, headers=reader)
        prompt = await harness.browser.get(path + "?view=prompt", headers=reader)
        events = await harness.browser.get(
            path.partition("/attempts/")[0] + "/events", headers=operator
        )

    assert completion.outcome == "failed"
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "API005"
    assert outline.status_code == prompt.status_code == events.status_code == 200
    trace = AttemptTraceOutlineResponse.model_validate_json(outline.content)
    assert trace.error_class == "artifact_invalid"
    assert trace.request_state == "dispatched"
    assert trace.harness == case.service.harness
    assert trace.model == "fixture"
    assert trace.validation_diagnosis is not None
    assert trace.validation_diagnosis.rule == "enum"
    assert trace.validation_diagnosis.instance_path == "/M1"
    assert trace.validation_diagnosis.expected is None
    page = AttemptTracePromptResponse.model_validate_json(prompt.content)
    assert page.resolved_inputs == PARAMS
    assert rejected not in outline.text + prompt.text + events.text
    assert "/M1" not in events.text
    assert rejected.encode() not in api_capture.reader.data
