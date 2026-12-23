import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select, update

from kora.api.console_routes import REDEMPTION, SESSION
from kora.api.console_sessions import BrowserIdentity, Credential
from kora.api.team_routes import TokenReceipt
from kora.db.connection import Database
from kora.db.tables import (
    approval_request,
    artifact_version,
    node_instance,
    team_membership,
    team_token,
    wait,
)
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref import VcsRef
from kora.models.console import LOGIN_LINK_PATH
from kora.models.inbox import BoundInboxPage, BoundInboxReceipt, BoundInboxReview
from kora.protocols.common import ProtocolContext
from tests.api.support import api_capture
from tests.api.test_console_bound_inbox import (
    BOUND,
    PUBLIC,
    BoundConsole,
    bound_console,
    issue_cli,
)
from tests.api.test_console_sessions import LOGOUT, SAME_ORIGIN
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_bound_approval import (
    BarrierReader,
    BoundCase,
    delete_branch,
    make_spec,
    open_case_approval,
    push_new_commit,
)
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import GONE_REPO, REPO
from tests.team_authorization.test_team_browser import mutation

__all__ = ["api_capture", "bound_console", "client", "signer"]


async def link_session(browser: AsyncClient) -> TokenReceipt:
    token = await issue_cli(browser)
    link = await browser.post(
        LOGIN_LINK_PATH,
        headers={"authorization": "Bearer " + token.token},
        json={"destination": "session"},
    )
    redeemed = await browser.get(link.json()["url"], headers=REDEMPTION)
    assert redeemed.status_code == 303
    return token


@dataclass(frozen=True)
class ReviewState:
    request: tuple[object, ...]
    writer_free: bool
    in_flight: int

    def assert_pending(self) -> None:
        assert self.request == ("pending", None, None)
        assert self.writer_free
        assert self.in_flight == 0


async def review_state(database: Database) -> ReviewState:
    async with database.read_transaction() as reader:
        state = (
            await reader.execute(
                select(
                    approval_request.c.status,
                    approval_request.c.approver,
                    approval_request.c.response,
                )
            )
        ).one()
    return ReviewState(
        tuple(state), database.writer_is_free(), database.units_in_flight()
    )


async def assert_pending(database: Database) -> None:
    (await review_state(database)).assert_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("reenabled", [False, True], ids=["disabled", "superseded"])
@pytest.mark.parametrize("credential", ["oidc", "cli-link", "bearer"])
async def test_reads_require_the_runs_pinned_graph_account(
    bound_console: BoundConsole, reenabled: bool, credential: str
) -> None:
    case = bound_console
    scope = case.run.scope
    async with case.signed_in(case.application(case.routes)) as browser:
        review = await case.open_review(browser)
        path, headers = BOUND, SAME_ORIGIN
        if credential == "cli-link":
            await link_session(browser)
        elif credential == "bearer":
            token = await issue_cli(browser)
            path, headers = PUBLIC, {"authorization": "Bearer " + token.token}
        async with case.database.transaction() as writer:
            accounts = GraphAccounts()
            await accounts.set_enabled(
                writer, scope.namespace_id, scope.graph_id, False, case.clock.now()
            )
            if reenabled:
                await accounts.set_enabled(
                    writer, scope.namespace_id, scope.graph_id, True, case.clock.now()
                )

        listing = await browser.get(path, headers=headers)
        detail = await browser.get(f"{path}/{review.item.id}", headers=headers)

        for response in (listing, detail):
            assert response.status_code == 403
            assert response.headers["cache-control"] == "no-store"
            assert review.item.id not in response.text
            assert review.revision not in response.text


