import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from secrets import token_bytes

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.candidates import CandidateRoutes, candidate_receipt
from kora.api.graph_deployment import PreparedDeployment
from kora.api.graph_deployment_writer import GraphDeploymentTarget, store_graph_version
from kora.api.graph_protection import ProtectGraph, prompt_profile, working_version
from kora.api.graph_services import GraphServices
from kora.api.launchable_graphs import CheckedDetails, describe
from kora.api.run_trigger_limits import START_PREPARATION, START_READ_SECONDS
from kora.db import evaluations as storage
from kora.db.graph_deployment_reads import active_version_by_deployment_digest
from kora.db.graph_value_json import GraphValueFailure, GraphValueRejected, ObjectReader
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import Randomness
from kora.db.namespace_reads import read_namespace_secret_policy
from kora.db.protection import Protection, protection
from kora.db.protection_v1 import CANDIDATE_BYTES
from kora.db.retention import resolve_retention_snapshot
from kora.db.team_authentication import CandidateAccess, TeamDirectory
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import acquire_graph_snapshot
from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    GraphVersionPin,
    graph_version_read_hash_bytes,
    read_graph_version_identity,
)
from kora.engine.team_execution import TeamExecution, supported_attempt_policy
from kora.ir.checked_review import ANSWER_SCHEMA, TOPICS, valid_params
from kora.ir.json import JsonObject
from kora.ir.review import ReviewRule
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.candidates import Candidate
from kora.models.evaluations import (
    Checker,
    EvaluationCommand,
    EvaluationPlan,
    Message,
    Target,
    fingerprint,
)
from kora.models.launchable_graphs import LaunchableGraph
from kora.protocols.authentication import Principal

PROPOSAL_LIMITS = GraphVersionIdentityLimits(
    2 * CANDIDATE_BYTES, graph_version_read_hash_bytes(2 * CANDIDATE_BYTES)
)


class Conflict(Exception):
    pass


def named(settings: ProtectGraph, access: CandidateAccess) -> bool:
    return (
        access.viewer
        and access.editor
        and any(
            (entry.issuer, entry.subject) == (access.issuer, access.subject)
            for entry in settings.decision_makers
        )
    )


def independent(plan: EvaluationPlan, owner: str) -> bool:
    return owner not in (plan.candidate.author_id, plan.suite_author, plan.submitted_by)


async def checked_plan(
    connection: AsyncConnection, graph_id: str, identity: str
) -> tuple[storage.PlanRecord, EvaluationPlan]:
    row = await storage.Store(connection, graph_id).plan(identity)
    if row is None:
        raise Conflict()
    plan = EvaluationPlan.model_validate_json(row.document)
    if (
        plan.id != "ev_" + identity
        or plan.trial.version != "gv_" + identity
        or plan.graph_id != graph_id
        or plan.revision != row.revision
        or row.candidate_id != plan.candidate.candidate_id[3:]
        or row.trial_id != identity
        or fingerprint(plan) != row.digest
    ):
        raise Conflict()
    return row, plan


async def candidate(
    connection: AsyncConnection, graph_id: str, name: str, identity: str
) -> tuple[Candidate, str]:
    row = await storage.Store(connection, graph_id).candidate(identity)
    if row is None:
        raise Conflict()
    stored, ir = row
    profile = prompt_profile(ir, "codex")
    if (
        profile.content != stored.content_digest
        or profile.source != stored.source_digest
    ):
        raise Conflict()
    return candidate_receipt(stored, name), ir


@dataclass(frozen=True, slots=True)
class Classifier:
    check: Checker
    prompt: str = field(repr=False)
    review: ReviewRule | None = None

    @property
    def experiments(self) -> bool:
        return self.check == "support_topic.exact.v1" or (
            self.review is not None and self.review.critical is not MISSING
        )

    def matches(self, plan: EvaluationPlan) -> bool:
        return (
            self.check == plan.rules.check
            and plan.outcomes == (self.review.outcomes if self.review else MISSING)
            and plan.critical == (self.review.critical if self.review else MISSING)
        )

    def recordings(
        self, team: TeamExecution, messages: tuple[Message, ...], *, required: bool
    ) -> None:
        if self.check == "support_topic.quote.v1":
            return
        topics = self.review.outcomes if self.review else TOPICS
        for message in messages:
            rendered = (
                self.prompt.encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes(message.model_dump())
            )
            key = sha256(rendered).hexdigest()
            if key not in team.recorded_prompts:
                if required:
                    raise Conflict()
            elif not team.recorded_topic or not team.recorded_topic(key, topics):
                raise Conflict()


