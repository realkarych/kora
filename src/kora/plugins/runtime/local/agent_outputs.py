from dataclasses import dataclass, field
from hashlib import sha256
from threading import Event

from kora.ir.cost import PriceRevision
from kora.plugins.runtime.local.runtime import SessionFinalizationRead
from kora.protocols.agent_session_snapshot import (
    AgentSessionSourceMismatch,
    StructuredCandidateMissing,
    checked_structured_output,
    prepare_agent_session_snapshot,
)
from kora.protocols.runtime import Workload
from kora.runner.session_result import FinalizationCheckpoint
from kora.runner.session_result_encoding import (
    ResultEncodingRefused,
    ResultTooLarge,
    encode_finalization,
    encode_observation,
)


@dataclass(frozen=True, slots=True, repr=False)
class AgentOutputSource:
    payload: bytes
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "digest", sha256(self.payload).hexdigest())

    @property
    def size(self) -> int:
        return len(self.payload)


@dataclass(frozen=True, slots=True, repr=False)
class AgentOutputSources:
    attempt_id: str
    node_path: str
    source_binding_digest: str
    summary: AgentOutputSource
    session: AgentOutputSource


def _check_original_read(read: SessionFinalizationRead, workload: Workload) -> None:
    facts = read.facts
    spec = workload.session_spec
    result = read.observation.result
    if (
        facts.submitter.dispatcher_id != workload.dispatcher_id
        or facts.submitter.process != workload.dispatcher_process
        or facts.origin() != read.receipt.origin
        or spec is None
        or facts.implementation.name != result.harness
        or facts.implementation.version != result.installed_version
        or spec.harness != result.harness
        or spec.adapter_version != result.installed_version
    ):
        raise AgentSessionSourceMismatch()
    references = read.receipt.references
    checkpoint = FinalizationCheckpoint(
        format="kora.local.session-finalization/1",
        checked_result=references.checked_result,
        finalization=facts,
    )
    stop = Event()
    try:
        sibling = encode_finalization(checkpoint, (), stop)
        observation = encode_observation(read.observation, (), stop)
    except (ResultEncodingRefused, ResultTooLarge):
        raise AgentSessionSourceMismatch() from None
    if (
        len(sibling) != references.finalization.size
        or f"sha256:{sha256(sibling).hexdigest()}" != references.finalization.digest
        or len(observation) != references.checked_result.size
        or f"sha256:{sha256(observation).hexdigest()}"
        != references.checked_result.digest
    ):
        raise AgentSessionSourceMismatch()


def prepare_agent_output_sources(
    read: SessionFinalizationRead,
    workload: Workload,
    price: PriceRevision,
    *,
    worker_id: str,
) -> AgentOutputSources:
    _check_original_read(read, workload)
    if read.observation.cause not in (None, "completed"):
        raise StructuredCandidateMissing()
    candidate = checked_structured_output(read.observation.result)
    snapshot = prepare_agent_session_snapshot(
        read, workload, price, worker_id=worker_id, image_digest=None
    )
    return AgentOutputSources(
        snapshot.attempt_id,
        snapshot.node_path,
        snapshot.source_binding_digest,
        AgentOutputSource(candidate.canonical_bytes()),
        AgentOutputSource(snapshot.logical_bytes),
    )
