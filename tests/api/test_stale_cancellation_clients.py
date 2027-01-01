import json
from typing import Literal

import pytest
from sqlalchemy import update

from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import run
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.models.run_cancellation import CancellationPreview
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import api_capture
from tests.api.test_run_cancellation import application
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.cancellation_support import pending_cancellation
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["cli", "mcp"])
async def test_stale_cancellation_requires_a_new_confirmation(
    database: Database, api_capture: Capture, client: Literal["cli", "mcp"]
) -> None:
    case = await pending_cancellation(database)
    await token(database, case.namespace_id)
    app = application(database, api_capture, AuthorityClock())
    run_id = "run_" + case.run_id
    cli_codes: list[int] = []
    mcp_errors: list[JsonValue] = []
    close_code: int | None = None
    async with running_app(app) as origin:
        session = None
        if client == "mcp":
            session = await start(
                {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
            )

        async def cancel(revision: str | None = None) -> JsonObject:
            if session is None:
                flags = ["--preview"] if revision is None else ["--revision", revision]
                result = await kora(
                    ["cancel", run_id, "--namespace", "default", "--json", *flags],
                    {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
                )
                cli_codes.append(result.code)
                return parse_json_object(json.loads(result.stdout))
            arguments: JsonObject = {"namespace": "default", "run_id": run_id}
            if revision is not None:
                arguments.update(preview=False, revision=revision)
            reply = await session.request(
                "tools/call", {"name": "kora_cancel", "arguments": arguments}
            )
            tool = child(reply, "result")
            mcp_errors.append(tool["isError"])
            return child(tool, "structuredContent")

        try:
            preview = CancellationPreview.model_validate(await cancel())
            async with database.transaction() as writer:
                await writer.execute(
                    update(run)
                    .where(run.c.id == case.run_id)
                    .values(target_key="changed")
                )
            before = await case.snapshot()

            refused = await cancel(preview.revision)
            after = await case.snapshot()
            fresh = CancellationPreview.model_validate(await cancel())
            receipt = await cancel(fresh.revision)
        finally:
            if session is not None:
                close_code, _ = await session.close()
    final, events, _ = await case.snapshot()
    requests = [
        record
        for record in api_capture.finish()
        if record["event"] == "api.request.completed"
    ]

    if client == "cli":
        assert cli_codes == [0, 1, 0, 0]
    else:
        for actual, expected in zip(
            mcp_errors, (False, True, False, False), strict=True
        ):
            assert actual is expected
    assert [(r["route"], r["status"]) for r in requests] == [
        (RouteName.CANCEL_PREVIEW, 200),
        (RouteName.CANCEL_RUN, 409),
        (RouteName.CANCEL_PREVIEW, 200),
        (RouteName.CANCEL_RUN, 200),
    ]
    assert refused == {
        "error": {
            "code": "API006",
            "message": "Preview the run again before cancelling.",
            "retryable": False,
            "details": {},
            "location": None,
            "request_id": requests[1]["request_id"],
        }
    }
    assert after == before
    assert preview.cancellable
    assert fresh.cancellable
    assert fresh.revision != preview.revision
    assert receipt == {
        "run_id": run_id,
        "status": "cancelled",
        "outstanding_attempts": 0,
    }
    assert final["status"] == "cancelled"
    assert [event["kind"] for event in events] == [
        "run.cancellation_requested",
        "run.cancelled",
    ]
    assert events[0]["payload"] == {"revision": fresh.revision, "reason": None}
    assert close_code == (0 if client == "mcp" else None)