def classifier(ir: str, ns: str, name: str, *, checked: bool) -> Classifier | None:
    document = ObjectReader(ir).object()
    graph = document.get("graph")
    if (
        not isinstance(graph, dict)
        or not isinstance(params := graph.get("params"), dict)
        or not isinstance(nodes := graph.get("nodes"), dict)
        or not isinstance(node := nodes.get("classify"), dict)
        or not isinstance(config := node.get("config"), dict)
        or not isinstance(prompt := config.get("prompt"), str)
    ):
        return None
    allowed = {"nodes", "id", "namespace", "params", "triggers", "source"}
    review = None
    if not checked and "review" in graph:
        allowed.add("review")
        review = ReviewRule.model_validate(graph["review"])
        if review.step != "classify" or review.field != "topic":
            return None
    topics = review.outcomes if review else TOPICS
    output: JsonObject = {
        "type": "object",
        "properties": {"topic": {"type": "string", "enum": list(topics)}},
        "required": ["topic"],
        "additionalProperties": False,
        "$schema": "https://json-schema.org/draft/2020-12/schema",
    }
    if not (
        valid_params(params)
        and (checked or set(nodes) == {"classify"})
        and same_descriptor(
            config.get("output_schema"), ANSWER_SCHEMA if checked else output
        )
        and graph.get("id") == name
        and graph.get("namespace") == ns
        and graph.keys() <= allowed
        and set(node) == {"source", "inputs", "kind", "outputs", "config"}
        and node.get("kind") == "agent"
        and node.get("outputs")
        == {
            "summary": {"type": "StructuredOutput"},
            "session": {"type": "AgentSession"},
        }
        and node.get("inputs")
        == {"data": {"type": "StructuredOutput", "from": "$params"}}
        and set(config) == {"harness", "prompt", "workspace", "output_schema"}
        and config["harness"] == "codex"
        and config["workspace"] == {"repo": "local"}
        and document.get("runtime") == {"runtime": "local", "vcs": "git"}
    ):
        return None
    if checked:
        return Classifier("support_topic.quote.v1", prompt)
    if review:
        return Classifier("review.exact.v1", prompt, review)
    return Classifier("support_topic.exact.v1", prompt)


async def target(
    connection: AsyncConnection,
    env: "Environment",
    scope: GraphResourceScope,
    status: str,
) -> tuple[Target, str, Classifier]:
    services = env.services
    if (
        scope.graph_id != env.settings.graph_id
        or scope.namespace_id != env.settings.namespace_id
    ):
        raise Conflict()
    row = await storage.Store(connection, scope.graph_id).version(
        scope.version_id, status
    )
    if row is None:
        raise Conflict()
    release = LaunchableGraph(
        graph=env.graph_name,
        graph_version_id="gv_" + scope.version_id,
        number=row.number,
    )
    async with services.preparer.reserve(
        read_deadline=asyncio.get_running_loop().time() + START_READ_SECONDS
    ) as slot:
        if slot is None:
            raise TimeoutError()
        snapshot = await acquire_graph_snapshot(
            connection, scope, START_PREPARATION.snapshot
        )
        details = await slot.run(
            partial(describe, services.selection, env.ns, release, scope, snapshot)
        )
    if not isinstance(details, CheckedDetails):
        raise Conflict()
    ir = details.canonical_ir
    profile = prompt_profile(ir, "codex")
    contract = classifier(ir, env.ns, env.graph_name, checked=profile.checked)
    if row.source_digest != profile.source or contract is None:
        raise Conflict()
    digests = details.digests
    return (
        Target(
            version=release.graph_version_id,
            number=row.number,
            source_digest=row.source_digest,
            ir_digest=digests.ir_digest,
            contract_digest=digests.execution_contract_digest,
            deployment_digest=digests.deployment_digest,
            prompt_digest=profile.prompt,
        ),
        ir,
        contract,
    )


async def policy(connection: AsyncConnection, namespace_id: str) -> tuple[str, int]:
    data = await storage.policy_document(connection, namespace_id)
    if not supported_attempt_policy(data, installed_team=True):
        raise Conflict()
    retention = resolve_retention_snapshot(namespace=data.get("retention", {}))
    days = min(
        [30]
        + [
            int(item[:-1])
            for item in (retention.transcripts, retention.artifact_payloads)
            if item != "forever"
        ]
    )
    if not days:
        raise Conflict()
    return sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest(), days


