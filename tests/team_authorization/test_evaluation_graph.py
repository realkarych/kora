import asyncio
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import eval_plan, graph, graph_version
from kora.db.team_authentication import TeamDirectory
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    Classification,
    Evaluations,
    Message,
    TopicCase,
    TopicSuite,
    fingerprint,
)
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIRST,
    FIXED,
    api_capture,
    command,
    deployment,
    open_pilot,
    replay,
)
from tests.team_authorization.experiment_stand import (
    URL,
    Draws,
    approve,
    delivery,
    designate,
)
from tests.team_authorization.test_candidates import BASE, GRAPH, SOURCE
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]

NAME = "return_routing"


@pytest.mark.asyncio
async def test_protected_classifier_uses_its_own_name(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    message = Message(message="I was charged twice for a return label.")
    source = message.model_dump(mode="json")
    expected = Classification(topic="billing")
    example = TopicCase(
        id="duplicate-return-fee",
        params=message,
        expected=expected,
        rule="Duplicate charges are billing issues.",
    )
    suite = TopicSuite(name="returns", cases=(example,))
    replies = tuple(
        (
            sha256(
                text.split('"""')[1].encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes(source)
            ).hexdigest(),
            answer,
        )
        for text, answer in (
            (SOURCE, Classification(topic="delivery")),
            (FIXED, expected),
        )
    )
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        suite,
        randomness=Draws(1),
        name=NAME,
        recorded=replace(replay(case), replies=replies),
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner) | {"cohort": [source, source]}
        path = pilot.path + "/experiments"
        session = pilot.team.console.sessions.start_team(case.colleague)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)

        catalog = await pilot.browser.get(
            f"/console{BASE}/launchable-graphs/{NAME}", headers=SAME_ORIGIN
        )
        console = await pilot.browser.get(
            "/console" + pilot.path + "/evals",
            headers=SAME_ORIGIN,
            params={"plan": proposal.plan_id},
        )
        pilot.browser.cookies.clear()
        public = await pilot.browser.get(
            f"{BASE}/launchable-graphs/{NAME}", headers=pilot.maker
        )
        alias = await pilot.browser.get(EVAL, headers=pilot.maker)
        malformed = await pilot.browser.get(
            f"{BASE}/graphs/{NAME}%252Fextra/evals", headers=pilot.maker
        )
        wrong = await pilot.browser.post(URL, headers=pilot.maker, json=body)
        response = await pilot.browser.post(path, headers=pilot.maker, json=body)
        opened = ExperimentReceipt.model_validate_json(response.content)
        accepted = await pilot.browser.post(
            path, headers=pilot.author, json=delivery(opened, 1, source)
        )
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        blocked = await pilot.browser.post(
            pilot.path + "/evals",
            headers=pilot.maker,
            json=command(proposal, "release", report),
        )

        assert catalog.headers["X-Kora-Evaluations"] == "recorded"
        assert catalog.headers["X-Kora-Experiments"] == "recorded"
        assert public.status_code == 200
        assert public.json() == catalog.json()
        assert "X-Kora-Evaluations" not in public.headers
        assert "X-Kora-Experiments" not in public.headers
        assert Evaluations.model_validate_json(console.content).report == report
        assert report.plan.graph_id == pilot.settings.graph_id
        assert report.plan.candidate.graph == NAME
        assert alias.status_code == malformed.status_code == wrong.status_code == 404
        assert accepted.status_code == 200
        assert accepted.json()["version"] == proposal.trial
        assert blocked.status_code == 409


@pytest.mark.asyncio
async def test_mismatched_plan_and_rebound_graph_fail_closed(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, name=NAME
    ) as pilot:
        proposal = await pilot.propose()
        plan = (await pilot.report(proposal)).plan
        path = pilot.path + "/evals"
        query = {"plan": proposal.plan_id}
        body = command(proposal, "confirm")
        row = update(eval_plan).where(eval_plan.c.id == proposal.plan_id[3:])
        for forged in (
            plan.model_copy(
                update={"candidate": plan.candidate.model_copy(update={"graph": GRAPH})}
            ),
            plan.model_copy(update={"graph_id": case.service.identifiers.new()}),
        ):
            digest = fingerprint(forged)
            async with case.service.database.transaction() as writer:
                await writer.execute(
                    row.values(document=forged.model_dump_json(), digest=digest)
                )

            detail = await pilot.browser.get(path, headers=pilot.maker, params=query)
            confirm = await pilot.browser.post(
                path, headers=pilot.maker, json=body | {"plan_digest": digest}
            )

            assert detail.status_code == confirm.status_code == 409
            assert "report" not in detail.json()

        async with case.service.database.transaction() as writer:
            await writer.execute(
                row.values(document=plan.model_dump_json(), digest=fingerprint(plan))
            )
            await writer.execute(
                update(graph).where(graph.c.id == plan.graph_id).values(name=GRAPH)
            )
        replacement = await pilot.browser.post(
            pilot.path + "/versions",
            headers=pilot.author,
            json=deployment(tmp_path, SOURCE, NAME),
        )
        assert replacement.status_code == 201, replacement.text
        session = pilot.team.console.sessions.start_team(case.colleague)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)

        card = await pilot.browser.get(
            f"/console{BASE}/launchable-graphs/{NAME}", headers=SAME_ORIGIN
        )
        pilot.browser.cookies.clear()
        listing = await pilot.browser.get(path, headers=pilot.maker)
        queue = await pilot.browser.get(
            pilot.path + "/experiments", headers=pilot.maker
        )
        alias = await pilot.browser.get(EVAL, headers=pilot.maker)
        stale = await pilot.browser.post(path, headers=pilot.maker, json=body)
        wrong = await pilot.browser.post(
            pilot.path + "/experiments",
            headers=pilot.maker,
            json={
                "action": "pause",
                "plan_id": proposal.plan_id,
                "key": "stale",
                "digest": proposal.plan_digest,
            },
        )

        assert card.status_code == 200
        assert "X-Kora-Evaluations" not in card.headers
        assert "X-Kora-Experiments" not in card.headers
        assert (
            listing.status_code
            == queue.status_code
            == stale.status_code
            == wrong.status_code
            == 409
        )
        assert alias.status_code == 404


