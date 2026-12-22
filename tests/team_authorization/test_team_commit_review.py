import json
from dataclasses import replace

import pytest
from httpx import Response
from sqlalchemy import insert, select, update

from kora.db.tables import approval_request, event, node_instance, team_membership, wait
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import JsonObject
from kora.models.inbox import BoundInboxPage, BoundInboxReview
from kora.standalone.team_server import (
    TEAM_NAMESPACE_ENV,
    TEAM_REVIEW_REPOSITORIES_ENV,
    TeamServerConfigError,
    read_team_server_settings,
)
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import (
    BOUND,
    MARKER,
    PUBLIC,
    bound_console,
    issue_cli,
)
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.cli.process import kora
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_bound_approval import (
    GATE_DIGEST_A,
    GATE_DIGEST_B,
    delete_branch,
    push_new_commit,
)
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import REPO, git
from tests.support.parity import schema_operations, uncovered_operations
from tests.team_authorization.commit_review import (
    ReviewInstallation,
    review_installation,
)
from tests.team_authorization.test_bound_inbox_session import review_state
from tests.team_authorization.test_git_release import tools
from tests.team_authorization.test_team_browser import SCHEMA, mutation
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_parity import (
    CLASSIFIED_TEAM_OPERATIONS,
    EXPECTED_STATIC_PARITY_GAPS,
    SOURCE_ROOT,
    TEAM_ADMIN_OPERATIONS,
)

__all__ = [
    "api_capture",
    "bound_console",
    "client",
    "review_installation",
    "signer",
    "storage_dir",
]


def assert_stock_team_parity(response: Response, *, enabled: bool) -> None:
    expected = CLASSIFIED_TEAM_OPERATIONS | TEAM_ADMIN_OPERATIONS
    if enabled:
        expected |= {
            ("GET", "/api/v1/namespaces/{}/inbox/bound"),
            ("GET", "/api/v1/namespaces/{}/inbox/bound/{}"),
            ("POST", "/api/v1/namespaces/{}/inbox/bound/{}/respond"),
        }
    assert response.status_code == 200
    paths = child(response.json(), "paths")
    assert schema_operations(paths) == expected
    assert uncovered_operations(paths, SOURCE_ROOT) == EXPECTED_STATIC_PARITY_GAPS