@dataclass(frozen=True, slots=True)
class Environment:
    routes: CandidateRoutes
    settings: ProtectGraph
    team: TeamExecution
    ns: str
    graph_name: str
    randomness: Randomness = token_bytes

    @property
    def services(self) -> GraphServices:
        return self.routes.services

    async def current(self, connection: AsyncConnection) -> Protection:
        settings = self.settings
        if self.team.harness != "codex" or self.services.selection.harness != "codex":
            raise Conflict()
        graph_id, release, digest = await working_version(
            connection, settings.namespace_id, self.graph_name
        )
        if graph_id != settings.graph_id:
            raise Conflict()
        record = await protection(connection, graph_id)
        if record is None or not self.routes.configured(
            record, release.graph_version_id, digest
        ):
            raise Conflict()
        return record

    async def supports_proposal(
        self, connection: AsyncConnection, record: Protection, version: storage.Version
    ) -> bool:
        try:
            saved = await acquire_graph_version(
                connection,
                record.namespace_id,
                record.graph_id,
                record.baseline_id,
                max_encoded_bytes=PROPOSAL_LIMITS.max_encoded_bytes,
            )
            if saved is None:
                return False
            pin = GraphVersionPin(
                record.graph_id,
                record.baseline_id,
                saved.digests[1].decode(saved.encoding),
            )
            checked = read_graph_version_identity(saved, pin, limits=PROPOSAL_LIMITS)
        except GraphValueRejected as error:
            if error.reason is GraphValueFailure.BUDGET:
                return False
            raise
        profile = prompt_profile(checked.canonical_ir, "codex")
        if (
            saved.digests[2].decode(saved.encoding) != record.baseline_digest
            or profile.source != version.source_digest
            or profile.shape != record.shape_digest
            or profile.prompt != record.prompt_digest
        ):
            raise Conflict()
        contract = classifier(
            checked.canonical_ir, self.ns, self.graph_name, checked=profile.checked
        )
        return contract is not None and self.services.selection.recorded_codex

    async def plan(
        self, connection: AsyncConnection, identity: str
    ) -> tuple[storage.PlanRecord, EvaluationPlan]:
        job, plan = await checked_plan(connection, self.settings.graph_id, identity)
        if (
            plan.namespace_id != self.settings.namespace_id
            or plan.namespace != self.ns
            or plan.candidate.graph != self.graph_name
        ):
            raise Conflict()
        return job, plan

    async def prepare(
        self,
        writer: AsyncConnection,
        command: EvaluationCommand,
        actor: Principal,
        record: Protection,
        now: datetime,
    ) -> EvaluationPlan:
        suite, rules, identity = command.suite, command.rules, command.candidate_id
        if (
            suite is None
            or rules is None
            or identity is None
            or fingerprint(suite) != record.suite_digest
            or fingerprint(rules) != record.rules_digest
        ):
            raise Conflict()
        graph_id, namespace_id = record.graph_id, record.namespace_id
        selected, ir = await candidate(writer, graph_id, self.graph_name, identity[3:])
        profile = prompt_profile(ir, "codex")
        if (
            profile.checked != (rules.check == "support_topic.quote.v1")
            or profile.shape != record.shape_digest
            or profile.prompt == record.prompt_digest
            or await active_version_by_deployment_digest(
                writer, graph_id, selected.deployment_digest
            )
        ):
            raise Conflict()
        store = storage.Store(writer, graph_id)
        previous = await store.plans()
        if (
            len(previous) == 32 and previous[-1].revision == record.revision
        ) or await store.proposed(identity[3:], record.revision):
            raise Conflict()
        services = self.services
        prepared = await services.preparer.prepare(
            ObjectReader(ir).object(),
            GraphDeploymentSelectors(self.ns, self.graph_name, self.graph_name),
            services.selection,
            await read_namespace_secret_policy(writer, namespace_id),
        )
        if (
            not isinstance(prepared, PreparedDeployment)
            or prepared.inputs.logical.canonical_ir != ir
            or prepared.inputs.logical.digests.deployment_digest
            != selected.deployment_digest
        ):
            raise Conflict()
        owner = await store.suite_owner(record.suite_digest, actor.owner)
        if owner is None:
            raise Conflict()
        version = services.identifiers.new()
        await store_graph_version(
            writer,
            services.database.dialect,
            prepared,
            GraphDeploymentTarget(namespace_id, actor),
            graph_id,
            version,
            now,
            trial=True,
        )
        baseline, _, left = await target(
            writer,
            self,
            GraphResourceScope(namespace_id, graph_id, record.baseline_id),
            "active",
        )
        trial, _, right = await target(
            writer,
            self,
            GraphResourceScope(namespace_id, graph_id, version),
            "trial",
        )
        if (
            left.check != rules.check
            or right.check != rules.check
            or left.review != right.review
        ):
            raise Conflict()
        messages = tuple(case.params for case in suite.cases)
        for side in (left, right):
            side.recordings(self.team, messages, required=False)
        digest, days = await policy(writer, namespace_id)
        plan = EvaluationPlan(
            id="ev_" + version,
            graph_id=graph_id,
            namespace_id=namespace_id,
            namespace=self.ns,
            revision=record.revision,
            account_revision=await GraphAccounts().require_for_skip(
                writer, namespace_id, graph_id, lock=True
            ),
            baseline=baseline,
            trial=trial,
            candidate=selected,
            suite=suite,
            rules=rules,
            suite_author=owner,
            submitted_by=actor.owner,
            created_at=now,
            expires_at=now + timedelta(days=days),
            settings_digest=record.settings_digest,
            suite_digest=record.suite_digest,
            rules_digest=record.rules_digest,
            checker_digest=rules.checker_digest,
            outcomes=left.review.outcomes if left.review else MISSING,
            critical=left.review.critical if left.review else MISSING,
            profile_digest=self.team.recorded_profile or "",
            policy_digest=digest,
            max_runs=2 * rules.repeats * len(suite.cases),
        )
        await self.require(writer, record, plan, None, lock=True)
        await store.propose(
            version,
            previous[0].number + 1 if previous else 1,
            record.revision,
            identity[3:],
            fingerprint(plan),
            plan.model_dump_json(),
        )
        return plan

    async def require(
        self,
        connection: AsyncConnection,
        record: Protection,
        plan: EvaluationPlan,
        reviewer: str | None,
        *,
        lock: bool,
    ) -> None:
        namespace_id, graph_id = record.namespace_id, record.graph_id
        if (
            self.routes.clock.now() >= plan.expires_at
            or plan.namespace_id != namespace_id
            or plan.graph_id != graph_id
            or plan.namespace != self.ns
            or plan.candidate.graph != self.graph_name
            or record.revision != plan.revision
            or record.settings_digest != plan.settings_digest
            or record.suite_digest != plan.suite_digest
            or record.rules_digest != plan.rules_digest
            or plan.checker_digest != plan.rules.checker_digest
            or not self.services.selection.recorded_codex
            or plan.profile_digest != self.team.recorded_profile
            or self.team.confirmed() is not True
            or not await self.team.available_for(connection, namespace_id, lock=lock)
            or (await policy(connection, namespace_id))[0] != plan.policy_digest
            or record.baseline_id != plan.baseline.version[3:]
            or record.baseline_digest != plan.baseline.deployment_digest
            or record.prompt_digest != plan.baseline.prompt_digest
        ):
            raise Conflict()
        try:
            if (
                await GraphAccounts().require_for_skip(
                    connection, namespace_id, graph_id, lock=lock
                )
                != plan.account_revision
            ):
                raise Conflict()
        except GraphAccountRejected:
            raise Conflict() from None
        if reviewer is not None:
            access = await TeamDirectory().candidate_access(
                connection, reviewer, namespace_id, None, lock=lock
            )
            if (
                access is None
                or not access.transcripts
                or not named(self.settings, access)
                or not independent(plan, reviewer)
            ):
                raise Conflict()
        if (
            await storage.Store(connection, graph_id).suite_owner(record.suite_digest)
            != plan.suite_author
        ):
            raise Conflict()
        selected, ir = await candidate(
            connection, graph_id, self.graph_name, plan.candidate.candidate_id[3:]
        )
        profile = prompt_profile(ir, "codex")
        if (
            selected != plan.candidate
            or selected.ir_digest != plan.trial.ir_digest
            or selected.execution_contract_digest != plan.trial.contract_digest
            or selected.deployment_digest != plan.trial.deployment_digest
            or profile.shape != record.shape_digest
            or profile.checked != (plan.rules.check == "support_topic.quote.v1")
        ):
            raise Conflict()
        for material, status in ((plan.baseline, "active"), (plan.trial, "trial")):
            checked, saved, contract = await target(
                connection,
                self,
                GraphResourceScope(namespace_id, graph_id, material.version[3:]),
                status,
            )
            if (
                checked != material
                or not contract.matches(plan)
                or prompt_profile(saved, "codex").shape != record.shape_digest
                or (status == "trial" and saved != ir)
            ):
                raise Conflict()
