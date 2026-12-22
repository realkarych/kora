import asyncio
import json
import re
import shutil
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api import console_assets
from kora.db.tables import approval_request
from kora.ir.json import parse_json_object
from tests.api.console_browser_children import adopt_fixture_children, run_node
from tests.api.console_browser_fixture import browser_environment, send_json
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import BoundConsole, bound_console
from tests.engine.test_bound_approval import push_new_commit
from tests.plugins.authentication.test_oidc import SUBJECT, client, signer
from tests.team_authorization.commit_review import (
    ReviewInstallation,
    review_installation,
)
from tests.team_authorization.installed_browser import Console
from tests.team_authorization.test_team_browser import CODE

__all__ = [
    "api_capture",
    "bound_console",
    "client",
    "review_installation",
    "signer",
    "storage_dir",
]
DRIVER = Path(__file__).resolve().parents[2] / "web/tests/browser/team-bound-inbox.ts"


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
    review_installation: ReviewInstallation, storage_dir: Path, move: bool
) -> None:
    adopt_fixture_children()
    package = Path(console_assets.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve())
    assets = console_assets.load_console_assets(package / "static")
    case = review_installation.case
    opened = await review_installation.open_wait()
    moved = push_new_commit(case.world, "new candidate") if move else None

    async with review_installation.serve(assets) as console:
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
