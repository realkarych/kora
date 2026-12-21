import json
import math
from typing import cast

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_limits import IDENTITY
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.cel_eval.thread import Evaluator
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.run_input_reads import RunInputBinding, RunInputField, RunInputReadLimits
from kora.db.tables import graph_version
from kora.engine.graph_version_identity import prepare_graph_version_identity
from kora.engine.run_input_reads import read_run_input
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes
from tests.api.deployment_cases import HARNESS, evaluator, preparer, skeleton_ir
from tests.api.support import api_capture, application, client_for, deployment_services
from tests.api.test_trigger_route import RUNS, VERSIONS, deployed, error_of, keyed, user
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows

__all__ = ["api_capture", "evaluator", "preparer"]

PRIVATE = "private-parameter-content"


def parameter_graph(schema: JsonObject, predicate: str | None = None) -> JsonObject:
    ir = skeleton_ir()
    child(ir, "graph")["params"] = schema
    if predicate is not None:
        child(ir, "graph", "nodes", "approve", "config")["approve_when"] = predicate
    return ir


@pytest.mark.asyncio
async def test_lossy_float_cannot_create_or_replay_a_trigger_receipt(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    ir = parameter_graph({"properties": {"count": {"type": "integer"}}})
    await deployed(database, evaluator, namespace_id, ir)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    request_headers = keyed(headers, "precision")
    lossy = b'{"params":{"count":9007199254740993.0}}'
    exact = b'{"params":{"count":9007199254740992.0}}'
    changed = b'{"params":{"count":9007199254740993}}'

    async with client_for(app) as client:
        refused = await client.post(RUNS, content=lossy, headers=request_headers)
        before = await start_rows(database)
        accepted = await client.post(RUNS, content=exact, headers=request_headers)
        collision = await client.post(RUNS, content=lossy, headers=request_headers)
        replay = await client.post(RUNS, content=exact, headers=request_headers)
        conflict = await client.post(RUNS, content=changed, headers=request_headers)
    rows = await start_rows(database)

    assert not any(before.values())
    for response in (refused, collision):
        assert response.status_code == 422
        assert error_of(response).error.code == "API003"
        assert error_of(response).error.details.model_dump() == {
            "field_path": "params.count",
            "rule": "number_precision",
            "expected": "number preserving integer precision",
        }
        assert "9007199254740993" not in response.text
    assert (accepted.status_code, replay.status_code) == (201, 200)
    assert accepted.json() == replay.json()
    assert (conflict.status_code, error_of(conflict).error.code) == (409, "API004")
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    assert rows["run_inputs"][0]["params"] == b'{"count":9007199254740992.0}'
    assert "9007199254740993" not in str(api_capture.finish())


@pytest.mark.asyncio
async def test_trigger_refuses_integer_rounding_in_nested_untyped_parameters(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    await deployed(database, evaluator, namespace_id, parameter_graph({}))
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    precision = (
        b"-9007199254740993.0",
        b"9007199254740992.5",
        b"9.007199254740993e15",
        b"1e25",
        b"1000000000000000128.0",
        b"1.0000000000000001",
        b"0.99999999999999999",
    )
    outside_range = (
        b"-1e-400",
        b"1e400",
        b"1e-" + b"9" * 100_000,
        b"1." + b"0" * 100_000 + b"1",
    )

    async with client_for(app) as client:
        responses = [
            await client.post(
                RUNS,
                content=b'{"params":{"nested":[' + token + b"]}}",
                headers=keyed(headers, "nested"),
            )
            for token in (*precision, *outside_range)
        ]
    rows = await start_rows(database)

    for token, response in zip((*precision, *outside_range), responses, strict=True):
        assert response.status_code == 422
        assert error_of(response).error.code == "API003"
        assert error_of(response).error.details.model_dump() == {
            "field_path": "params.nested[0]",
            "rule": "number_precision" if token in precision else "number_range",
            "expected": "number preserving integer precision"
            if token in precision
            else "finite number within double range",
        }
        assert token not in response.content
    assert not any(rows.values())
    assert not preparer.busy


@pytest.mark.asyncio
async def test_numeric_refusals_stop_at_unsafe_keys_and_do_not_echo_input(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    headers, _ = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    body = b'{"params":{"items":[{"private-key":{"secret":1e400}}]}}'
    malformed = b'{"graph_version":1e400,"params":{"valid":2.5}}'

    async with client_for(app) as client:
        response = await client.post(RUNS, content=body, headers=headers)
        outside = await client.post(RUNS, content=malformed, headers=headers)

    assert outside.status_code == 422
    assert error_of(outside).error.details.model_dump() == {}
    assert response.status_code == 422
    assert error_of(response).error.details.model_dump() == {
        "field_path": "params.items[0]",
        "rule": "number_range",
        "expected": "finite number within double range",
    }
    rendered = response.text + str(api_capture.finish())
    assert all(raw not in rendered for raw in ("private-key", "secret", "1e400"))


@pytest.mark.asyncio
async def test_trigger_parameters_keep_original_values_and_typed_projection(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    headers, _ = await user(database)
    ir = parameter_graph(
        {
            "type": "object",
            "properties": {"enabled": {"type": "integer"}},
            "required": ["enabled"],
        },
        "params.enabled == 0",
    )
    values: JsonObject = {
        "enabled": -0.0,
        "integer": 9_007_199_254_740_993,
        "float": 1.0,
        "é\x00": PRIVATE * 1000,
    }
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        published = await client.post(
            VERSIONS,
            json={"graph": "skeleton", "ir": ir, "resources": []},
            headers=headers,
        )
        accepted = await client.post(
            RUNS, json={"params": values}, headers=keyed(headers, "original")
        )
        replayed = await client.post(
            RUNS, json={"params": values}, headers=keyed(headers, "original")
        )
        changed = await client.post(
            RUNS,
            json={"params": values | {"enabled": 0}},
            headers=keyed(headers, "original"),
        )
    rows = await start_rows(database)
    [saved] = rows["run"]
    [inputs] = rows["run_inputs"]
    binding = RunInputBinding(
        str(saved["namespace_id"]),
        str(saved["graph_id"]),
        str(saved["graph_version_id"]),
        str(saved["id"]),
    )
    loaded = await read_run_input(
        database,
        binding,
        RunInputField.PARAMS,
        RunInputReadLimits(1_000_000, 4096, 4_194_304),
    )

    assert (published.status_code, accepted.status_code, replayed.status_code) == (
        201,
        201,
        200,
    )
    assert replayed.json() == accepted.json()
    assert error_of(changed).error.code == "API004"
    assert inputs["params"] == canonical_bytes(values)
    assert inputs["cel_projection"] == b'{"enabled":-0.0}'
    assert loaded is not None
    assert type(loaded.value["integer"]) is int
    assert type(loaded.value["float"]) is float
    assert math.copysign(1, cast(float, loaded.value["enabled"])) == -1
    assert loaded.value["é\x00"] == values["é\x00"]
    assert len(rows["receipt"]) == len(rows["event"]) == len(rows["admission"]) == 1
    assert PRIVATE not in json.dumps(api_capture.finish())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["schema", "profile-capacity", "converted-cut"])
async def test_trigger_parameter_refusals_leave_no_durable_effect(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    failure: str,
) -> None:
    headers, namespace_id = await user(database)
    predicate = None
    schema: JsonObject = {}
    values: JsonObject = {"unused": cast(list[JsonValue], [0] * 65537)}
    expected = "API010"
    details: JsonObject = {}
    if failure == "schema":
        schema = {"type": "object", "properties": {"enabled": {"type": "integer"}}}
        values = {"enabled": True}
        details = {
            "field_path": "params.enabled",
            "rule": "type",
            "expected": "integer",
        }
        expected = "API003"
    elif failure == "converted-cut":
        schema = {
            "type": "object",
            "properties": {"enabled": {"type": "array", "items": {"type": "number"}}},
            "required": ["enabled"],
        }
        values = {"enabled": cast(list[JsonValue], [9_007_199_254_740_993] * 230)}
        predicate = "params.enabled.size() > 0"
        expected = "API003"
    await deployed(
        database, evaluator, namespace_id, parameter_graph(schema, predicate)
    )
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        refused = await client.post(
            RUNS, json={"params": values}, headers=keyed(headers, "refused")
        )
    rows = await start_rows(database)

    assert error_of(refused).error.code == expected
    assert error_of(refused).error.details.model_dump(mode="json") == details
    assert all(not table for table in rows.values())
    assert not preparer.busy


@pytest.mark.asyncio
async def test_trigger_legacy_profile_refuses_fresh_effects_but_keeps_receipt_order(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    version = (await deployed(database, evaluator, namespace_id)).removeprefix("gv_")
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with client_for(app) as client:
        original = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "saved")
        )
    async with database.transaction() as writer:
        row = (
            await writer.execute(
                select(graph_version.c.ir, graph_version.c.execution_contract).where(
                    graph_version.c.id == version
                )
            )
        ).one()
        ir = cast(JsonObject, json.loads(row.ir))
        contract = cast(JsonObject, json.loads(row.execution_contract))
        del contract["parameter_evaluation"]
        historical = prepare_graph_version_identity(ir, contract, limits=IDENTITY)
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == version)
            .values(
                execution_contract=historical.values.execution_contract,
                execution_contract_digest=historical.digests.execution_contract_digest,
                deployment_digest=historical.digests.deployment_digest,
            )
        )
    before = await start_rows(database)

    async with client_for(app) as client:
        fresh = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "new")
        )
        replayed = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "saved")
        )
        mismatch = await client.post(
            RUNS, json={"params": {"changed": 1}}, headers=keyed(headers, "saved")
        )

    assert original.status_code == 201
    assert error_of(fresh).error.code == "API010"
    assert replayed.status_code == 200
    assert replayed.json() == original.json()
    assert error_of(mismatch).error.code == "API004"
    assert await start_rows(database) == before
