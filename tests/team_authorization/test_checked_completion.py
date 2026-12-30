import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import approval_request, artifact_version, graph
from kora.db.team_authentication import TeamDirectory
from kora.models.first_agent import prepare_team_request
from kora.models.worker_usage import UsageReport
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.harness.codex.personal_result import prepare_agent_artifacts
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.standalone.team_worker import TeamTurn
from kora.standalone.worker_cancellation import report_closure
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.checked_stand import GRAPH, MESSAGE, RULES, recording
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.test_candidates import PATH
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_checked_completion_requires_current_recorded_profile(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        rules=RULES,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        worker = pilot.worker
        started = await pilot.browser.post(
            PATH + "/runs",
            json={"params": {"message": MESSAGE}},
            headers=pilot.author | {"idempotency-key": "complete"},
        )
        assert started.status_code == 201
        async with asyncio.timeout(15):
            claim = await worker.next_claim()
        payload = prepare_team_request(
            claim,
            worker.installation,
            version=worker.channel.version,
            harness=worker.channel.harness,
        ).payload
        await worker.client.transition(claim.attempt_id, "seal", payload)
        descriptor = worker.channel.descriptor
        assert descriptor is not None
        grant = claim.current_grant
        turn = await worker.supervisor.run(
            payload,
            grant,
            claim.grant_history,
            deadline=asyncio.get_running_loop().time() + 15,
            stop=worker.stop,
            authorize=lambda: worker.dispatch(claim, descriptor.digest),
        )
        assert isinstance(turn, TeamTurn)
        await report_closure(
            worker.client,
            claim,
            turn.closure,
            usage=UsageReport(
                lease_epoch=grant.lease_epoch,
                dispatcher_id=grant.dispatcher_id,
                rows=turn.session.usage,
                coverage=turn.session.usage_coverage,
            ),
        )
        answer = prepare_agent_artifacts(
            turn.session,
            model=turn.model,
            price=claim.price_table,
            worker_id=grant.worker_id,
            attempt_id=claim.attempt_id,
            node_path=claim.node_path,
            duration_ms=0,
            request_digest=descriptor.digest,
        )
        context = ProtocolContext(
            claim.namespace_id,
            claim.run_id,
            claim.attempt_id,
            service.diagnostics.logger(COMPONENT),
            None,
            None,
            descriptor.digest,
            None,
            service.clock,
            NoActivity(),
        )
        artifacts = await service.records.storage.save(
            context,
            claim,
            answer.summary,
            answer.session,
            model=answer.model,
            source_binding_digest=answer.source_binding_digest,
        )
        unrecorded = replace(
            worker.execution,
            recorded_supervisor=None,
            recorded_profile=None,
            recorded_claim=None,
        )
        assert unrecorded.confirmed()
        assert not unrecorded.checked_reviews
        execution = AgentExecution(
            service.database,
            service.clock,
            service.identifiers,
            service.profile.limits,
            service.records,
            team=unrecorded,
        )

        async def complete() -> None:
            await execution.complete(
                claim,
                case.credential.principal,
                descriptor,
                artifacts,
                answer.source_binding_digest,
                None,
            )

        with pytest.raises(AgentExecutionRefused):
            await complete()

        async with service.database.read_snapshot() as reader:
            assert await reader.scalar(select(artifact_version.c.id)) is None
            assert await reader.scalar(select(approval_request.c.id)) is None

        execution.team = worker.execution
        rename = update(graph).where(graph.c.id == pilot.settings.graph_id)
        async with service.database.transaction() as writer:
            await writer.execute(rename.values(name="vendor_notice"))

        with pytest.raises(AgentExecutionRefused):
            await complete()

        async with service.database.read_snapshot() as reader:
            assert await reader.scalar(select(artifact_version.c.id)) is None
            assert await reader.scalar(select(approval_request.c.id)) is None

        async with service.database.transaction() as writer:
            await writer.execute(rename.values(name="support_topic"))

        await complete()

        async with service.database.read_snapshot() as reader:
            assert await reader.scalar(select(approval_request.c.status)) == "pending"