@pytest.mark.asyncio
async def test_mixed_inbox_pages_only_include_current_graph_accounts(
    bound_console: BoundConsole,
) -> None:
    case = bound_console
    old = case.run
    scope = old.scope
    accounts = GraphAccounts()

    async def more_reviews(source: BoundCase, start: int, count: int) -> list[str]:
        paths = [f"review_{i}" for i in range(start, start + count)]
        async with case.database.transaction() as writer:
            seed = Seeder(writer, source.clock, source.identifiers)
            nodes = await seed.nodes(source.run_id, paths, "pending", True)
        items: list[str] = []
        for path, node_id in zip(paths, nodes, strict=True):
            run = replace(source, node_id=node_id, node_path=path)
            opened = await open_case_approval(
                case.database, run, make_spec(run, case.world)
            )
            items.append(opened.approval_id)
        return items

    async with case.signed_in(case.application(case.routes)) as browser:
        stale = await case.open_review(browser)
        hidden = await more_reviews(old, 0, 25)
        async with case.database.transaction() as writer:
            seed = Seeder(writer, old.clock, old.identifiers)
            await accounts.set_enabled(
                writer, scope.namespace_id, scope.graph_id, True, case.clock.now()
            )
            values = seed.run_values(
                scope.namespace_id, scope.graph_id, scope.version_id
            )
            await accounts.insert_run(writer, values)
            run_id = str(values["id"])
            node = await seed.node(run_id, "patch", status="succeeded")
            artifact = (await writer.execute(select(artifact_version))).mappings().one()
            artifact_id = seed.new_id()
            await writer.execute(
                artifact_version.insert().values(
                    {
                        **artifact,
                        "id": artifact_id,
                        "run_id": run_id,
                        "node_instance_id": node,
                    }
                )
            )
        current = replace(old, run_id=run_id, artifact_id=artifact_id)
        visible = await more_reviews(current, 0, 26)
        hidden.extend(await more_reviews(old, 25, 1))
        stale_path = f"{BOUND}/{stale.item.id}"
        token = await issue_cli(browser)

        first = await browser.get(BOUND, headers=SAME_ORIGIN)
        second = await browser.get(
            f"{PUBLIC}?status=all&cursor={visible[24]}",
            headers={"authorization": "Bearer " + token.token},
        )
        end = await browser.get(f"{BOUND}?cursor={visible[-1]}", headers=SAME_ORIGIN)
        hidden_cursor = await browser.get(
            f"{BOUND}?cursor={hidden[0]}", headers=SAME_ORIGIN
        )
        denied = await browser.get(stale_path, headers=SAME_ORIGIN)
        blocked = await browser.post(
            stale_path + "/respond",
            headers=mutation(browser),
            json={"revision": stale.revision, "decision": "approve"},
        )
        detail = await browser.get(f"{BOUND}/{visible[0]}", headers=SAME_ORIGIN)
        accepted = await browser.post(
            f"{BOUND}/{visible[0]}/respond",
            headers=mutation(browser),
            json={"revision": detail.json()["revision"], "decision": "approve"},
        )

    assert first.status_code == second.status_code == 200
    page = BoundInboxPage.model_validate_json(first.content)
    tail = BoundInboxPage.model_validate_json(second.content)
    assert [item.id for item in page.items] == visible[:25]
    assert page.next_cursor == visible[24]
    assert [item.id for item in tail.items] == visible[25:]
    assert tail.next_cursor is None
    assert end.json() == {"items": [], "next_cursor": None}
    assert hidden_cursor.status_code == 409
    assert hidden[0] not in hidden_cursor.text
    assert all(key not in first.text + second.text for key in [stale.item.id, *hidden])
    assert denied.status_code == blocked.status_code == 403
    assert stale.revision not in denied.text + blocked.text
    assert detail.status_code == accepted.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True], ids=["oidc", "cli-link"])
