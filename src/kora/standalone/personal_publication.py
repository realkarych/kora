import asyncio
from dataclasses import dataclass
from functools import partial
from hashlib import sha256

from kora.db.attempt_patches import read_patch_chunk, read_patches
from kora.db.attempt_patches_v1 import CHUNK_BYTES
from kora.engine import publication_store as store
from kora.engine.custom_publishers import invoke
from kora.engine.personal_notifications import enqueue
from kora.engine.personal_publication import simulation_target
from kora.engine.publication_store import PublicationConflict, Reservation
from kora.engine.report_inputs import SummarySource
from kora.ir.json import JsonObject, JsonObjectField, JsonValue
from kora.ir.personal_extensions import PublicationSpec, valid_extension_output
from kora.ir.vcs_ref import VcsRef, VcsRefValidationError, parse_vcs_ref
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import DryRunAction, DryRunReceipt, PublicationAction
from kora.models.worker_claims import WorkerClaim
from kora.plugins.publisher.github_issue import GitHubIssue
from kora.plugins.publisher.github_pr import GitHubPR
from kora.plugins.publisher.offline import Simulation
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.publisher import (
    ConfluenceTarget,
    Destination,
    GitHubIssueTarget,
    Grant,
    PublicationIntent,
    Publisher,
    PublisherRefused,
    PublisherReply,
    RepositoryTarget,
    TelegramTarget,
)
from kora.standalone.personal_diagnostics import (
    RECOVERY_SKIPPED,
    log_publication_warning,
)
from kora.standalone.personal_outbox import PersonalOutbox, issue_publisher
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.report_process import ReportProcessError
from kora.standalone.report_result import ReportRequest


def target_for(destination: str) -> Destination:
    provider = destination.split(":")[0]
    if provider == "github_issue":
        return GitHubIssueTarget(
            name=destination, repo="offline/example", repository_id="1", account_id="1"
        )
    if provider == "telegram":
        return TelegramTarget(name=destination, chat_id="-1", max_bytes=4096)
    if provider == "confluence":
        return ConfluenceTarget(
            name=destination, site="offline", space="DEMO", parent_page="1"
        )
    return RepositoryTarget(
        name=destination,
        kind="github" if provider == "github" else "gitlab",
        repo="offline/example",
        repository_id="1",
        account_id="1",
        base_branch="main",
    )


async def simulate(
    namespace: str,
    graph_id: str,
    node_id: str,
    source: SummarySource,
    destination: str,
    inputs: JsonObject,
) -> JsonObject:
    payload = canonical_bytes(inputs)
    digest = sha256(payload).hexdigest()
    target = target_for(destination)
    vcs = isinstance(target, RepositoryTarget)
    intent = PublicationIntent(
        grant=Grant(
            namespace_id=namespace,
            graph_id=graph_id,
            graph_version_id=source.graph_version_id,
            step=source.node_path,
            destination=destination,
        ),
        target=target,
        run_id=source.run_id,
        node_id=node_id,
        approval_id=node_id,
        approval_revision=digest,
        artifact_id=source.inputs[0].version_id if source.inputs else node_id,
        artifact_digest=digest,
        checks={"simulation": digest},
        commit=digest if vcs else None,
        base_commit="0" * 64 if vcs else None,
    )
    simulation = Simulation(target)
    if intent.commit and intent.base_commit:
        simulation.base_sha = intent.base_commit
        simulation.commits[intent.commit] = (intent.base_commit, digest)
    publisher = simulation.prepare(intent, payload)
    if vcs:
        published = await invoke(publisher, "publish")
        published.verify(intent, "published")
    result = await invoke(publisher, "create")
    result.verify(intent, "created")
    if result.status == "created" and not isinstance(target, TelegramTarget):
        result = await invoke(publisher, "lookup")
        result.verify(intent, "observed")
    return {
        "destination": destination,
        "dry_run": True,
        "status": "reconciled" if result.status == "observed" else result.status,
        "intent_digest": intent.digest(),
    }


def simulation_action(
    run_id: str, node_id: str, path: str, payload: bytes
) -> JsonObject:
    receipt = DryRunReceipt.model_validate_json(payload)
    action = DryRunAction.model_validate(
        receipt.model_dump()
        | {
            "action_kind": "dry_run",
            "run_id": "run_" + run_id,
            "node_instance_id": "node_" + node_id,
            "step": path,
        }
    )
    return action.model_dump(mode="json")


