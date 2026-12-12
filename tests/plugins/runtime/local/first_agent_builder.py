import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from kora.executor.digests import object_digest
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObjectField
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import FirstAgentInstallation, check_first_agent_request
from kora.models.worker_claims import WorkerClaim, decoded_claim
from kora.observability import LoggingSettings, ProcessDiagnostics, configure_process
from kora.plugins.harness.fake.adapter import COMPONENT
from kora.plugins.runtime.local.agent import AgentAdmission, agent_admission
from kora.plugins.runtime.local.installation import InstallationConfiguration
from kora.plugins.runtime.local.serving import decoded_workload
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import (
    FirstAgentInputs,
    FirstAgentMismatch,
    FirstAgentSource,
)
from kora.protocols.harness import SessionSpec
from kora.protocols.runtime import CheckoutSource, Workload
from kora.protocols.time import SystemClock
from kora.protocols.vcs import CheckoutPlan, WorkspaceRef, WorkspaceTarget
from kora.runner.agent import COMPONENT as HOST
from kora.runner.agent import AgentHost, HostServices
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.journal import RunningJournal
from kora.testing.first_agent import build_first_agent_spec
from kora.testing.runner import testing_sources
from kora.testing.script import FakeScript


def witness_script() -> bytes:
    return FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [
                {
                    "kind": "event",
                    "event": "turn",
                    "data": {
                        "message_id": "turn-1",
                        "truncated": False,
                        "text": "agent session persistence",
                    },
                },
                {
                    "kind": "tool_call",
                    "tool": "Read",
                    "tool_use_id": "denied-read",
                    "agent_id": None,
                    "input_shape": {"file_path": "seed.txt"},
                    "outcome": {"is_error": False, "content": "done"},
                },
                {
                    "kind": "usage",
                    "data": {
                        "observation_id": "observation-1",
                        "observation_sequence": 1,
                        "observed_at": "2026-01-01T00:00:00Z",
                        "message_id": "turn-1",
                        "agent_id": None,
                        "model": "fake-model",
                        "input_tokens": 11,
                        "cached_input_tokens": 0,
                        "cache_creation_tokens": 0,
                        "output_tokens": 7,
                        "reasoning_tokens": 0,
                        "known_token_fields": [
                            "cache_creation_tokens",
                            "cached_input_tokens",
                            "input_tokens",
                            "output_tokens",
                            "reasoning_tokens",
                        ],
                        "cache_creation_by_ttl": None,
                        "reported_usd": None,
                        "basis": "price_table",
                        "billing_class": "api_key",
                        "coverage": {
                            "version": 1,
                            "observation_id": "coverage-1",
                            "observation_sequence": 1,
                            "completeness": "complete",
                            "observed_at": "2026-01-01T00:00:00Z",
                            "attribution_gap": False,
                            "observation_gap": False,
                        },
                    },
                    "closes": True,
                },
                {
                    "kind": "output",
                    "source": "structured_output",
                    "value": {"score": 7},
                },
                {"kind": "result", "status": "success"},
            ],
        }
    ).serialise()


def original_workload(
    claim: WorkerClaim,
    inputs: FirstAgentInputs,
    spec: SessionSpec,
    workspace: WorkspaceRef,
) -> Workload:
    workload = Workload(
        attempt_id=claim.attempt_id,
        execution_domain_id=claim.execution_domain_id,
        dispatcher_id=claim.dispatcher_id,
        dispatcher_process=claim.process,
        execution_request=JsonObjectField(
            ObjectReader(inputs.request.decode()).object()
        ),
        execution_request_digest=inputs.request_digest,
        kind="agent",
        resolved_config=JsonObjectField(claim.resolved_config),
        workspace=WorkspaceTarget(root=workspace.root, host_path=workspace.root),
        checkout=CheckoutPlan(required_tools=(), credentials={}, files=(), steps=()),
        checkout_request=CheckoutSource(
            repo="local",
            rev=workspace.commit,
            pinned=None,
            branch="kora-attempt",
            protected_paths=(),
        ),
        publish=None,
        plan_executor="runner",
        env={},
        secret_refs={},
        harness_credentials={},
        artifact_inputs={},
        resources=(),
        limits=JsonObjectField(claim.limits),
        deadline=inputs.deadline,
        session_spec=spec,
    )
    return decoded_workload(bytearray(workload.model_dump_json().encode()))


