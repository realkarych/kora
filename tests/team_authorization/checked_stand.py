import asyncio
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select, update

from kora.db.tables import run_inputs
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    EvaluationReceipt,
    EvaluationReport,
    EvaluationRules,
    QuotedClassification,
)
from kora.standalone.recorded_topics import RecordedTopics
from tests.support.ci_progress import progress
from tests.team_authorization.evaluation_stand import SUITE, Pilot
from tests.team_authorization.test_candidates import BASE, PATH
from tests.team_authorization.test_team_worker import TeamCase

EXAMPLE = Path("examples/checked-review")
GRAPH = (EXAMPLE / "graph.py").read_text()
RULES = EvaluationRules.model_validate_json((EXAMPLE / "rules.json").read_bytes())
INBOX = BASE + "/inbox"
CANDIDATE = GRAPH.replace(
    "Treat its text", "Treat paid orders as billing. Treat its text"
)
FIXED = GRAPH.replace("Treat its text", "Late couriers mean delivery. Treat its text")
MESSAGE = "📦 Hello courier, hello courier."


def recording(case: TeamCase) -> RecordedTopics:
    answers: list[tuple[str, QuotedClassification]] = []
    for source, replies in (
        (GRAPH, (("delivery", "courier"), ("billing", "charged twice"))),
        (CANDIDATE, (("billing", "paid"), ("billing", "refunded"))),
        (FIXED, (("delivery", "three days late"), ("billing", "twice"))),
    ):
        prompt = source.split('"""')[1]
        for message, (topic, quote) in (
            (SUITE.cases[1].params.message, replies[0]),
            (SUITE.cases[0].params.message, replies[1]),
            (MESSAGE, ("delivery", "courier")),
            ("Where is my order?", ("delivery", "missing")),
            ("Invalid quote", ("other", "   ")),
        ):
            rendered = (
                prompt.encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes({"message": message})
            )
            answers.append(
                (
                    sha256(rendered).hexdigest(),
                    QuotedClassification.model_validate(
                        {"topic": topic, "quote": quote}
                    ),
                )
            )
    assert case.runner.registry is not None
    return RecordedTopics(
        case.runner.installation,
        case.runner.worker,
        case.service.clock,
        tuple(answers),
        case.runner.registry,
    )


async def replace_source(pilot: Pilot, run_id: str, params: bytes) -> bytes:
    key = run_inputs.c.run_id == run_id[4:]
    async with pilot.case.service.database.transaction() as writer:
        original = await writer.scalar(select(run_inputs.c.params).where(key))
        await writer.execute(update(run_inputs).where(key).values(params=params))
    assert isinstance(original, bytes)
    return original


async def start(pilot: Pilot, message: str, key: str) -> str:
    response = await pilot.browser.post(
        PATH + "/runs",
        json={"params": {"message": message}},
        headers=pilot.author | {"idempotency-key": key},
    )
    assert response.status_code == 201, response.text
    async with asyncio.timeout(15):
        await pilot.worker.run_once()
    return response.json()["run_id"]


async def drive(pilot: Pilot, proposal: EvaluationReceipt) -> EvaluationReport:
    async with pilot.scheduler_turns(run_triggers=True) as turns:
        async with asyncio.timeout(60):
            await turns.wait_until_idle()
            await pilot.start(proposal)
            for _ in range(2 * len(pilot.suite.cases)):
                await turns.advance()
                progress.mark("claim")
                claim = await pilot.worker.claim()
                assert claim is not None
                progress.mark("execute")
                await pilot.worker.execute(claim)
        return await pilot.finish(proposal)