class EmptyPatch(ValueError):
    pass


class VerificationFailed(ValueError):
    pass


def verify_command(check: JsonValue, change: VcsRef, patch_sha256: str) -> None:
    if not isinstance(check, dict) or (
        check.get("passed") is not True
        or check.get("timed_out") is not False
        or type(check.get("exit_code")) is not int
        or check.get("exit_code") != 0
        or check.get("repo") != change.repo
        or check.get("base_commit") != change.base_commit
        or check.get("change_commit") != change.commit
        or check.get("patch_sha256") != patch_sha256
    ):
        raise VerificationFailed()


def _payload(inputs: JsonObject) -> JsonObject:
    if len(inputs) == 1:
        item = next(iter(inputs.values()))
        if isinstance(item, dict):
            return item
    return inputs


def _key(spec: PublicationSpec, inputs: JsonObject) -> str | None:
    key: JsonValue = spec.dedup_key
    if isinstance(key, str) and key.startswith("inputs."):
        parts = key.split(".")[1:]
        key = inputs
        for part in parts:
            if not isinstance(key, dict) or part not in key:
                raise PublisherRefused()
            key = key[part]
        if key is None:
            raise PublisherRefused()
    elif key is None and spec.destination.startswith("github_issue:"):
        key = _payload(inputs).get("dedup_key")
    if key is not None and not isinstance(key, str):
        raise PublisherRefused()
    return key


def publication_receipt(action: PublicationAction) -> JsonObject:
    return {
        "dry_run": False,
        "destination": action.destination,
        "status": action.publication_status,
        "intent_digest": action.intent_digest,
    }


def _guard(stop: asyncio.Event, deadline: float) -> None:
    if stop.is_set() or asyncio.get_running_loop().time() >= deadline:
        raise ReportProcessError()