def refused_host(
    host: AgentHost,
    work: Workload,
    workspace: WorkspaceRef,
    source: FirstAgentSource | None,
) -> str:
    try:
        host.admitted(work, workspace, original=source)
    except KoraProtocolError as error:
        return error.code
    raise AssertionError("incorrect host inputs")


def check_consumer(
    inputs: FirstAgentInputs, work: Workload, workspace: WorkspaceRef, host: AgentHost
) -> None:
    source = inputs.source
    spec = work.session_spec
    assert spec is not None
    original = canonical_bytes(work.execution_request)
    before = work.model_dump_json()

    verified = inputs.check_workload(work)
    local = agent_admission(work, original=source)
    admitted = host.admitted(work, workspace, original=source)

    assert isinstance(local, AgentAdmission)
    assert original == inputs.request
    assert (
        local.request.request_digest == admitted.request_digest == source.request_digest
    )
    assert object_digest(work.execution_request) == admitted.request_digest
    assert verified.request == original
    assert verified.run_id == inputs.run_id
    assert verified.session.price_table == inputs.session.price_table
    assert (
        verified.execution
        == local.request.execution
        == admitted.execution
        == inputs.execution
    )
    assert admitted.spec == spec
    assert admitted.stall_after_ns == 1000 * int(inputs.stall_after_us)
    assert admitted.max_events == local.request.limits.max_events
    assert admitted.deadline == inputs.deadline
    assert work.model_dump_json() == before
    integer = JsonObjectField({**work.limits, "max_events": 1})
    for count in (1, 1.0):
        document = JsonObjectField(
            {**work.execution_request, "limits": {**work.limits, "max_events": count}}
        )
        counted = FirstAgentSource(canonical_bytes(document), object_digest(document))
        candidate = work.model_copy(
            update={
                "limits": integer,
                "execution_request": document,
                "execution_request_digest": counted.request_digest,
            }
        )
        observed = agent_admission(candidate, original=counted)
        if type(count) is int:
            assert isinstance(observed, AgentAdmission)
            assert host.admitted(candidate, workspace, original=counted).max_events == 1
        else:
            assert observed == "workload_kind_unavailable"
            assert (
                refused_host(host, candidate, workspace, counted)
                == "agent_execution_invalid"
            )
    for other in (
        None,
        replace(source, request=source.request + b" "),
        replace(
            source,
            request_digest=object_digest(inputs.execution.model_dump(mode="json")),
        ),
    ):
        assert agent_admission(work, original=other) == "workload_kind_unavailable"
        assert refused_host(host, work, workspace, other) == "agent_execution_invalid"
    for other_workspace in (
        workspace.model_copy(update={"root": workspace.root + "/alias"}),
        workspace.model_copy(update={"attempt_id": inputs.run_id}),
        workspace.model_copy(update={"commit": "0" * 40}),
        workspace.model_copy(update={"base_commit": "0" * 40}),
        workspace.model_copy(update={"branch": "kora-attempt"}),
    ):
        assert (
            refused_host(host, work, other_workspace, source) == "workspace_untrusted"
        )
    process = work.dispatcher_process
    assert process is not None
    for changes in (
        {"dispatcher_id": "different"},
        {"execution_domain_id": "different"},
        {"dispatcher_process": process.model_copy(update={"leads_group": False})},
    ):
        try:
            inputs.check_workload(work.model_copy(update=changes))
        except FirstAgentMismatch:
            continue
        raise AssertionError("incorrect original binding")
    checkout = work.checkout_request
    assert checkout is not None
    compact = inputs.execution.model_dump(mode="json")
    changed = {**work.execution_request, "execution_policy": {}}
    another_run = {**work.execution_request, "run_id": work.attempt_id}
    mutations: list[dict[str, object]] = [
        {"attempt_id": inputs.run_id},
        {"execution_request_digest": object_digest(compact)},
        {"execution_request": another_run},
        {
            "execution_request": another_run,
            "execution_request_digest": object_digest(another_run),
        },
        {
            "execution_request": compact,
            "execution_request_digest": object_digest(compact),
        },
        {
            "execution_request": changed,
            "execution_request_digest": object_digest(changed),
        },
        {"resolved_config": {**work.resolved_config, "prompt": "private substitution"}},
        {"limits": {"stall_after_us": "1"}},
        {"secret_refs": {"TOKEN": "secret"}},
        {"env": {"TOKEN": "private"}},
        {"harness_credentials": {"TOKEN": "secret"}},
        {"plan_executor": "worker_host"},
        {"checkout_request": checkout.model_copy(update={"branch": "other"})},
        {"session_spec": spec.model_copy(update={"adapter_version": "fake-2"})},
        {"session_spec": spec.model_copy(update={"prompt": "private substitution"})},
        {
            "session_spec": spec.model_copy(
                update={"price_table": {**spec.price_table, "version": True}}
            )
        },
    ]
    if work.deadline is not None:
        mutations.append({"deadline": None})
    for update in mutations:
        altered = work.model_copy(update=update)
        assert agent_admission(altered, original=source) == "workload_kind_unavailable"
        assert (
            refused_host(host, altered, workspace, source) == "agent_execution_invalid"
        )
        try:
            inputs.check_workload(altered)
        except FirstAgentMismatch:
            continue
        raise AssertionError("an incompatible output source was accepted")
    assert work.model_dump_json() == before