@pytest.mark.asyncio
async def test_stock_review_approval_and_restart(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser(enabled=False) as browser:
        default_token = await issue_cli(browser)
        default_schema = await browser.get(
            SCHEMA, headers={"authorization": "Bearer " + default_token.token}
        )
        disabled = await browser.get("/console/session")
        hidden = await browser.get(path, headers=SAME_ORIGIN)
        unbound = await browser.get(BOUND.removesuffix("/bound"), headers=SAME_ORIGIN)
    async with installation.browser() as browser:
        token = await issue_cli(browser)
        headers = {"authorization": "Bearer " + token.token}
        review_schema = await browser.get(SCHEMA, headers=headers)
        page = await browser.get("/console/session")
        listing = await browser.get(BOUND, headers=SAME_ORIGIN)
        detail = await browser.get(path, headers=SAME_ORIGIN)
        review = BoundInboxReview.model_validate_json(detail.content)
        body = {
            "revision": review.revision,
            "decision": "approve",
            "comments": "verified",
        }

        accepted = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
    async with installation.browser() as browser:
        public = f"{PUBLIC}/{opened.approval_id}"
        repeated = await browser.post(public + "/respond", headers=headers, json=body)
        saved = await browser.get(public, headers=headers)
    async with case.database.read_transaction() as reader:
        row = (await reader.execute(select(approval_request))).one()

    assert_stock_team_parity(default_schema, enabled=False)
    assert_stock_team_parity(review_schema, enabled=True)
    assert MARKER not in disabled.text
    assert hidden.status_code == 404
    assert unbound.json()["items"] == []
    assert page.text.count(MARKER) == 1
    assert BoundInboxPage.model_validate_json(listing.content).items == (review.item,)
    assert review.item.bound_commit_sha == case.world.base
    assert review.item.bound_digests == {
        "checks": GATE_DIGEST_A,
        "tests": GATE_DIGEST_B,
    }
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["observed_head_sha"] == case.world.base
    assert repeated.status_code == 409
    assert repeated.json()["error"]["code"] == "API006"
    assert saved.json()["item"]["status"] == row.status == "approved"
    assert row.approver["owner"] == case.owner
    assert row.response == {"version": 2, **body}


@pytest.mark.asyncio
async def test_stock_clients_reject_commit_without_gates(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    opened = await installation.open_wait(gate_digests={})
    item = opened.approval_id
    async with installation.browser() as browser:
        cli, mcp = await pair(browser)
        common = {
            "KORA_URL": str(browser.base_url).rstrip("/"),
            "KORA_CA_BUNDLE": str(installation.tls.authority),
            "KORA_NAMESPACE": "default",
        }
        env = common | {"KORA_TOKEN": cli.token}
        detail = await browser.get(
            f"{PUBLIC}/{item}", headers={"authorization": "Bearer " + cli.token}
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        async with tools(
            common | {"KORA_MCP_TOKEN": mcp.token}, "operating"
        ) as session:

            async def tool(operation: str, **arguments: str) -> JsonObject:
                result = await session.request(
                    "tools/call",
                    {
                        "name": "kora_" + operation,
                        "arguments": {
                            "namespace": "default",
                            "item": item,
                            **arguments,
                        },
                    },
                )
                return child(result, "result", "structuredContent")

            inspected = await kora(["bound-inbox", item, "--json"], env)
            reviewed = await tool("bound_inbox")
            rejected = await tool(
                "bound_respond", decision="reject", revision=review.revision
            )
            replay = await kora(
                [
                    "bound-respond",
                    item,
                    "--revision",
                    review.revision,
                    "--decision",
                    "approve",
                    "--json",
                ],
                env,
            )

    assert review.item.bound_digests == {}
    assert inspected.code == 0
    assert json.loads(inspected.stdout) == reviewed == detail.json()
    assert rejected == {
        "id": item,
        "decision": "reject",
        "status": "rejected",
        "node_status": "failed",
        "bound_commit_sha": installation.case.world.base,
        "observed_head_sha": installation.case.world.base,
    }
    assert replay.code == 1
    assert json.loads(replay.stdout)["error"]["code"] == "API006"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True], ids=["moved", "deleted"])
async def test_stock_head_change_invalidates_after_review(
    review_installation: ReviewInstallation, missing: bool
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        detail = await browser.get(path, headers=SAME_ORIGIN)
        review = BoundInboxReview.model_validate_json(detail.content)
        if missing:
            git(
                case.world.home,
                f"--git-dir={case.world.remote}",
                "update-ref",
                "refs/heads/other/refs/heads/main",
                case.world.base,
            )
            delete_branch(case.world)
            moved = None
        else:
            moved = push_new_commit(case.world, "replacement candidate")
        body = {"revision": review.revision, "decision": "approve"}

        stale = await browser.post(
            path + "/respond",
            headers=mutation(browser),
            json=body | {"revision": "0" * 64},
        )
        after_stale = await review_state(case.database)
        response = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
    async with installation.browser() as browser:
        replay = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
        saved = await browser.get(path, headers=SAME_ORIGIN)
    async with case.database.read_transaction() as reader:
        request = (await reader.execute(select(approval_request))).one()
        timer = await reader.scalar(select(wait.c.status))
        node = await reader.scalar(select(node_instance.c.status))
        events = (await reader.scalars(select(event.c.kind))).all()

    assert stale.status_code == response.status_code == replay.status_code == 409
    after_stale.assert_pending()
    assert response.json()["error"]["code"] == "API006"
    assert saved.json()["item"]["status"] == request.status == "invalidated"
    assert request.observed_head_sha == moved
    assert request.evaluation_error["reason"] == (
        "vcs_ref_missing" if missing else "candidate_moved"
    )
    assert request.approver is request.response is None
    assert (timer, node) == ("cancelled", "failed")
    assert events.count("approval.invalidated") == 1
    assert "approval.responded" not in events


@pytest.mark.asyncio
async def test_stock_unavailable_and_replaced_repository_can_retry(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    case = installation.case
    world = case.world
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        review = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": review.json()["revision"], "decision": "approve"}
        saved = world.remote.rename(world.root / "offline.git")

        unavailable = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
        git(world.home, "init", "-q", "--bare", str(world.remote))
        replaced = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
        before_recovery = await review_state(case.database)
        world.remote.rename(world.root / "replacement.git")
        saved.rename(world.remote)
        accepted = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )

    assert unavailable.status_code == replaced.status_code == 503
    before_recovery.assert_pending()
    assert (
        unavailable.json()["error"]["code"]
        == replaced.json()["error"]["code"]
        == "API011"
    )
    assert str(world.remote) not in unavailable.text + replaced.text
    assert accepted.status_code == 200
    assert accepted.json()["observed_head_sha"] == world.base


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["unreadable", "invalid_head"])
async def test_stock_git_failure_cannot_invalidate_or_redirect_a_review(
    review_installation: ReviewInstallation, damage: str
) -> None:
    installation = review_installation
    world = installation.case.world
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        review = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": review.json()["revision"], "decision": "approve"}
        if damage == "unreadable":
            git(world.home, "init", "-q", "--bare", str(world.remote) + ".git")
            damaged = world.remote / "HEAD"
            original = damaged.read_bytes()
            damaged.unlink()
        else:
            damaged = world.remote / "refs/heads/main"
            original = damaged.read_bytes()
            damaged.write_text("invalid\n")

        refused = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
        damaged.write_bytes(original)
        before_retry = await review_state(installation.case.database)
        accepted = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )

    assert refused.status_code == 503
    before_retry.assert_pending()
    assert refused.json()["error"]["code"] == "API011"
    assert accepted.status_code == 200
    assert accepted.json()["observed_head_sha"] == world.base


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["reviewer", "graph"])
async def test_stock_revoked_authority_cannot_read_or_decide(
    review_installation: ReviewInstallation, loss: str
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        detail = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": detail.json()["revision"], "decision": "reject"}
        async with case.database.transaction() as writer:
            if loss == "reviewer":
                await writer.execute(update(team_membership).values(approve=False))
            else:
                scope = case.run.scope
                await GraphAccounts().set_enabled(
                    writer, scope.namespace_id, scope.graph_id, False, case.clock.now()
                )

        denied = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
        listing = await browser.get(BOUND, headers=SAME_ORIGIN)
    state = await review_state(case.database)

    assert denied.status_code == listing.status_code == 403
    state.assert_pending()


@pytest.mark.asyncio
async def test_stock_review_is_pinned_even_with_reviewer_grants_in_both_namespaces(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait()
    path = f"{BOUND}/{opened.approval_id}"
    async with case.database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace("other")
        grant = membership(namespace, viewer=True, transcripts=True, approve=True)
        await writer.execute(
            insert(team_membership).values(
                owner_id=case.owner, **grant.model_dump(), **seed.stamps()
            )
        )
    other = replace(
        installation,
        environment=installation.environment | {TEAM_NAMESPACE_ENV: "other"},
    )
    async with installation.browser() as browser:
        detail = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": detail.json()["revision"], "decision": "approve"}
        token = await issue_cli(browser)
    async with other.browser() as browser:
        headers = {"authorization": "Bearer " + token.token}

        allowed = await browser.get(
            PUBLIC.replace("/default/", "/other/"), headers=headers
        )
        listing = await browser.get(PUBLIC, headers=headers)
        review = await browser.get(path, headers=SAME_ORIGIN)
        decision = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
    state = await review_state(case.database)

    assert allowed.status_code == 200
    assert listing.status_code == review.status_code == decision.status_code == 403
    assert opened.approval_id not in listing.text + review.text + decision.text
    state.assert_pending()


@pytest.mark.asyncio
async def test_stock_unknown_repo_and_client_supplied_target_are_refused(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait(repo=str(case.world.remote))
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        detail = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": detail.json()["revision"], "decision": "approve"}

        injected = await browser.post(
            path + "/respond",
            headers=mutation(browser),
            json=body | {"bound_commit_sha": case.world.base, "repo": REPO},
        )
        unavailable = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
    state = await review_state(case.database)

    assert injected.status_code == 422
    assert unavailable.status_code == 503
    state.assert_pending()


@pytest.mark.asyncio
async def test_stock_rejects_invalid_configuration(
    review_installation: ReviewInstallation,
) -> None:
    world = review_installation.case.world
    environment = review_installation.environment | {"KORA_TEAM_HTTPS_ORIGIN": ORIGIN}
    alias = world.root / "alias.git"
    alias.symlink_to(world.remote)
    paths = (
        "repo.git",
        "file://" + str(world.remote),
        "https://private.invalid/repo",
        str(world.seed),
        str(world.root / "missing.git"),
        str(alias),
        str(world.root) + "/../" + world.remote.name,
    )
    invalid = [
        "",
        "[]",
        "{}",
        '{"a":"x","a":' + json.dumps(str(world.remote)) + "}",
        json.dumps({"local": {"path": str(world.remote)}}),
        json.dumps({"https://private.invalid": str(world.remote)}),
        *(json.dumps({REPO: path}) for path in paths),
    ]
    without_oidc = {
        key: value
        for key, value in environment.items()
        if not key.startswith("KORA_TEAM_OIDC_")
    }
    failures: list[str] = []

    with pytest.raises(TeamServerConfigError) as missing:
        read_team_server_settings(without_oidc)
    for raw in invalid:
        with pytest.raises(TeamServerConfigError) as failure:
            read_team_server_settings(environment | {TEAM_REVIEW_REPOSITORIES_ENV: raw})
        failures.append(str(failure.value))

    assert str(missing.value) == "review_requires_oidc"
    assert failures == ["invalid_review_repositories"] * len(invalid)


@pytest.mark.asyncio
async def test_stock_missing_digest_map_cannot_stand_for_no_gates(
    review_installation: ReviewInstallation,
) -> None:
    installation = review_installation
    case = installation.case
    opened = await installation.open_wait(gate_digests={})
    path = f"{BOUND}/{opened.approval_id}"
    async with installation.browser() as browser:
        detail = await browser.get(path, headers=SAME_ORIGIN)
        body = {"revision": detail.json()["revision"], "decision": "approve"}
        async with case.database.transaction() as writer:
            await writer.execute(update(approval_request).values(bound_digests=None))

        denied = await browser.post(
            path + "/respond", headers=mutation(browser), json=body
        )
    state = await review_state(case.database)

    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "API006"
    state.assert_pending()
