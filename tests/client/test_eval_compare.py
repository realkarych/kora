import json

import pytest

from kora.client import ClientError, KoraClient
from kora.client.errors import Failure
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.eval_compare import EvalCompareRequest
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

CANARY = "private-eval-input"
PINS: JsonObject = {
    "baseline_version_id": "gv_" + "1" * 26,
    "candidate_version_id": "gv_" + "2" * 26,
}
PAIR: JsonObject = {
    "id": "shipment",
    "baseline_run_id": "run_" + "3" * 26,
    "candidate_run_id": "run_" + "4" * 26,
}
COUNTS: JsonObject = {
    "total": 1,
    "baseline_passed": 1,
    "candidate_passed": 0,
    "fixed": 0,
    "regressed": 1,
    "still_passing": 0,
    "still_failing": 0,
    "incomplete": 0,
}


@pytest.mark.asyncio
async def test_client_rejects_substituted_or_inconsistent_reports() -> None:
    request = EvalCompareRequest.model_validate(
        {**PINS, "cases": [{**PAIR, "expected": {"value": CANARY}}]}
    )
    row: JsonObject = {
        **PAIR,
        "baseline": "pass",
        "candidate": "fail",
        "change": "regressed",
    }
    original: JsonObject = {
        "graph": "feedback",
        **PINS,
        "cases": [row],
        "counts": COUNTS,
    }
    substitutions: list[JsonObject] = [
        {"graph": "other"},
        {"candidate_version_id": PINS["baseline_version_id"]},
        {"cases": [{**row, "id": "other"}]},
        {"cases": [{**row, "candidate_run_id": PAIR["baseline_run_id"]}]},
        {"cases": [{**row, "candidate": "pass"}]},
        {"cases": [{**row, "output": CANARY}]},
        {"counts": {**COUNTS, "regressed": 0}},
        {"cases": []},
    ]
    pending = iter(substitutions)

    async def substituted(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, canonical_bytes({**original, **next(pending, JsonObject())}))

    async with peer(substituted) as api, KoraClient(api.url, CREDENTIAL) as client:
        errors: list[ClientError] = []
        for _ in substitutions:
            with pytest.raises(ClientError) as caught:
                await client.compare_evals("default", "feedback", request)
            errors.append(caught.value)
        recovered = await client.compare_evals("default", "feedback", request)

    assert all(error.reason is Failure.SCHEMA for error in errors)
    assert all(CANARY not in str(error.envelope()) for error in errors)
    assert recovered.document == original


@pytest.mark.asyncio
async def test_cli_and_mcp_refuse_lossy_numbers_before_sending() -> None:
    comparison: JsonObject = {
        **PINS,
        "cases": [{**PAIR, "expected": {"n": 1e25, "label": CANARY}}],
    }
    valid: JsonObject = {**PINS, "cases": [{**PAIR, "expected": {"label": CANARY}}]}
    attempted: list[bytes] = []

    async def unexpected(reader: Reader, writer: Writer) -> None:
        attempted.append(await read_request(reader))
        reply(writer)

    async with peer(unexpected) as api:
        env = {"KORA_URL": api.url, "KORA_NAMESPACE": "default"}
        session = await start({**env, "KORA_MCP_TOKEN": CREDENTIAL}, "operating")
        try:
            cli = await kora(
                ["eval", "compare", "feedback", "--json"],
                {**env, "KORA_TOKEN": CREDENTIAL},
                stdin=canonical_bytes(comparison),
            )
            mcp = await session.request(
                "tools/call",
                {
                    "name": "kora_eval_compare",
                    "arguments": {
                        "namespace": "default",
                        "graph": "feedback",
                        "comparison": comparison,
                    },
                },
            )
            metadata = await session.request(
                "tools/call",
                {
                    "name": "kora_eval_compare",
                    "_meta": {"ratio": 1e25},
                    "arguments": {
                        "namespace": "default",
                        "graph": "feedback",
                        "comparison": valid,
                    },
                },
            )
            following = await session.request("tools/list", {})
        finally:
            code, stderr = await session.close()

    assert cli.code == 2
    assert json.loads(cli.stdout)["error"]["code"] == "API003"
    assert code == 0
    for refused in (mcp, metadata):
        result = child(refused, "result")
        assert result["isError"] is True
        assert "numeric literal" in str(result["content"])
        assert CANARY not in str(result)
    assert child(following, "result")["tools"]
    assert not attempted
    assert CANARY.encode() not in cli.stdout + cli.stderr + stderr