async def test_session_records_the_verified_actor_and_answers_once(
    bound_console: BoundConsole, linked: bool
) -> None:
    case = bound_console
    async with case.signed_in(case.application(case.routes)) as browser:
        token = await link_session(browser) if linked else None
        active = case.team.console.sessions.current(browser.cookies[SESSION])
        assert active is not None
        review = await case.open_review(browser)
        decision = "reject" if linked else "approve"
        body = {"revision": review.revision, "decision": decision}
        path = f"{BOUND}/{review.item.id}/respond"
        headers = mutation(browser)

        accepted = await browser.post(path, json=body, headers=headers)
        repeated = await browser.post(path, json=body, headers=headers)
        async with case.database.read_transaction() as reader:
            actor = await reader.scalar(select(approval_request.c.approver))
            tokens = (await reader.scalars(select(team_token.c.id))).all()

        assert isinstance(active.credential, Credential if linked else BrowserIdentity)
        assert tokens == ([] if token is None else [token.token_id])
        assert actor == {
            "kind": "user",
            "owner": case.owner,
            "token_id": active.credential.token_id,
        }
        assert accepted.status_code == 200, accepted.text
        assert BoundInboxReceipt.model_validate_json(
            accepted.content
        ) == BoundInboxReceipt(
            id=review.item.id,
            decision=decision,
            status="rejected" if linked else "approved",
            node_status="failed" if linked else "succeeded",
            bound_commit_sha=case.world.base,
            observed_head_sha=case.world.base,
        )
        assert repeated.status_code == 409
        assert repeated.json()["error"]["code"] == "API006"
        assert "already been answered" in repeated.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss", ["viewer", "transcripts", "approve", "session", "token"]
)
async def test_recheck_after_body_before_head(
    bound_console: BoundConsole, loss: str
) -> None:
    case = bound_console
    heads = BarrierReader(case.world.provider)
    heads.release.set()
    app = case.application(replace(case.routes, vcs=heads))
    async with case.signed_in(app) as browser:
        if loss == "token":
            await link_session(browser)
        review = await case.open_review(browser)
        headers = mutation(browser)
        path = f"{BOUND}/{review.item.id}/respond"

        async def body() -> AsyncIterator[bytes]:
            if loss == "session":
                await browser.delete(LOGOUT, headers=headers)
            else:
                async with case.database.transaction() as writer:
                    if loss == "token":
                        await writer.execute(
                            update(team_token).values(revoked_at=case.clock.now())
                        )
                    else:
                        await writer.execute(
                            update(team_membership).values({loss: False})
                        )
            yield json.dumps(
                {"revision": review.revision, "decision": "approve"}
            ).encode()

        denied = await browser.post(
            path, content=body(), headers=headers | {"content-type": "application/json"}
        )
        listing = await browser.get(BOUND, headers=SAME_ORIGIN)

        assert denied.status_code == (401 if loss == "session" else 403), denied.text
        assert listing.status_code == (401 if loss in ("session", "token") else 403)
        assert not heads.entered.is_set()
        await assert_pending(case.database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss", ["grant", "account", "logout", "linked", "bearer", "cancel"]
)
async def test_revocation_while_waiting_for_head(
    bound_console: BoundConsole, loss: str
) -> None:
    case = bound_console
    heads = BarrierReader(case.world.provider)
    app = case.application(replace(case.routes, vcs=heads))
    async with case.signed_in(app) as browser, asyncio.timeout(15):
        if loss == "linked":
            await link_session(browser)
        headers = mutation(browser)
        base = BOUND
        if loss == "bearer":
            cli = await issue_cli(browser)
            headers = {"authorization": "Bearer " + cli.token}
            base = PUBLIC
        review = await case.open_review(browser)
        path = f"{base}/{review.item.id}/respond"
        body = {"revision": review.revision, "decision": "approve"}

        submission = asyncio.create_task(browser.post(path, headers=headers, json=body))
        try:
            await heads.entered.wait()
            in_flight = case.database.units_in_flight()
            if loss == "cancel":
                submission.cancel()
            elif loss == "logout":
                await browser.delete(LOGOUT, headers=headers)
            else:
                async with case.database.transaction() as writer:
                    if loss == "grant":
                        await writer.execute(
                            update(team_membership).values(approve=False)
                        )
                    elif loss == "account":
                        scope = case.run.scope
                        await GraphAccounts().set_enabled(
                            writer,
                            scope.namespace_id,
                            scope.graph_id,
                            False,
                            case.clock.now(),
                        )
                    else:
                        await writer.execute(
                            update(team_token).values(revoked_at=case.clock.now())
                        )
        finally:
            heads.release.set()
        if loss == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await submission
        else:
            result = await submission

            assert result.status_code == (401 if loss == "logout" else 403), result.text
        assert in_flight == 0
        await assert_pending(case.database)


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
async def test_replaced_session_cannot_receive_review_data(
    bound_console: BoundConsole, detail: bool
) -> None:
    case = bound_console
    async with case.signed_in(case.application(case.routes)) as browser:
        review = await case.open_review(browser)
        path = f"{BOUND}/{review.item.id}" if detail else BOUND
        key = browser.cookies[SESSION]
        sessions = case.team.console.sessions
        original = sessions.current(key)
        assert original is not None
        replacement = replace(original)
        engine = case.database.reader_engine.sync_engine

        def swap(
            connection: object, cursor: object, statement: str, *args: object
        ) -> None:
            if "FROM approval_request" in statement:
                sessions.sessions[key] = replacement

        event.listen(engine, "after_cursor_execute", swap)
        try:
            response = await browser.get(path, headers=SAME_ORIGIN)
        finally:
            event.remove(engine, "after_cursor_execute", swap)

        assert sessions.current(key) is replacement
        assert response.status_code == 401
        assert review.item.bound_commit_sha not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["lock", "commit", "invalidate"])
