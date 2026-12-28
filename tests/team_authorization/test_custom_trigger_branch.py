from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_trigger_limits import START_PREPARATION
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.standalone_worker import team_worker_authority_current
from kora.db.tables import worker
from kora.db.team_authentication import TeamDirectory
from kora.engine.custom_triggers import CustomTriggers, TriggerBinding
from kora.engine.team_execution import TeamExecution
from kora.graph import CompiledGraph, compile_graph
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.runs import RUN_PREFIX
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.authentication import RequestInfo
from kora.protocols.time import SystemClock
from tests.team_authorization.test_custom_triggers import KEY, PROJECT, hook
from tests.team_authorization.test_team_local_worker import (
    LiveTeam,
    api_capture,
    case,
    client,
    live,
    preparer,
    signer,
    storage_dir,
)
from tests.team_authorization.trigger_adapters import ProjectHook, sensor

__all__ = ["api_capture", "case", "client", "live", "preparer", "signer", "storage_dir"]

WORKFLOW = """from kora.graph import (
    PARAMS, Constant, Copy, Input, Project, Runtime, branch, graph, node,
)
from pydantic import BaseModel

class Alert(BaseModel):
    severity: str

@graph(namespace="default", runtime=Runtime.LOCAL, params=Alert)
def feedback():
    source = node.transform(
        "source", inputs=[Input("p", PARAMS)],
        op=Project([Copy("severity", "p.severity")]), output_schema=Alert,
    )
    urgent = node.transform(
        "urgent", inputs=[Input("s", source.output)],
        op=Project([Constant("severity", "urgent")]), output_schema=Alert,
    )
    report = node.transform(
        "report", inputs=[Input("s", source.output)],
        op=Project([Constant("severity", "report")]), output_schema=Alert,
    )
    branch(
        "route", inputs=[Input("s", source.output)],
        when='params.severity == "critical"', then=urgent, otherwise=report,
    )
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(("harness", "scenario"), [("codex", "branch")])
async def test_signed_event_selects_cel_branch_without_agent(
    live: LiveTeam, tmp_path: Path, api_capture: Capture, directory: TeamDirectory
) -> None:
    path = tmp_path / "alerts.py"
    path.write_text(WORKFLOW)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    workflow = replace(live.workflow, ir=compiled.document)
    graph_id, version = await workflow.publish(live.browser, live.operator)
    service = workflow.service
    database = service.database
    clock = SystemClock()
    operator = await TeamCredentials(database, directory).authenticate(
        RequestInfo(live.operator["authorization"]),
        replace(authentication_context(api_capture), clock=clock),
    )
    async with database.read_snapshot() as reader:
        row = (await reader.execute(select(worker))).one()

    async def registered(connection: AsyncConnection, lock: bool) -> bool:
        return await team_worker_authority_current(
            connection,
            database.dialect,
            row.id,
            service.namespace_id,
            row.runtime,
            row.incarnation_id,
            row.execution_domain_id,
            clock.now(),
            lock=lock,
        )

    team = TeamExecution(
        "codex",
        row.runtime,
        row.id,
        row.incarnation_id,
        row.execution_domain_id,
        lambda: live.worker.returncode is None,
        service.namespace_id,
        registered,
        local_team=True,
    )
    engine = CustomTriggers(
        database,
        team,
        replace(service.selection, local_team=True),
        START_PREPARATION,
        service.identifiers,
        clock.now,
        api_capture.diagnostics,
        (sensor("issues", ProjectHook()),),
        lambda _, scope: scope.admit(KEY),
    )
    key = engine.identifiers.new()
    await engine.bind(
        TriggerBinding(
            binding_id=key,
            namespace_id=service.namespace_id,
            graph_id=graph_id,
            graph_version_id=version.removeprefix(GRAPH_VERSION_PREFIX),
            account_revision=1,
            owner=operator.owner,
            token_id=operator.token_id,
            provider="issues",
            mode="webhook",
            senders=(PROJECT,),
            enabled=True,
        )
    )

    first = await engine.webhook(key, hook())
    replay = await engine.webhook(key, hook())
    critical = await live.finish(first)
    second = await engine.webhook(key, hook(issue_id="issue-172", severity="normal"))
    normal = await live.finish(second)
    results = [await live.result(RUN_PREFIX + identity) for identity in (first, second)]

    assert first == replay != second
    assert {
        ("route", "succeeded"),
        ("urgent", "succeeded"),
        ("report", "skipped"),
    } <= critical
    assert {
        ("route", "succeeded"),
        ("report", "succeeded"),
        ("urgent", "skipped"),
    } <= normal
    assert [result.output for result in results] == [
        {"severity": "urgent"},
        {"severity": "report"},
    ]
    assert all(not result.usage for result in results)
