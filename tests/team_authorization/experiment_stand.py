import asyncio
from collections.abc import Mapping
from hashlib import sha256

import httpx
from sqlalchemy import insert, select

from kora.api.console_routes import CSRF, SESSION
from kora.db.tables import run
from kora.db.team_authentication import TeamDirectory
from kora.db.types import canonical_json
from kora.engine.cancellation import read_pending_state
from kora.ir.json import JsonObject
from kora.models.evaluations import EvaluationReceipt, EvaluationReport
from kora.models.experiments import BlindQueue, ExperimentReceipt, ExperimentView
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.db.seed import Seeder
from tests.plugins.authentication.team import membership
from tests.team_authorization.evaluation_stand import SUITE, Pilot
from tests.team_authorization.test_candidates import PATH
from tests.team_authorization.test_team_browser import mutation, person
from tests.team_authorization.test_team_clients import pair

URL = PATH + "/experiments"
BLIND = "/console" + URL
INPUT = SUITE.cases[0].params.model_dump()
SAME = SUITE.cases[1].params.model_dump()


async def designate(pilot: Pilot, directory: TeamDirectory) -> str:
    service = pilot.case.service
    owner = await person(service.database, directory, "annotator")
    grant = membership(
        service.namespace_id, viewer=True, approve=True, transcripts=True
    )
    async with service.database.transaction() as writer:
        await writer.execute(
            insert(directory.membership).values(
                owner_id=owner, **grant.model_dump(), **Seeder(writer).stamps()
            )
        )
    return owner


def approve(
    proposal: EvaluationReceipt, report: EvaluationReport, reviewer: str
) -> JsonObject:
    return {
        "action": "authorize",
        "key": "authorize",
        "plan_id": proposal.plan_id,
        "digest": proposal.plan_digest,
        "report_digest": report.report_digest,
        "role": "descriptive",
        "minutes": 30,
        "hypothesis": "B identifies more payment issues.",
        "reviewer_id": reviewer,
        "cohort": [INPUT, INPUT],
    }


def action(receipt: ExperimentReceipt, operation: str) -> JsonObject:
    return {
        "action": operation,
        "key": operation,
        "plan_id": receipt.plan_id,
        "digest": receipt.digest,
    }


def delivery(
    receipt: ExperimentReceipt, index: int, source: JsonObject = INPUT
) -> JsonObject:
    return {
        **action(receipt, "deliver"),
        "key": f"delivery-{index}",
        "source": source,
        "ticket": f"{index:032x}",
    }


async def post(
    pilot: Pilot,
    body: Mapping[str, object],
    *,
    operator: bool = False,
    status: int = 200,
) -> httpx.Response:
    response = await pilot.browser.post(
        pilot.path + "/experiments",
        headers=pilot.author if operator else pilot.maker,
        json=body,
    )
    assert response.status_code == status, response.text
    return response


async def status_of(pilot: Pilot) -> ExperimentView:
    response = await pilot.browser.get(pilot.path + "/experiments", headers=pilot.maker)
    assert response.status_code == 200, response.text
    return ExperimentView.model_validate_json(response.content)


async def renew(pilot: Pilot) -> None:
    session = pilot.team.console.sessions.start_team(pilot.case.colleague)
    assert session
    pilot.browser.cookies.set(SESSION, session[0])
    pilot.browser.cookies.set(CSRF, session[1].csrf)
    cli, _ = await pair(pilot.browser)
    pilot.browser.cookies.clear()
    pilot.maker = {"authorization": "Bearer " + cli.token}


async def label(
    pilot: Pilot, owner: str, item: str, topic: str, revision: int = 0
) -> None:
    browser = pilot.browser
    session = pilot.team.console.sessions.start_team(owner)
    assert session
    browser.cookies.set(SESSION, session[0])
    browser.cookies.set(CSRF, session[1].csrf)

    denied = await browser.get(BLIND, headers=SAME_ORIGIN)
    queue = await browser.get(BLIND + "?queue=labels", headers=SAME_ORIGIN)
    assert queue.status_code == 200, queue.text
    data = BlindQueue.model_validate_json(queue.content)
    entry = next(value for value in data.items if value.item == item)
    response = await browser.post(
        BLIND,
        headers=mutation(browser),
        json={
            "action": "label",
            "key": item + str(revision),
            "item": item,
            "revision": revision,
            "label": {"topic": topic},
        },
    )
    browser.cookies.clear()

    assert denied.status_code == 403
    assert set(queue.json()) == {"instructions", "outcomes", "items"}
    assert data.outcomes == ("billing", "delivery", "other")
    assert all(
        set(card) == {"item", "revision", "source", "deadline"}
        for card in queue.json()["items"]
    )
    assert entry.revision == revision
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"action", "revision", "item", "at"}


class Draws:
    def __init__(self, *bits: int) -> None:
        self.bits = list(bits)

    def __call__(self, count: int) -> bytes:
        assert count == 1
        return bytes([self.bits.pop(0)])


async def paired(pilot: Pilot, proposal: EvaluationReceipt) -> EvaluationReport:
    await pilot.start(proposal)
    runner = pilot.case.service.evaluations
    assert runner
    async with asyncio.timeout(30):
        for _ in range(2):
            await runner.step()
            await pilot.worker.run_once()
    return await pilot.finish(proposal)


async def pending_revision(pilot: Pilot, owner: str, run_id: str) -> str:
    ns, graph = pilot.settings.namespace_id, pilot.settings.graph_id
    async with pilot.case.service.database.read_snapshot() as reader:
        state = await read_pending_state(reader, ns, graph, run_id[4:])
        assert state
        assert state.status == "pending"
        assert not state.has_nodes
        target, updated = (
            await reader.execute(
                select(run.c.target_key, run.c.updated_at).where(run.c.id == run_id[4:])
            )
        ).one()
    fields = canonical_json(
        [
            "cancel",
            True,
            None,
            owner,
            ns,
            run_id[4:],
            graph,
            target,
            updated.isoformat(),
            state.model_dump(mode="json"),
            None,
        ]
    )
    return sha256(fields.encode() + b"nodeattemptwait").hexdigest()
