import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import deployment_selection
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.graph_json import ObjectReader
from kora.ir.json import MAX_CANONICAL_BYTES, JsonObject, JsonValue, parse_json_object
from kora.models.first_agent import (
    FirstAgentInstallation,
    FirstAgentProvider,
    check_first_agent_request,
)
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim, decoded_claim
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.first_agent import FirstAgentInputs, FirstAgentMismatch
from kora.protocols.harness import prompt_digest
from kora.protocols.runtime import Workload
from tests.api.claim_support import BEARER, poller
from tests.api.deployment_cases import GRAPH, LOCAL_CAPABILITIES, preparer
from tests.api.scheduler_claim_support import (
    promote_and_admit_agent,
    scheduler_claim_setup,
)
from tests.api.support import RequestIds, api_capture, client_for, deployment_services
from tests.api.worker_support import CAPABILITIES
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import HISTORY_LIMITS, WORKER_BYTES
from tests.engine.test_http_trigger_admission import KEY, RUNS, VERSIONS
from tests.support.local_runners import short_directory
from tests.support.local_runtime import state_root

__all__ = ["api_capture", "preparer"]
HERE = Path(__file__).resolve().parent
WITNESS = HERE.parents[3] / "knowledge/specs/examples/restart-witness.ir.json"
PROMPT = "Summarize the repository."


def selection(claim: WorkerClaim) -> FirstAgentInstallation:
    def provider(number: int, version: str) -> FirstAgentProvider:
        return FirstAgentProvider(
            selection_id=f"01M5CJXHG0000000000000000{number}",
            selection_revision=number,
            implementation_version=version,
        )

    return FirstAgentInstallation(
        execution_domain_id=claim.execution_domain_id,
        runtime=provider(1, "1"),
        vcs=provider(2, "1"),
        harness=provider(3, "fake-1"),
    )


def original_request(
    claim: WorkerClaim, selected: FirstAgentInstallation
) -> JsonObject:
    context = claim.execution_context
    return {
        "version": 1,
        "attempt_id": claim.attempt_id,
        "run_id": claim.run_id,
        "node_path": "agent",
        "kind": "agent",
        "graph": {
            "version_id": context.graph_version_id,
            "contract_digest": context.execution_contract_digest,
            "semantics": "kora.execution.v1",
        },
        "deadline": parse_json_object(claim.deadline.model_dump(mode="json")),
        "input_bindings": [],
        "render_profile": "kora.jinja2.v1",
        "config": {
            "harness": "claude",
            "prompt": PROMPT,
            "workspace": {"repo": "local"},
        },
        "rendered": {
            "prompt": PROMPT,
            "system_prompt_append": None,
            "workspace_revision": None,
        },
        "limits": claim.limits,
        "protected_paths": [],
        "retry_policy": context.retry_policy,
        "retry_source": None,
        "feedback": None,
        "providers": {
            role: {"name": name, **parse_json_object(pin.model_dump(mode="json"))}
            for role, name, pin in (
                ("runtime", "local", selected.runtime),
                ("vcs", "git", selected.vcs),
                ("harness", "fake", selected.harness),
            )
        },
        "publication": None,
        "resources": [],
        "secret_aliases": {},
        "price_table": parse_json_object(claim.price_table.model_dump(mode="json")),
        "execution_policy": claim.execution_policy,
    }


def encoded(document: JsonObject) -> bytes:
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def request_digest(payload: bytes) -> str:
    return "sha256:" + sha256(payload).hexdigest()


