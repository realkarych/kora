from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.tables import attempt, attempt_patch
from kora.db.team_authentication import TeamDirectory
from kora.models.run_patches import RunPatches
from kora.models.team_http_worker import (
    MAX_COMPLETE_REQUEST_BYTES,
    PATCH_HEADER,
    WorkerAgentCompleteRequest,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.team_authorization.test_team_local_worker import (
    api_capture,
    case,
    client,
    local_team,
    preparer,
    signer,
    storage_dir,
)
from tests.team_authorization.test_team_worker import TeamCase

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("advertise", [False, True])
async def test_patch_negotiation_and_completion_budget(
    case: TeamCase,
    tmp_path: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    directory: TeamDirectory,
    client: OidcClient,
    advertise: bool,
) -> None:
    observed: list[tuple[int, str | None, str | None]] = []

    def probe(app: ASGIApp) -> ASGIApp:
        async def serve(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                return await app(scope, receive, send)
            if not advertise and scope["path"].endswith("/seal"):
                scope["headers"] = [
                    (name, value)
                    for name, value in scope["headers"]
                    if name.lower() != PATCH_HEADER.lower().encode()
                ]
            if not advertise or not scope["path"].endswith("/complete"):
                return await app(scope, receive, send)
            request = Request(scope, receive)
            raw = await request.body()
            patch = WorkerAgentCompleteRequest.model_validate_json(raw).patch
            headers = dict(request.headers)
            del headers["content-length"]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), trust_env=False
            ) as listener:
                if patch is not None:
                    assert patch.payload_base64 is not None
                    extra = len(patch.payload_base64)
                    capacity = MAX_COMPLETE_REQUEST_BYTES + extra
                    assert 0 < extra < 4096
                    assert len(raw) < capacity
                    raw = raw.ljust(capacity)
                    over = await listener.post(
                        str(request.url), headers=headers, content=raw + b" "
                    )
                    async with case.service.database.read_snapshot() as reader:
                        status = await reader.scalar(
                            select(attempt.c.status).where(
                                attempt.c.id == patch.attempt_id
                            )
                        )
                        saved = await reader.scalar(select(attempt_patch.c.attempt_id))
                    observed.append((over.status_code, status, saved))
                exact = await listener.post(
                    str(request.url), headers=headers, content=raw
                )
            assert exact.status_code == 200
            await Response(exact.content, exact.status_code, headers=exact.headers)(
                scope, receive, send
            )

        return serve

    async with local_team(
        "pi",
        "patch",
        case,
        tmp_path,
        preparer,
        api_capture,
        directory,
        client,
        store_patches=True,
        wrap_worker=probe,
    ) as team:
        reference = await team.start()
        rows = await team.finish(reference)
        result = await team.result(reference)
        listing = await team.browser.get(
            f"/api/v1/namespaces/default/runs/{reference}/patches", headers=team.viewer
        )

    assert rows == {("analyze", "succeeded")}
    assert result.output == {"text": "analyzed"}
    assert listing.status_code == 200
    records = RunPatches.model_validate_json(listing.content)
    (local,) = (tmp_path / "src" / "worktrees" / "demo").glob("*.patch")
    assert b"+tested" in local.read_bytes()
    if advertise:
        assert observed == [(422, "claimed", None)]
        (item,) = records.items
        assert item.attempt_id == result.attempt_id
        assert item.availability == "available"
    else:
        assert records.items == ()
