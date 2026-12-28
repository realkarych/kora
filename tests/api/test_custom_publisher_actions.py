import asyncio
import json
from typing import cast

import pytest
from sqlalchemy import update

from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import run
from kora.engine.custom_publishers import PublicationPlan
from kora.engine.staging_maintenance import StagingMaintenance
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject
from kora.protocols.publisher import PublicationIntent
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import api_capture
from tests.api.test_action_status import application
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import DIGEST
from tests.engine.promotion_support import READ_LIMITS
from tests.engine.test_custom_publishers import CONTENT, MESSAGE, setup
from tests.mcp.session import start

__all__ = ["api_capture"]


@pytest.mark.asyncio
async def test_scheduled_message_has_the_same_receipt_in_all_clients(
    database: Database, api_capture: Capture
) -> None:
    stand = await setup(database, MESSAGE)
    case = stand.case
    await token(database, case.scope.namespace_id)
    async with database.transaction() as writer:
        await writer.execute(
            update(run).values(
                needs_scheduling=True, status="succeeded", finished_at=case.clock.now()
            )
        )

    async def checked(run_id: str, node_id: str) -> tuple[PublicationIntent, bytes]:
        assert (run_id, node_id) == (case.run_id, case.node_id)
        return stand.intent, CONTENT

    plan = PublicationPlan(stand.intent.grant, DIGEST, stand.catalog, checked)
    team = TeamExecution(
        "codex",
        "local",
        "worker",
        "version",
        "domain",
        lambda: True,
        namespace_id=case.scope.namespace_id,
        publication=plan,
    )
    maintenance = StagingMaintenance(
        database,
        READ_LIMITS,
        10000,
        case.clock.now,
        case.identifiers,
        "local",
        team=team,
        team_agent=True,
    )
    name = "run_" + case.run_id
    app = application(database, api_capture)

    progress = await maintenance.settle_marked(
        case.run_id,
        deadline=asyncio.get_running_loop().time() + 10,
        stopped=lambda: False,
    )
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as client,
    ):
        page = await client.list_run_actions("default", name)
        cli = await kora(
            ["actions", name, "--namespace", "default", "--json"],
            {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
        )
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            called = await session.request(
                "tools/call",
                {
                    "name": "kora_actions",
                    "arguments": {"namespace": "default", "run_id": name},
                },
            )
        finally:
            code, _ = await session.close()

    assert progress
    assert stand.remote.messages == [(MESSAGE.chat_id, CONTENT)]
    assert page.response.items[0].status == "created"
    assert page.response.items[0].approval_id is None
    assert code == cli.code == 0
    assert (
        page.document
        == json.loads(cli.stdout)
        == cast("JsonObject", called["result"])["structuredContent"]
    )
    assert CONTENT not in cli.stdout
    assert MESSAGE.chat_id.encode() not in cli.stdout