def verify_refusals(
    claim: WorkerClaim, selected: FirstAgentInstallation, checked: FirstAgentInputs
) -> None:
    payload = checked.request
    compact = encoded(parse_json_object(checked.execution.model_dump(mode="json")))
    changes: tuple[tuple[tuple[str, ...], JsonValue], ...] = (
        (("attempt_id",), claim.run_id),
        (("run_id",), claim.attempt_id),
        (("version",), True),
        (("version",), 1.0),
        (("graph", "contract_digest"), "0" * 64),
        (("providers", "harness", "implementation_version"), "fake-2"),
        (("providers", "runtime", "selection_revision"), 9),
        (("providers", "vcs", "selection_id"), selected.harness.selection_id),
        (("deadline",), None),
        (("execution_policy", "namespace_revision"), 20),
        (("execution_policy", "values", "node", "tool_policy"), {"deny": ["Read"]}),
        (("rendered", "prompt"), "different private prompt"),
        (("price_table", "version"), 5),
        (("limits", "stall_after_us"), "0"),
        (("unknown",), {}),
    )
    for path, replacement in changes:
        changed = ObjectReader(payload.decode()).object()
        target = changed
        for member in path[:-1]:
            target = cast(JsonObject, target[member])
        target[path[-1]] = replacement
        other = encoded(changed)

        with pytest.raises(
            FirstAgentMismatch, match="^the first agent inputs do not match$"
        ):
            check_first_agent_request(
                claim,
                selected,
                PROMPT,
                other,
                size=len(other),
                digest=request_digest(other),
            )

    non_integer: JsonObject = {**claim.limits, "max_events": 1.0}
    altered = claim.model_copy(update={"limits": non_integer})
    fractional = encoded(original_request(altered, selected))
    with pytest.raises(FirstAgentMismatch):
        check_first_agent_request(
            altered,
            selected,
            PROMPT,
            fractional,
            size=len(fractional),
            digest=request_digest(fractional),
        )
    for raw, size, digest in (
        (payload, len(payload) + 1, checked.request_digest),
        (payload, len(payload), request_digest(compact)),
    ):
        with pytest.raises(FirstAgentMismatch):
            check_first_agent_request(
                claim, selected, PROMPT, raw, size=size, digest=digest
            )
    for raw in (
        compact,
        payload + b"\n",
        b'{"version":1,' + payload[1:],
        b"\xff",
        b"[" * (MAX_CANONICAL_BYTES + 1),
    ):
        with pytest.raises(FirstAgentMismatch):
            check_first_agent_request(
                claim, selected, PROMPT, raw, size=len(raw), digest=request_digest(raw)
            )


async def exercise_worker(
    origin: str, root: Path, sockets: Path, registration: bytes
) -> tuple[WorkerClaim, FirstAgentInputs, bytes]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(HERE / "first_agent_worker.py"),
        origin,
        str(root),
        str(sockets),
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(45):
            assert process.stdin is not None
            assert process.stdout is not None
            process.stdin.write(registration + b"\n" + BEARER.encode() + b"\n")
            await process.stdin.drain()
            record = await process.stdout.readline()
            if not record:
                _, error = await process.communicate()
                pytest.fail(error.decode())
            claim = decoded_claim(ObjectReader(record.decode().strip()).object()).claim
            assert claim is not None
            selected = selection(claim)
            raw = encoded(original_request(claim, selected))
            digest = request_digest(raw)
            checked = check_first_agent_request(
                claim, selected, PROMPT, raw, size=len(raw), digest=digest
            )
            data = b"\n".join(
                (selected.model_dump_json().encode(), digest.encode(), raw, b"")
            )
            output, diagnostics = await process.communicate(data)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, diagnostics.decode()
    assert not output
    assert b"runtime.local.first_grant" in diagnostics
    assert b"runtime.local.spawn" not in diagnostics
    assert PROMPT.encode() not in diagnostics
    verify_refusals(claim, selected, checked)
    return claim, checked, record + data


async def host_input(data: bytes, root: Path) -> Workload:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(HERE / "first_agent_builder.py"),
        str(root),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(30):
            output, diagnostic = await process.communicate(data)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, diagnostic.decode()
    assert PROMPT.encode() not in diagnostic
    assert b"private substitution" not in diagnostic
    assert b"runner.agent.session_started" not in diagnostic
    return Workload.model_validate_json(output)


