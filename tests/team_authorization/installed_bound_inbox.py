import asyncio
import json
import re
import shutil
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select

from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.team_routes import TeamRoutes
from kora.db.tables import approval_request
from kora.ir.json import parse_json_object
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_service import TeamService
from tests.api.console_browser_children import adopt_fixture_children, run_node
from tests.api.console_browser_fixture import browser_environment, send_json
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import BoundConsole, bound_console
from tests.client.support import write_tls_material
from tests.engine.test_bound_approval import (
    make_spec,
    open_case_approval,
    push_new_commit,
)
from tests.plugins.authentication.test_oidc import SUBJECT, client, signer
from tests.team_authorization.installed_browser import (
    Console,
    IdentityProvider,
    serving,
)
from tests.team_authorization.test_team_browser import CODE

__all__ = [
    "api_capture",
    "bound_console",
    "client",
    "preparer",
    "signer",
    "storage_dir",
]
DRIVER = Path(__file__).resolve().parents[2] / "web/tests/browser/team-bound-inbox.ts"


class BoundService(TeamService):
    def __init__(self, case: BoundConsole, store: Path) -> None:
        super().__init__(
            case.database,
            case.run.scope.namespace_id,
            store,
            case.clock,
            case.capture.diagnostics,
        )
        self.case = case

    async def application(
        self,
        preparer: DeploymentPreparer,
        team: TeamRoutes,
        *,
        webhook_secrets: Path | None = None,
    ) -> ApiExchange:
        return replace(self.case, team=team).application(self.case.routes)


async def visit(
    console: Console,
    root: Path,
    case: BoundConsole,
    approval: str,
    moved: str | None,
) -> str:
    node = shutil.which("node")
    assert node is not None
    root.mkdir(mode=0o700)
    revisions: list[str] = []

    async def exchange(process: asyncio.subprocess.Process, _: int | None) -> None:
        reader, writer = process.stdout, process.stdin
        assert reader is not None
        assert writer is not None

        async def receive(field: str, pattern: str) -> str:
            line = await reader.readline()
            if not line or len(line) > 1024:
                pytest.fail("Bound review exchange interrupted", pytrace=False)
            data = parse_json_object(json.loads(line))
            stage = data.get("failed")
            if isinstance(stage, str) and re.fullmatch("[a-z-]{1,32}", stage):
                pytest.fail(f"Bound review failed at {stage}", pytrace=False)
            value = data.get(field)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                pytest.fail(f"Unexpected browser {field}", pytrace=False)
            return value

        await send_json(
            writer,
            {
                "origin": console.origin,
                "authority": str(console.tls.authority),
                "id": approval,
                "sha": case.world.base,
                "moved": moved,
                "now": case.clock.now().isoformat(),
            },
        )
        console.provider.allow(await receive("nonce", "[a-zA-Z0-9_-]{43}"), SUBJECT)
        await send_json(writer, {"code": CODE})
        revisions.append(await receive("revision", "[a-f0-9]{64}"))
        if await reader.readline():
            pytest.fail("Unexpected browser output", pytrace=False)

    environment = browser_environment(root) | {"TMPDIR": str(root)}
    code, stderr = await run_node(node, DRIVER, (), root, environment, exchange)

    assert code == 0
    if stderr:
        pytest.fail("Unexpected browser diagnostics", pytrace=False)
    assert console.provider.pending is None
    return revisions[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("move", [False, True], ids=["approve", "invalidate"])
async def test_bound_review_in_chromium(
    bound_console: BoundConsole,
    storage_dir: Path,
    signer: RSAPrivateKey,
    client: OidcClient,
    preparer: DeploymentPreparer,
    move: bool,
) -> None:
    adopt_fixture_children()
    case = bound_console
    service = BoundService(case, storage_dir / "store")
    provider = IdentityProvider(client, signer)
    tls = write_tls_material(storage_dir)
    spec = make_spec(
        case.run, case.world, wake_at=case.clock.now() + timedelta(minutes=5)
    )
    opened = await open_case_approval(case.database, case.run, spec)
    moved = push_new_commit(case.world, "new candidate") if move else None

    async with serving(service, preparer, tls, provider) as console:
        revision = await visit(
            console, storage_dir / "browser", case, opened.approval_id, moved
        )
    async with case.database.read_transaction() as reader:
        row = (await reader.execute(select(approval_request))).one()

    assert row.id == opened.approval_id
    assert row.status == ("invalidated" if move else "approved")
    assert row.observed_head_sha == (moved or case.world.base)
    if move:
        assert row.response is None
        assert row.approver is None
    else:
        assert row.approver["owner"] == case.owner
        assert row.response == {
            "version": 2,
            "decision": "approve",
            "comments": "Checked a.txt",
            "revision": revision,
        }