@dataclass(frozen=True, slots=True)
class PersonalPublications:
    outbox: PersonalOutbox
    repositories: PersonalRepositories

    async def _commit(
        self,
        claim: WorkerClaim,
        report: ReportRequest,
        inputs: JsonObject,
        stop: asyncio.Event,
        deadline: float,
    ) -> JsonObject:
        source = report.source
        raw = inputs.get("change")
        if (
            not isinstance(raw, dict)
            or not source.patch_sha256
            or raw.get("patch_sha256") != source.patch_sha256
            or source.change_ref is None
        ):
            raise VerificationFailed()
        change = parse_vcs_ref({k: v for k, v in raw.items() if k != "patch_sha256"})
        if not change.changed_paths or change.base_commit == change.commit:
            raise EmptyPatch()
        for name in source.verification_inputs:
            verify_command(inputs.get(name), change, source.patch_sha256)
        producer = next(item for item in source.inputs if item.name == "change")
        async with self.outbox.database.read_snapshot() as reader:
            records = await read_patches(
                reader, claim.namespace_id, claim.run_id, producer.attempt_id
            )
            if (
                len(records) != 1
                or records[0].sha256 != source.patch_sha256
                or records[0].base_rev != change.base_commit
                or not records[0].present
            ):
                raise VerificationFailed()
            patch = bytearray()
            for offset in range(0, records[0].size_bytes, CHUNK_BYTES):
                patch.extend(await read_patch_chunk(reader, records[0], offset))
        if not patch:
            raise EmptyPatch()
        for repo in self.repositories.repositories:
            if repo.project.repo == change.repo:
                pinned = repo.pinned(source.change_ref, change.base_commit)
                return await pinned.publication_commit(
                    change,
                    bytes(patch),
                    source.patch_sha256,
                    deadline=deadline,
                    stop=stop,
                )
        raise VerificationFailed()

    async def _prepare(
        self,
        claim: WorkerClaim,
        report: ReportRequest,
        spec: PublicationSpec,
        grant: Grant,
        node: str,
        stop: asyncio.Event,
        deadline: float,
    ) -> tuple[Reservation, Publisher]:
        binding = self.outbox.bindings.get(spec.destination)
        if binding is None or not binding.target.personal_direct:
            raise PublisherRefused()
        target = binding.target
        source = report.source
        inputs = source.resolve(report.summaries)
        fields = _payload(inputs)
        key = _key(spec, inputs)
        commit = base = None
        issue: JsonObject | None = None
        title = "Review checked changes"
        summary = spec.destination
        if isinstance(target, RepositoryTarget):
            data = await self._commit(claim, report, inputs, stop, deadline)
            change = inputs["change"]
            if not isinstance(change, dict):
                raise VerificationFailed()
            commit = str(change["commit"])
            base = str(change["base_commit"])
            payload = canonical_bytes(data)
            summary = f"Draft for {commit}"
        elif isinstance(target, GitHubIssueTarget):
            if not set(spec.notify_mentions or ()).issubset(target.notify_mentions):
                raise PublisherRefused()
            labels: JsonValue = (
                list(spec.labels)
                if spec.labels is not None
                else fields.get("labels", [])
            )
            if not isinstance(labels, list) or len(labels) > 16:
                raise PublisherRefused()
            heading = fields.get("title")
            body = fields.get("body")
            if not isinstance(heading, str) or not isinstance(body, str):
                raise PublisherRefused()
            title = heading
            summary = body[:1024]
            issue = {"title": title, "body": body, "labels": labels}
            payload = canonical_bytes(issue)
        elif isinstance(target, TelegramTarget):
            text = fields.get("text", fields.get("message"))
            if (
                not isinstance(text, str)
                or not 1 <= len(text.encode()) <= target.max_bytes
            ):
                raise PublisherRefused()
            title = "Telegram message"
            summary = text[:1024]
            payload = text.encode()
        else:
            raise PublisherRefused()
        scoped_key = (
            sha256(
                canonical_bytes(
                    {
                        "namespace": grant.namespace_id,
                        "graph": grant.graph_id,
                        "destination": grant.destination,
                        "key": key,
                    }
                )
            ).hexdigest()
            if key is not None
            else None
        )
        intent = PublicationIntent(
            grant=grant,
            target=target,
            run_id=claim.run_id,
            node_id=node,
            approval_id=None,
            approval_revision=None,
            artifact_id=source.inputs[0].version_id if source.inputs else node,
            artifact_digest=sha256(payload).hexdigest(),
            checks={
                "inputs": sha256(canonical_bytes(inputs)).hexdigest(),
                "config": sha256(canonical_bytes(source.config or {})).hexdigest(),
            },
            commit=commit,
            base_commit=base,
            dedup_key=scoped_key,
        )
        saved = Reservation(
            intent=intent,
            key=key,
            on_existing=spec.on_existing,
            notify_inbox=spec.notify_inbox,
            mentions=tuple(spec.notify_mentions or ()),
            issue=JsonObjectField(issue) if issue is not None else None,
            title=title,
            summary=summary,
        )
        return saved, binding.prepare(intent, payload)

    async def _reserve(
        self, claim: WorkerClaim, saved: Reservation
    ) -> tuple[str, Reservation, bool]:
        intent = saved.intent
        now = self.outbox.clock.now()
        unknown = PublisherReply(status="unknown", intent_digest=intent.digest())
        action = PublicationAction.model_validate(
            dict(PublicationAction.from_reply(intent, unknown, now))
            | {
                "dedup_key": saved.key,
                "publication_status": "reserved",
                "notification_status": "none",
            }
        )
        async with self.outbox.database.transaction() as writer:
            return await store.reserve(
                writer,
                claim,
                saved,
                self.outbox.ids.new(),
                now,
                action.model_dump(mode="json"),
            )

    async def _finish(
        self,
        rid: str,
        saved: Reservation,
        reply: PublisherReply,
        *,
        prior: bool = False,
    ) -> JsonObject:
        intent = saved.intent
        now = self.outbox.clock.now()
        reply.verify(intent, reply.status, deduplicated=prior)
        confirmed = reply.status in ("created", "observed")
        if (
            prior
            and confirmed
            and saved.expected_id
            and (
                saved.expected_id != str(reply.number)
                or saved.expected_url != reply.url
                or saved.expected_head != reply.head_sha
            )
        ):
            reply = PublisherReply(status="unknown", intent_digest=intent.digest())
            confirmed = False
        if prior and confirmed and saved.on_existing == "fail":
            reply = PublisherReply(status="refused", intent_digest=intent.digest())
            confirmed = False
        state = (
            "uncertain"
            if reply.status == "unknown"
            else "failed"
            if not confirmed
            else ("skipped" if saved.on_existing == "skip" else "reused")
            if prior
            else "published"
            if reply.status == "created"
            else "reconciled"
        )
        notify = confirmed and not prior and bool(saved.mentions)
        action = PublicationAction.model_validate(
            dict(
                PublicationAction.from_reply(
                    intent, reply, now, deduplicated=prior and confirmed
                )
            )
            | {
                "dedup_key": saved.key,
                "publication_status": state,
                "notification_status": "pending" if notify else "none",
                "notification_detail": "GitHub mention comment queued."
                if notify
                else None,
                "reason": "already_exists"
                if prior and state == "failed"
                else reply.reason
                or (
                    "publication_uncertain"
                    if state == "uncertain"
                    else "target_refused"
                    if state == "failed"
                    else None
                ),
            }
        )
        document: JsonObject = {"action": action.model_dump(mode="json")}
        if state == "uncertain" or notify:
            document["reservation"] = saved.model_dump(mode="json")
        async with self.outbox.database.transaction() as writer:
            await store.complete_publication(
                writer, rid, saved, reply, state, document, now
            )
            if confirmed and state != "skipped":
                await enqueue(
                    writer, saved, action.model_dump(mode="json"), self.outbox.ids, now
                )
        if notify:
            self.outbox.wake.set()
        if not confirmed:
            raise ReportProcessError()
        return publication_receipt(action)

    async def _send(
        self,
        claim: WorkerClaim,
        rid: str,
        saved: Reservation,
        publisher: Publisher,
        fresh: bool,
        stop: asyncio.Event,
        deadline: float,
    ) -> JsonObject:
        intent = saved.intent
        _guard(stop, deadline)
        if isinstance(publisher, GitHubIssue):
            check = partial(_guard, stop, deadline)
            if not fresh or saved.prior:
                reply = await publisher.lookup_readonly(prior=saved.prior, check=check)
                return await self._finish(rid, saved, reply, prior=saved.prior)
            reply = await publisher.publish_once(check=check)
            prior = reply.status == "observed" and saved.key is not None
            if reply.status == "unknown" and publisher.attempted.is_set():
                check()
                reply = await publisher.lookup_readonly(check=check)
            return await self._finish(rid, saved, reply, prior=prior)
        if not fresh or saved.prior:
            if saved.prior and isinstance(publisher, GitHubPR) and intent.dedup_key:
                found = await publisher.find_existing_by_dedup_key(intent.dedup_key)
                reply = found or PublisherReply(
                    status="unknown", intent_digest=intent.digest()
                )
            else:
                reply = await publisher.lookup_readonly()
            return await self._finish(rid, saved, reply, prior=saved.prior)
        if isinstance(publisher, GitHubPR):
            if intent.dedup_key:
                found = await publisher.find_existing_by_dedup_key(intent.dedup_key)
                if found is not None:
                    return await self._finish(rid, saved, found, prior=True)
            _guard(stop, deadline)
            branch = await publisher.publish_ref()
            branch.verify(intent, "published")
            if branch.status != "published":
                return await self._finish(rid, saved, branch)
            async with self.outbox.database.transaction() as writer:
                await store.branch_published(
                    writer, claim, intent.node_id, rid, self.outbox.clock.now()
                )
        _guard(stop, deadline)
        reply = await invoke(publisher, "create")
        prior = reply.status == "observed" and saved.key is not None
        if reply.status == "unknown":
            _guard(stop, deadline)
            reply = await publisher.lookup_readonly()
        return await self._finish(rid, saved, reply, prior=prior)

    async def _refused(
        self, claim: WorkerClaim, spec: PublicationSpec, node: str, reason: str
    ) -> None:
        now = self.outbox.clock.now()
        digest = sha256(
            canonical_bytes(
                {
                    "run": claim.run_id,
                    "node": node,
                    "config": dict(claim.resolved_config),
                }
            )
        ).hexdigest()
        provider = spec.destination.partition(":")[0]
        action = PublicationAction.model_validate(
            dict(
                action_kind=provider,
                destination=spec.destination,
                approval_id=None,
                node_instance_id="node_" + node,
                step=claim.node_path,
                bound_commit_sha=None,
                observed_head_sha=None,
                artifact_digest=digest,
                intent_digest=digest,
                status="refused",
                confirmed_draft=None,
                external_id=None,
                number=None,
                url=None,
                observed_at=now,
                personal_direct=True,
                reason=reason,
                publication_status="failed",
                notification_status="none",
            )
        )
        async with self.outbox.database.transaction() as writer:
            await store.record_refusal(
                writer,
                claim,
                spec,
                node,
                digest,
                self.outbox.ids.new(),
                now,
                action.model_dump(mode="json"),
            )

    async def execute(
        self,
        claim: WorkerClaim,
        report: ReportRequest,
        spec: PublicationSpec,
        stop: asyncio.Event,
        deadline: float,
    ) -> JsonObject:
        try:
            return await self._execute(claim, report, spec, stop, deadline)
        except (PublicationConflict, PublisherRefused):
            raise ReportProcessError() from None

    async def _execute(
        self,
        claim: WorkerClaim,
        report: ReportRequest,
        spec: PublicationSpec,
        stop: asyncio.Event,
        deadline: float,
    ) -> JsonObject:
        async with self.outbox.database.read_snapshot() as reader:
            graph, node = await simulation_target(
                reader,
                claim.namespace_id,
                claim.run_id,
                claim.node_path,
                claim.attempt_id,
            )
        _guard(stop, deadline)
        if report.resolved is not None:
            return report.resolved
        if spec.mode == "dry_run":
            return await simulate(
                claim.namespace_id,
                graph,
                node,
                report.source,
                spec.destination,
                report.source.resolve(report.summaries),
            )
        grant = Grant(
            namespace_id=claim.namespace_id,
            graph_id=graph,
            graph_version_id=report.source.graph_version_id,
            step=claim.node_path,
            destination=spec.destination,
        )
        try:
            saved, publisher = await self._prepare(
                claim, report, spec, grant, node, stop, deadline
            )
            if not valid_extension_output(
                spec,
                {
                    "dry_run": False,
                    "destination": spec.destination,
                    "status": "published",
                    "intent_digest": saved.intent.digest(),
                },
            ):
                raise PublisherRefused()

        except (ValueError, WorktreeError, VcsRefValidationError, OSError) as error:
            reason = "invalid_publication"
            if spec.destination.startswith(("gitlab:", "confluence:")):
                reason = "unsupported_live_provider"
            elif spec.destination not in self.outbox.bindings:
                reason = "target_not_configured"
            elif isinstance(error, EmptyPatch):
                reason = "empty_patch"
            elif isinstance(
                error, (WorktreeError, VerificationFailed, VcsRefValidationError)
            ):
                reason = "verification_failed"
            await self._refused(claim, spec, node, reason)
            raise ReportProcessError() from None
        _guard(stop, deadline)
        rid, saved, fresh = await self._reserve(claim, saved)
        return await self._send(claim, rid, saved, publisher, fresh, stop, deadline)

    async def _recover_one(self, rid: str, document: JsonValue, digest: str) -> None:
        _, saved = store.read_reservation(document)
        intent = saved.intent
        binding = self.outbox.bindings.get(intent.target.name)
        if (
            binding is None
            or digest != intent.digest()
            or binding.target != intent.target
        ):
            return
        if isinstance(intent.target, GitHubIssueTarget):
            reply = await issue_publisher(saved, self.outbox.bindings).lookup_readonly(
                prior=saved.prior
            )
        elif binding.reconcile:
            reply = await binding.reconcile(intent, saved.prior)
        else:
            reply = PublisherReply(status="unknown", intent_digest=digest)
        await self._finish(rid, saved, reply, prior=saved.prior)

    async def recover(self) -> None:
        after = ""
        while True:
            async with self.outbox.database.read_snapshot() as reader:
                rows = await store.unconfirmed(reader, after)
            if not rows:
                return
            for rid, document, digest in rows:
                after = rid
                try:
                    await self._recover_one(rid, document, digest)
                except ValueError:
                    log_publication_warning(RECOVERY_SKIPPED)
                except (ReportProcessError, PublicationConflict):
                    continue
