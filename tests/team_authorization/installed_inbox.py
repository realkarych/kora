import asyncio
import json
import re
import shutil
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import approval_request, attempt, event, graph
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.structured_output import StructuredOutput, structured_output_digest
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.inbox import InboxItem
from kora.standalone.team_service import TeamService
from tests.api.console_browser_children import adopt_fixture_children, run_node
from tests.api.console_browser_fixture import browser_environment, send_json
from tests.client.support import write_tls_material
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.plugins.vcs.git_support import git
from tests.team_authorization.installed_browser import (
    Console,
    IdentityProvider,
    publish,
    serving,
)
from tests.team_authorization.test_git_release import EXAMPLES, SOURCE
from tests.team_authorization.test_team_browser import CODE
from tests.team_authorization.test_team_worker import (
    ANSWER,
    PARAMS,
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]
DRIVER = EXAMPLES.parent / "web/tests/browser/team-inbox.ts"
FEEDBACK = "Checked all four message IDs against the report."


async def visit(
    console: Console, root: Path, subject: str, settings: JsonObject
) -> str:
    node = shutil.which("node")
    assert node is not None
    root.mkdir(mode=0o700)
    observed: list[str] = []

    async def exchange(process: asyncio.subprocess.Process, _: int | None) -> None:
        reader, writer = process.stdout, process.stdin
        assert reader is not None
        assert writer is not None

        async def receive(field: str, pattern: str) -> str:
            line = await reader.readline()
            if not line or len(line) > 1024:
                pytest.fail("Inbox browser exchange interrupted", pytrace=False)
            data = parse_json_object(json.loads(line))
            stage = data.get("failed")
            if isinstance(stage, str) and re.fullmatch("[a-z-]{1,32}", stage):
                pytest.fail(f"Inbox browser failed at {stage}", pytrace=False)
            value = data.get(field)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                pytest.fail(f"Unexpected browser {field}", pytrace=False)
            return value

        await send_json(
            writer,
            {
                "origin": console.origin,
                "authority": str(console.tls.authority),
                **settings,
            },
        )
        console.provider.allow(await receive("nonce", "[a-zA-Z0-9_-]{43}"), subject)
        await send_json(writer, {"code": CODE})
        if settings["phase"] == "launch":
            observed.append(await receive("run", "run_[0-7][0-9A-HJKMNP-TV-Z]{25}"))
        else:
            observed.append(await receive("digest", "[a-f0-9]{64}"))
        if await reader.readline():
            pytest.fail("Unexpected Inbox browser output", pytrace=False)

    environment = browser_environment(root) | {"TMPDIR": str(root)}
    code, stderr = await run_node(node, DRIVER, (), root, environment, exchange)

    assert code == 0
    if stderr:
        pytest.fail("Unexpected browser diagnostics", pytrace=False)
    assert console.provider.pending is None
    return observed[0]


async def check_decision(database: Database, item: InboxItem, reviewer: str) -> None:
    async with database.read_transaction() as reader:
        request = (await reader.execute(select(approval_request))).one()
        only_attempt = (await reader.execute(select(attempt.c.id))).scalar_one()
        events = (await reader.execute(select(event))).all()

    assert only_attempt == item.attempt_id
    assert request.id == item.id
    assert request.status == "approved"
    assert request.approver["owner"] == reviewer
    assert request.response == {
        "version": 1,
        "decision": "approve",
        "comments": FEEDBACK,
        "revision": item.revision(),
    }
    (start,) = [row for row in events if row.kind == "run.created"]
    (answer,) = [row for row in events if row.kind == "approval.responded"]
    assert start.actor["kind"] == request.approver["kind"] == "user"
    assert start.actor["owner"] != reviewer
    assert start.run_id == answer.run_id == item.run_id[4:]
    assert answer.actor == request.approver
    assert answer.payload == {
        "approval_id": item.id,
        "review": item.revision(),
        "status": "approved",
    }
    assert sum(row.kind == "run.succeeded" for row in events) == 1


@pytest.mark.asyncio
async def test_team_reviews_in_chromium(
    case: TeamCase,
    storage_dir: Path,
    directory: TeamDirectory,
    signer: RSAPrivateKey,
    client: OidcClient,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    adopt_fixture_children()
    service, runner = case.service, case.runner
    provider = IdentityProvider(client, signer)
    tls = write_tls_material(storage_dir)
    repo = storage_dir / "source"
    (repo / SOURCE).parent.mkdir(parents=True)
    git(repo, "init", cwd=repo)
    source = (EXAMPLES / "review/graph.py").read_bytes()
    async with service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(approve=True)
        )

    async with (
        service.worker(
            case.credential, runner.installation, runner.worker, runner
        ) as worker,
        serving(service, preparer, tls, provider) as console,
    ):
        token = await console.editor()
        release = await publish(repo, source, console, token)
        async with service.database.read_transaction() as reader:
            graph_id = await reader.scalar(select(graph.c.id))
            assert isinstance(graph_id, str)
        await case.enable(graph_id, True)
        run = await visit(
            console,
            storage_dir / "launch",
            SUBJECT,
            {
                "phase": "launch",
                "version": release.graph_version_id,
                "input": dict(PARAMS),
            },
        )
        async with asyncio.timeout(30):
            await worker.run_once()
        async with service.database.read_transaction() as reader:
            form = await reader.scalar(
                select(approval_request.c.form).where(
                    approval_request.c.status == "pending"
                )
            )
        item = InboxItem.model_validate(form)
        assert item.run_id == run
        assert item.graph_version_id == release.graph_version_id
        assert item.graph_digest == release.ir_digest
        assert item.result_digest == structured_output_digest(StructuredOutput(ANSWER))
        review: JsonObject = {
            "item": item.model_dump(mode="json"),
            "revision": item.revision(),
            "answer": dict(ANSWER),
            "feedback": FEEDBACK,
            "reviewer": case.colleague,
        }
        before = await visit(
            console,
            storage_dir / "approve",
            "colleague",
            {**review, "phase": "approve", "now": service.clock.now().isoformat()},
        )
    await service.database.close()
    database = Database(service.database.settings)
    try:
        restarted = TeamService(
            database,
            service.namespace_id,
            storage_dir / "store",
            service.clock,
            service.diagnostics,
        )
        async with (
            restarted.worker(
                case.credential, runner.installation, runner.worker, runner
            ) as recovered,
            serving(restarted, preparer, tls, provider) as reopened,
        ):
            after = await visit(
                reopened,
                storage_dir / "reopen",
                "colleague",
                {**review, "phase": "reopen"},
            )
            assert await recovered.claim() is None
            await check_decision(database, item, case.colleague)
    finally:
        await database.close()

    assert after == before
    assert runner.turns == 1
    assert not worker.execution.confirmed()
    assert not recovered.execution.confirmed()
    api_capture.finish()
    diagnostics = api_capture.reader.data
    assert diagnostics
    private = [token, CODE, FEEDBACK, *provider.private]
    words = [*ANSWER.values(), *PARAMS.values()]
    if any(value.encode() in diagnostics for value in private) or any(
        re.search(rb"\b" + re.escape(word.encode()) + rb"\b", diagnostics)
        for word in words
    ):
        pytest.fail("Private Inbox data in diagnostics", pytrace=False)
