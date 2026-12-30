from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from hashlib import sha256
from typing import TYPE_CHECKING

import httpx
from sqlalchemy.exc import IntegrityError

from kora.api.judge_evidence import JudgeUnavailable, current_input, sources_available
from kora.api.judge_worker import JudgeInstallation
from kora.api.review_contract import review_source
from kora.api.review_history import unpack
from kora.db import run_reviews as store
from kora.db.run_event_reads import run_event_scope
from kora.engine.agent_node_config import AgentRefused, authorize_judge
from kora.engine.judge import JudgeProfile, JudgeRequest, Label, Live
from kora.engine.judge_calibration import (
    CalibrationPolicy,
    calibrate_labels,
    calibrated_assessment,
)
from kora.engine.judge_dispatch import ReviewKey
from kora.models.judge import (
    JudgeCalibrate,
    JudgeOutcome,
    JudgePreflight,
    JudgeReport,
    JudgeRun,
    JudgeSample,
    JudgeUsage,
)
from kora.models.run_review import ReviewEntry, ReviewReceipt
from kora.protocols.agent_node import AgentJob, AgentNodeSpec

if TYPE_CHECKING:
    from kora.api.run_review import Action

CALIBRATION = CalibrationPolicy(
    min_per_label=1, min_agreement=Fraction(1), max_false_passes=0, max_false_fails=0
)


