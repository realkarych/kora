from pathlib import Path
from typing import Literal

import httpx
import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.models.attempt_trace import AttemptTraceTurnsResponse
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY
from tests.api.run_read_support import authorization
from tests.api.test_attempt_trace_parity import Readers
from tests.api.test_attempt_trace_retries import RejectedRetry
from tests.client.support import running_app
from tests.mcp.session import start

__all__ = ["api_capture", "preparer", "storage_dir"]


async def candidate(readers: Readers, view: Literal["turns", "raw_output"]) -> str:
    cursor = tool_cursor = None
    text = ""
    for _ in range(5):
        result, tool = await readers.read(
            view,
            cursor=cursor,
            tool_cursor=tool_cursor,
            limit=1 if view == "turns" else None,
        )
        if view == "turns":
            (turn,) = AttemptTraceTurnsResponse.model_validate(result).turns
            if turn.kind == "candidate":
                text += turn.text
        else:
            assert result["offset_bytes"] == len(text.encode())
            text += str(result["content_chunk"])
        cursor = result["next_cursor"]
        tool_cursor = tool["next_cursor"]
        if cursor is None:
            assert tool_cursor is None
            return text
        assert isinstance(cursor, str)
        assert isinstance(tool_cursor, str)
    raise AssertionError("Expected a complete candidate")


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_native_failed_and_succeeded_candidates_across_clients(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
) -> None:
    flow = RejectedRetry(storage_dir, api_capture, preparer, {}, harness=harness)
    flow.rejected = (
        '{"wrong":"'
        + "private-rejected-candidate" * 42
        + ('"}' if harness == "pi" else '"')
    )
    source = SINGLE_RETRY.replace(
        "harness=Harness.CODEX", f"harness=Harness.{harness.upper()}"
    )
    async with flow.serve(source) as (client, database):
        await flow.finished(database)
        cost = (await client.get_run_cost("default", flow.run_id)).response
        attempts = sorted(cost.nodes[0].attempts, key=lambda item: item.number)
        pages: list[tuple[str, str]] = []
        async with (
            running_app(flow.application) as origin,
            KoraClient(origin, flow.credential) as sdk,
            httpx.AsyncClient(
                base_url=origin, headers=authorization(flow.credential), trust_env=False
            ) as http,
        ):
            session = await start(
                {"KORA_URL": origin, "KORA_MCP_TOKEN": flow.mcp_credential}, "operating"
            )
            env = {
                "KORA_URL": origin,
                "KORA_TOKEN": flow.credential,
                "KORA_NAMESPACE": "default",
            }
            try:
                for attempt in attempts:
                    readers = Readers(
                        flow.run_id, attempt.attempt_id, http, sdk, session, env
                    )
                    pages.append(
                        (
                            await candidate(readers, "raw_output"),
                            await candidate(readers, "turns"),
                        )
                    )
            finally:
                code, stderr = await session.close()

    assert code == 0
    assert b"private-rejected-candidate" not in stderr + api_capture.reader.data
    assert [item.status for item in attempts] == ["failed", "succeeded"]
    assert pages == [
        (flow.rejected, flow.rejected),
        ('{"text":"accepted"}', '{"text":"accepted"}'),
    ]