def exercise_host(
    inputs: FirstAgentInputs,
    work: Workload,
    workspace: WorkspaceRef,
    diagnostics: ProcessDiagnostics,
) -> None:
    clock = SystemClock()
    log = diagnostics.logger(HOST)
    sources = testing_sources(diagnostics, InstallationConfiguration.empty())
    services = HostServices(
        resolver=sources.resolver,
        policy=sources.policies.policy(inputs.execution),
        ctx=ProtocolContext(
            namespace_id=inputs.history.namespace_id,
            run_id=inputs.run_id,
            attempt_id=work.attempt_id,
            logger=log,
            secrets=None,
            secret_admission=None,
            request_digest=inputs.request_digest,
            deadline=inputs.deadline,
            clock=clock,
            activity=NoActivity(),
        ),
        registry=diagnostics.registry,
        clock=clock,
        log=log,
    )
    root = Path(workspace.root) / "host-input"
    root.mkdir(mode=0o700)
    directory = DirectoryAnchor.open_path(root)
    journal = RunningJournal(directory, clock)
    try:
        host = AgentHost(services, journal, directory, workspace.root)
        check_consumer(inputs, work, workspace, host)
    finally:
        journal.close()
        directory.close()
    assert not list(root.iterdir())


def main() -> None:
    stream = sys.stdin.buffer
    claim = decoded_claim(
        ObjectReader(stream.readline().decode().strip()).object()
    ).claim
    assert claim is not None
    install = FirstAgentInstallation.model_validate_json(stream.readline())
    digest = stream.readline().strip().decode()
    payload = stream.readline().removesuffix(b"\n")
    inputs = check_first_agent_request(
        claim,
        install,
        "Summarize the repository.",
        payload,
        size=len(payload),
        digest=digest,
    )
    script = witness_script()
    seed = "79690274ee6423a3293cad98ec1531f665eba12e"
    workspace = WorkspaceRef(
        attempt_id=claim.attempt_id,
        root=sys.argv[1],
        repo="local",
        commit=seed,
        base_commit=seed,
        branch=None,
    )
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), "first-agent-builder", lambda: datetime.now(UTC)
    )
    try:
        for altered, expected in (
            (script.replace(b'"score":7', b'"score":9'), seed),
            (script, "0" * 40),
        ):
            try:
                build_first_agent_spec(
                    inputs,
                    altered,
                    workspace,
                    seed_commit=expected,
                    diagnostics=diagnostics,
                )
            except FirstAgentMismatch:
                continue
            raise AssertionError("a different script or seed was accepted")
        spec = build_first_agent_spec(
            inputs, script, workspace, seed_commit=seed, diagnostics=diagnostics
        )
        workload = original_workload(claim, inputs, spec, workspace)
        exercise_host(inputs, workload, workspace, diagnostics)
        sys.stdout.buffer.write(workload.model_dump_json().encode())
    finally:
        assert diagnostics.shutdown()


if __name__ == "__main__":
    main()