@dataclass(frozen=True)
class JudgeReview:
    action: "Action"
    operation: JudgeRun | JudgePreflight | JudgeCalibrate

    def report(self, result: JudgeReport) -> ReviewReceipt:
        entry = self.action.entry
        return ReviewReceipt(run_id=entry.run_id, key=entry.key, judge=result)

    def delivery(self, spec: AgentNodeSpec, run: str, key: str) -> str:
        return ReviewKey(
            namespace_id=self.action.access.namespace,
            run_id=run,
            rubric_version=self.operation.definition.rubric.version,
            profile_digest=spec.digest,
            key=key,
        ).delivery_id

    def blind_marker(self, spec: AgentNodeSpec, run: str) -> str:
        return "!" + store.judge_key(self.delivery(spec, run, "blind"))

    @property
    def rubric_digest(self) -> str:
        return sha256(
            self.operation.definition.rubric.model_dump_json().encode()
        ).hexdigest()

    async def execute(self) -> ReviewReceipt:
        access = self.action.access
        operation = self.operation
        installation = access.routes.installation
        try:
            if not installation:
                raise AgentRefused("judge disabled")
            try:
                spec = operation.definition.freeze()
            except ValueError:
                raise AgentRefused("invalid model or resource pins") from None
            rubric = operation.definition.rubric
            authorize_judge(
                spec,
                installation.policy(access.namespace),
                rubric.criterion.required_sources,
            )
            if isinstance(operation, JudgeCalibrate):
                return self.report(await self.calibrate(operation, spec))
            if isinstance(operation, JudgePreflight):
                if not await sources_available(access, operation):
                    return self.report(
                        JudgeReport(
                            action=operation.action, status="insufficient_evidence"
                        )
                    )
                await installation.preflight(access.namespace, spec, rubric)
                return self.report(
                    JudgeReport(
                        action=operation.action,
                        status="ready",
                        settings_digest=spec.digest,
                    )
                )
            return await self.dispatch(installation, operation, spec)
        except AgentRefused as error:
            return self.report(
                JudgeReport(
                    action=operation.action, status="refused", reason=str(error)
                )
            )
        except (
            JudgeUnavailable,
            OSError,
            TimeoutError,
            httpx.HTTPError,
            IntegrityError,
        ):
            return self.report(
                JudgeReport(action=operation.action, status="unavailable")
            )

    async def dispatch(
        self, installation: JudgeInstallation, operation: JudgeRun, spec: AgentNodeSpec
    ) -> ReviewReceipt:
        access = self.action.access
        entry = self.action.entry
        rubric = operation.definition.rubric
        current = await current_input(access, operation)
        request = current.prepare(rubric)
        if isinstance(request, str):
            return self.report(
                JudgeReport(
                    action="judge",
                    status=request,
                    check=current.hard_check if request != "unavailable" else None,
                )
            )
        delivery = self.delivery(spec, entry.run_id, entry.key)
        key = store.judge_key(delivery)
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            saved = await store.entries(reader, access.selected.id, access.now, key=key)
        if saved:
            existing = unpack(saved[0], access.selected)
            if (
                saved[0].digest != self.action.digest
                or not existing.judgment
                or existing.judgment.request_digest != request.digest
            ):
                raise JudgeUnavailable
            return ReviewReceipt(run_id=entry.run_id, key=entry.key, entry=existing)
        slot = access.routes.judge_slot
        if slot.locked():
            raise JudgeUnavailable
        async with slot:
            job = await installation.preflight(access.namespace, spec, rubric)
            pending = JudgeOutcome(
                delivery_id=delivery,
                rubric_version=rubric.version,
                rubric_digest=self.rubric_digest,
                settings_digest=spec.digest,
                request_digest=request.digest,
                harness=spec.target.harness,
                model=spec.target.model,
                provider=spec.target.provider,
                check="pass",
                status="unavailable",
                blind_label=operation.blind_label,
            )
            initial = ReviewEntry.model_validate(
                {**entry.model_dump(), "judgment": pending}
            )
            await self.reserve(initial, key, spec)
            if (await current_input(access, operation)).prepare(rubric) != request:
                raise JudgeUnavailable
            await access.current()
            outcome = await self.invoke(installation, job, request, pending)
            if (await current_input(access, operation)).prepare(rubric) != request:
                raise JudgeUnavailable
            result = ReviewEntry.model_validate(
                {**entry.model_dump(), "judgment": outcome}
            )
            await self.action.store_entry(result, previous=initial)
        return ReviewReceipt(run_id=entry.run_id, key=entry.key, entry=result)

    async def reserve(self, entry: ReviewEntry, key: str, spec: AgentNodeSpec) -> None:
        access = self.action.access
        await access.current()
        marker = self.blind_marker(spec, entry.run_id)
        async with access.routes.results.database.transaction(
            admission_deadline=access.deadline
        ) as writer:
            if not access.selected.eligible(access.now):
                raise JudgeUnavailable
            if not await store.entries(
                writer, access.selected.id, access.now, key=marker
            ):
                await store.reserve(
                    writer,
                    access.selected.id,
                    marker,
                    self.action.digest,
                    entry.at,
                    entry.expires_at,
                    None,
                )
            elif entry.judgment and entry.judgment.blind_label is not None:
                raise AgentRefused("blind rating must precede the first verdict")
            await store.reserve(
                writer,
                access.selected.id,
                key,
                self.action.digest,
                entry.at,
                entry.expires_at,
                entry.model_dump_json(),
            )

    async def invoke(
        self,
        installation: JudgeInstallation,
        job: AgentJob,
        request: JudgeRequest,
        pending: JudgeOutcome,
    ) -> JudgeOutcome:
        try:
            result = await installation.submit(
                self.action.access.namespace, job, request, pending.delivery_id
            )
        except (OSError, TimeoutError, httpx.HTTPError):
            return pending
        except ValueError:
            return JudgeOutcome.model_validate(
                {**pending.model_dump(), "status": "error"}
            )
        usage = result.execution
        if not isinstance(usage, Live):
            raise JudgeUnavailable
        return JudgeOutcome.model_validate(
            {
                **pending.model_dump(),
                "status": "uncalibrated" if usage.within_limits else "usage_blocked",
                "label": result.verdict.label,
                "citations": tuple(
                    item.ref.event_id for item in result.verdict.citations
                ),
                "usage": JudgeUsage(
                    adapter=usage.adapter,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_microusd=usage.cost_microusd,
                ),
            }
        )

    async def calibrate(
        self, operation: JudgeCalibrate, spec: AgentNodeSpec
    ) -> JudgeReport:
        access = self.action.access
        pairs: list[tuple[str, Label, Label]] = []
        adapter = None
        deadlines: list[datetime] = []
        selected = self.action.entry.run_id
        samples = operation.samples
        target: Label | None = None
        if operation.target_key is not None:
            if any(sample.run_id == selected for sample in samples):
                raise AgentRefused("calibration target must be held out")
            samples += (JudgeSample(run_id=selected, key=operation.target_key),)
        elif samples[0].run_id != selected:
            raise JudgeUnavailable
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            for sample in samples:
                run = sample.run_id[4:]
                if not await run_event_scope(reader, access.namespace, run):
                    raise JudgeUnavailable
                source = await review_source(reader, access.namespace, run)
                delivery = self.delivery(spec, sample.run_id, sample.key)
                saved = await store.entries(
                    reader, run, access.now, key=store.judge_key(delivery)
                )
                if not source.eligible(access.now) or not saved:
                    raise JudgeUnavailable
                entry = unpack(saved[0], source)
                if entry.expires_at:
                    deadlines.append(entry.expires_at)
                row = entry.judgment
                if (
                    not row
                    or entry.key != sample.key
                    or not row.label
                    or row.status != "uncalibrated"
                    or row.rubric_digest != self.rubric_digest
                    or row.settings_digest != spec.digest
                    or not row.usage
                    or (adapter is not None and row.usage.adapter != adapter)
                ):
                    raise JudgeUnavailable
                adapter = row.usage.adapter
                if operation.target_key is not None and sample.run_id == selected:
                    target = row.label
                elif row.blind_label is not None:
                    marker = await store.entries(
                        reader,
                        run,
                        access.now,
                        key=self.blind_marker(spec, sample.run_id),
                    )
                    if (
                        not marker
                        or marker[0].document is not None
                        or marker[0].digest != saved[0].digest
                        or marker[0].expires_at != entry.expires_at
                    ):
                        raise JudgeUnavailable
                    pairs.append((sample.run_id, row.blind_label, row.label))
                else:
                    raise JudgeUnavailable
        result = calibrate_labels(
            CALIBRATION,
            operation.definition.rubric,
            JudgeProfile.bind(spec),
            adapter,
            tuple(pairs),
        )
        return JudgeReport(
            action="judge_calibrate",
            status="calibrated" if result.calibrated else "uncalibrated",
            settings_digest=spec.digest,
            uncalibrated=not result.calibrated,
            agreement=str(result.agreement),
            assessment=calibrated_assessment(result.rubric, target)
            if result.calibrated and target
            else None,
            evidence_expires_at=min(deadlines, default=None),
            false_passes=result.false_passes,
            false_fails=result.false_fails,
            disagreements=result.disagreements,
        )