async def test_session_loss_under_lock_rolls_back(
    bound_console: BoundConsole, stage: str
) -> None:
    case = bound_console
    async with case.signed_in(case.application(case.routes)) as browser:
        review = await case.open_review(browser)
        key = browser.cookies[SESSION]
        if stage == "invalidate":
            delete_branch(case.world)
        writes: list[str] = []
        engine = case.database.writer_engine.sync_engine

        def expire(
            connection: object, cursor: object, statement: str, *args: object
        ) -> None:
            if statement.lstrip().startswith("UPDATE approval_request "):
                writes.append(statement)
            trigger = (
                "FROM graph_account_revision"
                if stage == "lock"
                else "UPDATE approval_request "
            )
            if trigger in statement:
                case.team.console.sessions.sessions.pop(key, None)

        event.listen(engine, "after_cursor_execute", expire)
        try:
            denied = await browser.post(
                f"{BOUND}/{review.item.id}/respond",
                headers=mutation(browser),
                json={"revision": review.revision, "decision": "approve"},
            )
        finally:
            event.remove(engine, "after_cursor_execute", expire)

        assert case.team.console.sessions.current(key) is None
        assert bool(writes) == (stage != "lock")
        assert denied.status_code in (401, 403), denied.text
        await assert_pending(case.database)


class TimeoutReader:
    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        raise TimeoutError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["expired", "moved", "missing", "unavailable", "timeout"]
)
async def test_stale_and_unavailable_heads(
    bound_console: BoundConsole, outcome: str
) -> None:
    case = bound_console
    routes = (
        replace(case.routes, vcs=TimeoutReader())
        if outcome == "timeout"
        else case.routes
    )
    async with case.signed_in(case.application(routes)) as browser:
        review = await case.open_review(
            browser, repo=GONE_REPO if outcome == "unavailable" else REPO
        )
        path = f"{BOUND}/{review.item.id}"
        moved = None
        if outcome == "expired":
            assert review.item.deadline is not None
            case.clock.moment = review.item.deadline
        elif outcome == "moved":
            moved = push_new_commit(case.world, "new candidate")
        elif outcome == "missing":
            delete_branch(case.world)

        response = await browser.post(
            path + "/respond",
            headers=mutation(browser),
            json={"revision": review.revision, "decision": "approve"},
        )
        detail = await browser.get(path, headers=SAME_ORIGIN)
        listing = await browser.get(BOUND + "?status=all", headers=SAME_ORIGIN)

        item = BoundInboxReview.model_validate_json(detail.content).item
        assert BoundInboxPage.model_validate_json(listing.content).items == (item,)
        assert (
            response.headers["cache-control"]
            == detail.headers["cache-control"]
            == "no-store"
        )
        if outcome in ("unavailable", "timeout"):
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "API011"
            assert item.status == "pending"
            await assert_pending(case.database)
        else:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "API006"
            if outcome == "expired":
                assert item.status == "expired"
            else:
                assert item.status == "invalidated"
                assert item.observed_head_sha == moved
                assert item.error is not None
                assert item.error.reason == (
                    "candidate_moved" if moved else "vcs_ref_missing"
                )
                assert item.error.error_class.value == (
                    "candidate_moved" if moved else "artifact_invalid"
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["reader", "context"])
async def test_bearer_cannot_answer_without_head_verification(
    bound_console: BoundConsole, missing: str
) -> None:
    case = bound_console
    routes = (
        replace(case.routes, vcs=None)
        if missing == "reader"
        else replace(case.routes, vcs_context=None)
    )
    async with case.signed_in(case.application(routes)) as browser:
        cli = await issue_cli(browser)
        review = await case.open_review(browser)

        response = await browser.post(
            f"{PUBLIC}/{review.item.id}/respond",
            headers={"authorization": "Bearer " + cli.token},
            json={"decision": "approve", "revision": review.revision},
        )

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "API011"
        await assert_pending(case.database)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["ref", "observation", "error", "context", "gates"])