@pytest.mark.asyncio
@pytest.mark.parametrize("finite", [False, True])
async def test_first_agent_matches_original_local_grant_and_installed_builder(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    finite: bool,
    record_testsuite_property: Callable[[str, object], None],
) -> None:
    ledger = ConnectionLedger(database)
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    processor = replace(
        setup.processor, installation=deployment_selection("claude", LOCAL_CAPABILITIES)
    )
    clock = setup.clock
    capabilities = {
        "local": replace(
            CAPABILITIES, default_stall_after=processor.selection.default_stall_after
        )
    }
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, "claude"),
        worker_registration=WorkerRegistrationRoute(
            database, capabilities, clock, api_capture.diagnostics
        ),
        worker_claims=WorkerClaimsRoute(
            poller(database, clock, processor.selection.default_stall_after)
        ),
        worker_history=WorkerHistoryRoute(
            database,
            HISTORY_LIMITS,
            clock,
            worker_bytes=WORKER_BYTES,
            read_timeout=10.0,
        ),
    )
    ir = ObjectReader(WITNESS.read_text(), allow_whitespace=True).object()
    if finite:
        cast(JsonObject, ir["runtime"])["limits"] = {"timeout": "1h"}
    headers = {"Authorization": str(setup.user.request.authorization)}
    async with client_for(app) as client:
        deployed = await client.post(
            VERSIONS, json={"graph": GRAPH, "ir": ir, "resources": []}, headers=headers
        )
        started = await client.post(
            RUNS, json={"params": {}}, headers=headers | {"Idempotency-Key": KEY}
        )
    assert deployed.status_code == started.status_code == 201
    version = DeployResponse.model_validate(deployed.json())
    run = AcceptedRun.model_validate(started.json())
    await promote_and_admit_agent(replace(setup, processor=processor), run, version)
    root = state_root(tmp_path)

    with short_directory() as base:
        async with running_app(app) as origin:
            claim, checked, data = await exercise_worker(
                origin,
                root,
                base / "sockets",
                setup.registration.model_dump_json().encode(),
            )
    work = await host_input(data, tmp_path)
    projection = checked.check_workload(work)
    spec = work.session_spec

    assert checked.run_id == run.run_id.removeprefix("run_")
    assert checked.history.attempt_id == claim.attempt_id
    assert checked.history.count == 1
    assert checked.grant == claim.current_grant
    assert (
        claim.execution_context.graph_version_id
        == version.graph_version_id.removeprefix("gv_")
    )
    assert (checked.deadline is not None) is finite
    assert checked.execution.harness == "claude"
    assert checked.execution.node_path == "agent"
    assert checked.execution.policy_layers.namespace.deny == ()
    assert checked.execution.policy_layers.node.deny == ()
    assert checked.execution.policy_layers.namespace.allow == ()
    assert checked.execution.policy_layers.node.allow == ()
    assert checked.execution.runtime_attempt == 1
    assert not checked.execution.output_format
    assert checked.session.prompt_digest == prompt_digest(PROMPT)
    assert checked.session.price_table == claim.price_table
    assert checked.stall_after_us == claim.limits["stall_after_us"]
    assert checked.request_digest == request_digest(checked.request)
    assert projection.request_digest == checked.request_digest
    assert projection.request == checked.request
    assert projection.execution == checked.execution
    assert projection.session.price_table == checked.session.price_table
    assert spec is not None
    assert spec.harness == "fake"
    assert spec.adapter_version == "fake-1"
    assert spec.prompt == PROMPT
    assert spec.price_table_id == claim.price_table_id
    checked.check_spec(spec)
    for changed in (
        spec.model_copy(update={"prompt": "not the same"}),
        spec.model_copy(update={"adapter_version": "fake-2"}),
        spec.model_copy(update={"price_table": {**spec.price_table, "version": True}}),
    ):
        with pytest.raises(FirstAgentMismatch):
            checked.check_spec(changed)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert not (root / "workspaces").exists()
    record_testsuite_property(
        "first_agent_input",
        f"{database.dialect} {finite=} {checked.run_id} {claim.attempt_id} "
        f"{len(checked.request)} {checked.request_digest}",
    )