@pytest.mark.asyncio
async def test_other_topic_vocabulary_cannot_create_trials(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    baseline = SOURCE.replace('"billing"', '"returns"')
    trial = FIRST.replace('"billing"', '"returns"')
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, name=NAME, baseline=baseline
    ) as pilot:
        candidate = await pilot.browser.post(
            pilot.path + "/candidates",
            json=deployment(tmp_path, trial, NAME) | {"expected_revision": 1},
            headers=pilot.author,
        )
        body = {
            "action": "propose",
            "candidate_id": candidate.json()["candidate_id"],
            "key": "unsupported",
            "expected_revision": 1,
            "suite": pilot.suite.model_dump(mode="json"),
            "rules": pilot.rules.model_dump(mode="json"),
        }
        path = pilot.path + "/evals"

        catalog = await pilot.browser.get(
            f"{BASE}/launchable-graphs/{NAME}", headers=pilot.author
        )
        listing = await pilot.browser.get(path, headers=pilot.author)
        refused = await pilot.browser.post(path, headers=pilot.author, json=body)
        async with case.service.database.read_snapshot() as reader:
            versions = (await reader.scalars(select(graph_version.c.status))).all()

        assert catalog.status_code == 200
        assert "X-Kora-Experiments" not in catalog.headers
        assert not Evaluations.model_validate_json(listing.content).can_propose
        assert refused.status_code == 409
        assert versions == ["active"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("baseline", "compatible"),
    [(SOURCE, True), (SOURCE.replace('"billing"', '"returns"'), False)],
    ids=("supported", "foreign-enum"),
)
async def test_first_listing_while_deployment_owns_preparer(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    baseline: str,
    compatible: bool,
) -> None:
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, name=NAME, baseline=baseline
    ) as pilot:
        path = pilot.path + "/evals"

        async with preparer.hold():
            response = await pilot.browser.get(path, headers=pilot.author)

        assert response.status_code == 200, response.text
        listing = Evaluations.model_validate_json(response.content)
        assert listing.can_propose is compatible
        assert listing.available
        assert listing.can_read
        assert listing.selected == pilot.settings.expected_graph_version
        assert listing.items == ()
        assert listing.report is None
        assert not preparer.read_would_wait


@pytest.mark.asyncio
async def test_new_selection_keeps_history_and_checks_saved_identity(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, name=NAME
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        released = await pilot.submit(pilot.maker, command(proposal, "release", report))
        path = pilot.path + "/evals"
        selected = update(graph_version).where(
            graph_version.c.id == released.selected[3:]
        )

        async with preparer.hold():
            listing = await pilot.browser.get(path, headers=pilot.maker)
            history = await pilot.report(proposal)

        current = Evaluations.model_validate_json(listing.content)
        assert current.can_propose
        assert current.selected == released.selected
        assert current.rollback is not None
        assert current.rollback.can_rollback
        assert [item.plan_id for item in current.items] == [proposal.plan_id]
        assert history.state == "released"
        assert history.plan == report.plan

        async with case.service.database.transaction() as writer:
            await writer.execute(selected.values(ir_digest="0" * 64))

        damaged = await pilot.browser.get(path, headers=pilot.maker)

        assert damaged.status_code == 409
        assert "items" not in damaged.json()

        async with case.service.database.transaction() as writer:
            await writer.execute(
                selected.values(
                    ir_digest=report.plan.trial.ir_digest,
                    execution_contract="x" * 262145,
                )
            )

        oversized = await pilot.browser.get(path, headers=pilot.maker)

        limited = Evaluations.model_validate_json(oversized.content)
        assert not limited.can_propose
        assert limited.items == current.items
        assert limited.rollback == current.rollback
