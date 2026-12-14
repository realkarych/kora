from pathlib import Path
from typing import Annotated, Literal, TypeAlias

from pydantic import Field

from kora.executor.digests import object_digest
from kora.ir.json import JsonObjectField
from kora.protocols.common import BoundaryModel
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import (
    LocalRuntimeBinding,
    OperationId,
    ProcessRegistration,
    ResourceId,
)
from kora.protocols.runtime import Workload
from kora.protocols.vcs import WorkspaceRef, WorkspaceTarget
from kora.runner.filesystem import DirectoryIdentity, FileIdentity

PI_READ_STAGE_ENV: str = "KORA_LOCAL_STAGE_PI_READ"
PI_READ_STAGE: str = "pi-read"
PI_READ_ATTEMPT: str = "owned-pi-read"
PI_READ_FIXTURES: str = "kora_tooling_fixture.fixtures_pi_lifetime"
PI_TEXT_FIXTURES: str = "kora_tooling_fixture.fixtures_pi_sequence"
PI_SUITE_FIXTURES: str = "kora_tooling_fixture.fixtures_pi_suite"
PI_SUITE_ATTEMPTS: tuple[str, ...] = tuple(
    f"owned-pi-suite-{slot:02}" for slot in range(1, 13)
)
PI_SUITE_READS: frozenset[str] = frozenset(
    PI_SUITE_ATTEMPTS[index] for index in (3, 4, 5, 10)
)
PI_SUITE_CONTROL_BYTES: int = 2 * 65_536 + 18_688
PiTextAttempt: TypeAlias = Literal["owned-pi-failure", "owned-pi-logging"]
PI_TEXT_ATTEMPTS: tuple[PiTextAttempt, ...] = ("owned-pi-failure", "owned-pi-logging")
PI_READ_FILE: str = "fixture.txt"
PI_READ_TEXT: str = "The installed Pi helper read the bound file."
PI_READ_MODEL: str = "claude-sonnet-4-5-20250929"
PI_READ_KEY: str = "pi-sdk-staged-read-credential-5c29"
PI_READ_BOOTSTRAP_BYTES: int = 8192
PiReadRole: TypeAlias = Literal["sdk", "read"]


class PiReadInputs(BoundaryModel):
    installation: Annotated[str, Field(min_length=1, max_length=2048)]
    identity: DirectoryIdentity
    manifest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    port: Annotated[int, Field(ge=1, le=65535)]
    feedback: Annotated[str, Field(min_length=1, max_length=103)]
    feedback_identity: FileIdentity
    feedback_owner: ProcessIdentity


class PiReadBootstrap(BoundaryModel):
    inputs: PiReadInputs
    binding: LocalRuntimeBinding
    invocation: ResourceId
    cutoff_ns: Annotated[int, Field(gt=0)]
    fixture: ProcessIdentity | None = None

    @property
    def roles(self) -> tuple[PiReadRole, ...]:
        return (
            ("sdk", "read")
            if self.binding.attempt_id == PI_READ_ATTEMPT
            or self.binding.attempt_id in PI_SUITE_READS
            else ("sdk",)
        )


class PiReadObserved(BoundaryModel):
    sdk: ProcessRegistration
    read: ProcessRegistration


class PiReadIntent(BoundaryModel):
    role: PiReadRole
    operation: OperationId

    def acknowledgement(self, phase: Literal["intent", "registration"]) -> bytes:
        return f"{self.role}:{self.operation}:{phase}".encode()


def pi_read_workload(
    root: Path,
    domain: str,
    dispatcher: ProcessIdentity,
    attempt_id: str = PI_READ_ATTEMPT,
    input_digest: str | None = None,
) -> Workload:
    checkout = str(root / "checkout")
    request = JsonObjectField(
        {"node": attempt_id}
        if input_digest is None
        else {"node": attempt_id, "input_digest": input_digest}
    )
    return Workload(
        attempt_id=attempt_id,
        execution_domain_id=domain,
        dispatcher_id="conformance",
        execution_request=request,
        execution_request_digest=object_digest(request),
        kind="agent",
        resolved_config=JsonObjectField({"harness": "pi", "model": PI_READ_MODEL}),
        workspace=WorkspaceTarget(root=checkout, host_path=checkout),
        checkout=WorkspaceRef(
            attempt_id=attempt_id,
            root=checkout,
            repo="local",
            commit="c0ffee",
            base_commit="c0ffee",
            branch="conformance",
        ),
        publish=None,
        plan_executor="runner",
        env={},
        secret_refs={},
        harness_credentials={},
        artifact_inputs={},
        resources=(),
        limits=JsonObjectField({}),
        deadline=None,
        session_spec=None,
        dispatcher_process=dispatcher,
    )
