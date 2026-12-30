from hashlib import sha256
from typing import TYPE_CHECKING

from kora.api.review_checks import Fixture, check, fixture
from kora.api.review_contract import review_source
from kora.api.review_history import events
from kora.api.review_judge import ci_excerpt
from kora.engine.judge import Fact, FactRef, ReviewAccess, RunEvidence, Source
from kora.engine.judge_dispatch import ReviewInput
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.judge import JudgePreflight, JudgeRun
from kora.models.run_result import RunResult
from kora.models.run_review import ReviewInputError

if TYPE_CHECKING:
    from kora.api.run_review import Access


class JudgeUnavailable(Exception):
    pass


async def _recording(access: "Access") -> tuple[Fixture, RunResult | None, str | None]:
    await access.current()
    ns, item = access.namespace, access.selected
    async with access.routes.results.database.read_snapshot(
        deadline=access.deadline
    ) as reader:
        if await review_source(reader, ns, item.id) != item or not item.eligible(
            access.now
        ):
            raise JudgeUnavailable
        try:
            sample = await fixture(reader, ns, item)
        except ReviewInputError:
            raise JudgeUnavailable from None
        journal, partial = await events(reader, ns, item.id)
    result = await access.read_result(item, sample)
    if item.status == "succeeded" and result is None:
        raise JudgeUnavailable
    if result is None:
        return sample, None, None
    matches = [
        row.id
        for row in journal
        if row.kind == "attempt.succeeded"
        and row.attempt_id == result.attempt_id
        and row.node_path == result.node_path
    ]
    if partial or len(matches) != 1:
        raise JudgeUnavailable
    return sample, result, matches[0]


async def sources_available(access: "Access", operation: JudgePreflight) -> bool:
    sample, result, _ = await _recording(access)
    if result is None:
        return False
    sources: set[Source] = {"event", "check"}
    if sample.ci and ci_excerpt(sample.ci.log, result.output.get("quote")):
        sources.add("log")
    if sample.checkout is not None:
        sources.add("diff")
    return set(operation.definition.rubric.criterion.required_sources) <= sources


async def current_input(access: "Access", operation: JudgeRun) -> ReviewInput:
    sample, result, event_id = await _recording(access)
    ns, item = access.namespace, access.selected
    run = "run_" + item.id
    checked = check(sample, operation.expected, result, failed=item.status == "failed")
    facts: list[Fact] = []
    owned: tuple[str, ...] = ()
    if result and event_id:
        owned = (result.attempt_id,)

        def add(source: Source, text: str, digest: str, line: int = 1) -> None:
            if source in operation.definition.rubric.criterion.required_sources:
                facts.append(
                    Fact(
                        confirmed=True,
                        source=source,
                        excerpt=text,
                        ref=FactRef(
                            run_id=run,
                            attempt_id=owned[0],
                            event_id=event_id,
                            artifact_digest=digest,
                            line_ref=line,
                        ),
                    )
                )

        add("event", "attempt.succeeded", sha256(event_id.encode()).hexdigest())
        if checked.check == "pass":
            summary = sample.checker + " passed"
            add("check", summary, sha256(summary.encode()).hexdigest())
            if sample.ci and checked.answer:
                quote = checked.answer.quote
                excerpt = ci_excerpt(sample.ci.log, quote)
                if excerpt:
                    add(
                        "log",
                        excerpt,
                        sample.digest,
                        1 + sample.ci.log[: sample.ci.log.index(quote)].count("\n"),
                    )
            if sample.checkout is not None:
                patch = canonical_bytes(dict(result.output))
                add("diff", patch.decode(), sha256(patch).hexdigest())
    return ReviewInput(
        ReviewAccess(
            principal=access.principal,
            namespace_id=ns,
            run_id=run,
            owned_attempts=owned,
            blind_arm=None,
            judge_allowed=access.operator,
            within_retention=item.eligible(access.now),
        ),
        RunEvidence(
            namespace_id=ns,
            run_id=run,
            status="succeeded"
            if result
            else "failed"
            if item.status == "failed"
            else "cancelled",
            origin="production",
            visibility="full",
            facts=tuple(facts),
        ),
        checked.answer,
        checked.check,
    )
