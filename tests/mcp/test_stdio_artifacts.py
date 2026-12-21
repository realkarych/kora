import json

import pytest

from kora.conformance.capture import Capture
from kora.db.connection import Database
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import api_capture
from tests.client.support import running_app
from tests.client.test_artifacts import artifact_app, seed_artifacts
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

__all__ = ["api_capture"]


@pytest.mark.asyncio
async def test_artifact_tools_return_producer_paths_in_both_formats(
    database: Database, api_capture: Capture
) -> None:
    seeded = await seed_artifacts(database)
    await token(database, seeded.namespace_id, transcripts=True)
    app = artifact_app(database, api_capture)
    run = f"run_{seeded.run_id}"
    artifact = f"art_{seeded.downstream_id}"

    async with running_app(app) as origin:
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            page = await session.request(
                "tools/call",
                {
                    "name": "kora_artifacts",
                    "arguments": {"namespace": "default", "run_id": run},
                },
            )
            detail = await session.request(
                "tools/call",
                {
                    "name": "kora_artifact",
                    "arguments": {"namespace": "default", "artifact_id": artifact},
                },
            )
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert VIEWER_CREDENTIAL.encode() not in stderr
    for response in (page, detail):
        result = child(response, "result")
        assert result["isError"] is False
        content = result["content"]
        assert isinstance(content, list)
        assert len(content) == 1
        block = content[0]
        assert isinstance(block, dict)
        assert block["type"] == "text"
        text = block["text"]
        assert isinstance(text, str)
        assert json.loads(text) == result["structuredContent"]
    items = child(page, "result", "structuredContent")["items"]
    assert isinstance(items, list)
    assert [item["node_path"] for item in items if isinstance(item, dict)] == [
        "draft",
        "report",
    ]
    assert child(detail, "result", "structuredContent")["node_path"] == "report"