async def test_invalid_pending_evidence_prevents_a_decision(
    bound_console: BoundConsole, change: str
) -> None:
    case = bound_console
    async with case.signed_in(case.application(case.routes)) as browser:
        review = await case.open_review(browser)
        async with case.database.transaction() as writer:
            if change == "ref":
                document = parse_json_object(
                    await writer.scalar(select(wait.c.observation))
                )
                child(document, "current", "ref").pop("repo")
                await writer.execute(update(wait).values(observation=document))
            elif change == "observation":
                await writer.execute(update(wait).values(observation=None))
            elif change == "error":
                await writer.execute(
                    update(approval_request).values(
                        evaluation_error={
                            "error_class": "artifact_invalid",
                            "reason": "vcs_ref_missing",
                        }
                    )
                )
            elif change == "context":
                await writer.execute(
                    update(approval_request).values(context_artifact_version_id=None)
                )
            else:
                await writer.execute(
                    update(approval_request).values(bound_digests=None)
                )
        detail = f"{BOUND}/{review.item.id}"

        read = await browser.get(detail, headers=SAME_ORIGIN)
        decision = await browser.post(
            detail + "/respond",
            headers=mutation(browser),
            json={"decision": "approve", "revision": review.revision},
        )

        assert read.status_code == (422 if change == "ref" else 409)
        assert decision.status_code == read.status_code
        await assert_pending(case.database)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["branch", "checks", "context"])
async def test_evidence_drift_while_reading_git_blocks_decision(
    bound_console: BoundConsole, change: str
) -> None:
    case = bound_console
    heads = BarrierReader(case.world.provider)
    app = case.application(replace(case.routes, vcs=heads))
    async with case.signed_in(app) as browser, asyncio.timeout(15):
        review = await case.open_review(browser)
        path = f"{BOUND}/{review.item.id}/respond"
        body = {"revision": review.revision, "decision": "approve"}

        task = asyncio.create_task(
            browser.post(path, headers=mutation(browser), json=body)
        )
        try:
            await heads.entered.wait()
            in_flight = case.database.units_in_flight()
            async with case.database.transaction() as writer:
                document = parse_json_object(
                    await writer.scalar(select(wait.c.observation))
                )
                if change == "branch":
                    child(document, "current", "ref")["branch"] = "other"
                elif change == "checks":
                    checks: JsonObject = {"checks": "d" * 64}
                    document["gate_digests"] = checks
                    child(document, "current")["gate_digests"] = checks
                    await writer.execute(
                        update(approval_request).values(bound_digests=checks)
                    )
                else:
                    await writer.execute(
                        update(node_instance).values(consumed_versions={})
                    )
                await writer.execute(update(wait).values(observation=document))
        finally:
            heads.release.set()
        response = await task

        assert in_flight == 0
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "API006"
        await assert_pending(case.database)
