import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from kora.api.agent_execution import AgentExecutionRefused
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.graph_json import ObjectReader
from kora.ir.node import ErrorClass
from kora.models.evaluations import Classification, QuotedClassification
from kora.models.first_agent import FirstAgentInstallation
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.protocols.evidence import (
    ClosureEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    NormalCompletionQuiescence,
)
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.time import Clock
from kora.standalone.team_worker import CancelledTurn, DispatchCancelled, TeamTurn

MODEL = "recorded-support-topic-v1"


@dataclass(frozen=True, slots=True, repr=False)
class RecordedTopics:
    installation: FirstAgentInstallation
    registration: WorkerRegistration
    clock: Clock
    replies: tuple[tuple[str, Classification | QuotedClassification], ...]
    registry: Path

    def __post_init__(self) -> None:
        if not 1 <= len(self.replies) <= 128 or len(dict(self.replies)) != len(
            self.replies
        ):
            raise AgentExecutionRefused()

    @property
    def profile(self) -> str:
        material = [
            MODEL,
            self.installation.model_dump(mode="json"),
            self.registration.model_dump(mode="json"),
            [
                (
                    key,
                    value.model_dump()
                    if isinstance(value, QuotedClassification)
                    else value.topic,
                )
                for key, value in self.replies
            ],
        ]
        return sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()

    def confirmed(
        self, installation: FirstAgentInstallation, registration: WorkerRegistration
    ) -> bool:
        return self.installation == installation and self.registration == registration

    def accepts_topic(self, key: str, topics: tuple[str, ...]) -> bool:
        reply = dict(self.replies).get(key)
        return isinstance(reply, Classification) and reply.topic in topics

    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn | CancelledTurn:
        cancelled = False
        try:
            await authorize()
        except DispatchCancelled:
            cancelled = True
        now = self.clock.now()
        closure = ClosureEvidence(
            runtime=NormalCompletionQuiescence(
                kind="normal_completion",
                attempt_id=history.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                record_ref=MODEL,
                observed_at=now,
                scope=EvidenceScope.LEADER_GROUP_ENV_SWEEP,
            ),
            dispatchers=(
                DispatcherClosure(
                    quiescence=DispatcherQuiescence(
                        attempt_id=history.attempt_id,
                        execution_domain_id=grant.execution_domain_id,
                        dispatcher_id=grant.dispatcher_id,
                        worker_incarnation_id=grant.incarnation_id,
                        lease_generation=grant.lease_epoch,
                        closed_at=now,
                        evidence_ref=MODEL,
                    ),
                    provenance="registry_acknowledgement",
                    process=None,
                ),
            ),
            publication=None,
        )
        if cancelled:
            return CancelledTurn(closure)
        request = ObjectReader(payload.decode(), allow_whitespace=True).object()
        rendered, config = request.get("rendered"), request.get("config")
        if (
            not isinstance(rendered, dict)
            or not isinstance(prompt := rendered.get("prompt"), str)
            or not isinstance(config, dict)
            or config.get("harness") != "codex"
            or config.get("tool_policy") != {"deny": ["*"]}
            or request.get("resources") != []
            or request.get("secret_aliases") != {}
            or stop.is_set()
            or asyncio.get_running_loop().time() >= deadline
        ):
            raise AgentExecutionRefused()
        reply = dict(self.replies).get(sha256(prompt.encode()).hexdigest())
        coverage = UsageCoverage(
            version=1,
            observation_id=history.attempt_id,
            observation_sequence=1,
            observed_at=now,
            completeness="partial",
            attribution_gap=False,
            observation_gap=False,
        )
        usage = UsageRow(
            model=MODEL,
            input_tokens=10,
            cached_input_tokens=0,
            cache_creation_tokens=0,
            output_tokens=1,
            reasoning_tokens=0,
            known_token_fields=frozenset(("input_tokens", "output_tokens")),
            cache_creation_by_ttl=None,
            reported_usd=None,
            observation_id=history.attempt_id,
            observation_sequence=1,
            observed_at=now,
            completeness="partial",
            basis="price_table",
            billing_class="api_key",
            delta_of_session_totals=False,
            source={},
        )
        result = SessionResult(
            harness="codex",
            installed_version=CODEX_VERSION,
            session_id=None,
            billing_class="api_key",
            stop_reason="completed" if reply else "failed",
            terminal_reason=None,
            api_error_status=None,
            error_class=None if reply else ErrorClass.HARNESS_ERROR,
            error_summary=None,
            output=OutputCandidate(source="result_text", value=reply.model_dump())
            if reply
            else None,
            output_diagnostic=None,
            usage=(usage,),
            usage_coverage=coverage,
            turns=1,
            denials=DenialSample(items=(), total=0),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )
        return TeamTurn("sha256:" + sha256(payload).hexdigest(), MODEL, result, closure)
