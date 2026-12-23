import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.transport import KoraClient
from kora.db.tables import experiment_ticket, run
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.models.experiments import ExperimentCommand, ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    api_capture,
    connected,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    approve,
    delivery,
    designate,
    post,
)
from tests.team_authorization.test_candidates import GRAPH
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_experiment_parity_timeout_and_revoked_intake(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        async with connected(pilot, preparer, client) as (stand, authority):
            origin = str(stand.browser.base_url).rstrip("/")
            token = pilot.maker["authorization"].removeprefix("Bearer ")
            env = {
                "KORA_URL": origin,
                "KORA_NAMESPACE": "default",
                "KORA_TOKEN": token,
                "KORA_MCP_TOKEN": pilot.mcp,
                "KORA_CA_BUNDLE": str(authority),
            }

            async with (
                tools(env, "operating") as operating,
                KoraClient(origin, token, ca_bundle=authority) as python,
            ):
                direct = await python.experiment_action(
                    "default", GRAPH, ExperimentCommand.model_validate(body)
                )
                cli = await kora(
                    ["experiment", "action", GRAPH, "--json"],
                    env,
                    stdin=json.dumps(body).encode(),
                )
                mcp = await operate(operating, "experiment_action", command=body)
                saved = await python.experiments("default", GRAPH)
                listing = await kora(["experiment", "show", GRAPH, "--json"], env)
                repeated = await operate(operating, "experiments")

            assert cli.code == listing.code == 0
            assert direct.document == json.loads(cli.stdout) == mcp
            assert saved.document == json.loads(listing.stdout) == repeated
            opened = ExperimentReceipt.model_validate(direct.document)
            first = delivery(opened, 1)
            accepted = await post(stand, first, operator=True)
            session = stand.team.console.sessions.start_team(owner)
            assert session
            stand.browser.cookies.set(SESSION, session[0])
            stand.browser.cookies.set(CSRF, session[1].csrf)
            reader_token, tool_token = await pair(stand.browser)
            stand.browser.cookies.clear()
            env.update(KORA_TOKEN=reader_token.token, KORA_MCP_TOKEN=tool_token.token)
            vote: JsonObject = {
                "action": "label",
                "item": accepted.json()["item"],
                "key": "blind",
                "revision": 0,
                "label": {"topic": "billing"},
            }
            async with (
                tools(env, "operating") as operating,
                KoraClient(origin, reader_token.token, ca_bundle=authority) as python,
            ):
                inbox = await python.experiments("default", GRAPH, labels=True)
                blind = await kora(
                    ["experiment", "show", GRAPH, "--labels", "--json"], env
                )
                cards = await operate(operating, "experiments", labels=True)
                answer = await python.experiment_action(
                    "default", GRAPH, ExperimentCommand.model_validate(vote)
                )
                voted = await kora(
                    ["experiment", "action", GRAPH, "--json"],
                    env,
                    stdin=json.dumps(vote).encode(),
                )
                corrected = await operate(operating, "experiment_action", command=vote)
            assert blind.code == voted.code == 0
            assert inbox.document == json.loads(blind.stdout) == cards
            assert answer.document == json.loads(voted.stdout) == corrected
            assert set(answer.document) == {"action", "item", "revision", "at"}
            clock.moment += timedelta(minutes=11)
            runner = case.service.evaluations
            assert runner

            experiment = ExperimentRunner(EvaluationRoutes(runner))
            await experiment.step()
            await experiment.step()
            duplicate = await post(stand, first, operator=True)
            await case.enable(report.plan.graph_id, False)
            await post(stand, first, operator=True, status=409)
            await post(stand, delivery(opened, 2), operator=True, status=409)
            async with case.service.database.read_snapshot() as reader:
                statuses = (
                    await reader.scalars(
                        select(run.c.status).join(
                            experiment_ticket, experiment_ticket.c.run_id == run.c.id
                        )
                    )
                ).all()

            assert accepted.json() == duplicate.json()
            assert statuses == ["cancelled"]
