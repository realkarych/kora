import pytest

from kora.db.connection import Database
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.engine.cancellation import CancellationOutcome
from kora.engine.start_replay import ReplayOutcome, replay_manual_start
from kora.protocols.authentication import NamespaceGrant, Principal
from tests.engine.cancellation_support import pending_cancellation
from tests.engine.start_support import KEY, replay_scenario
from tests.plugins.authentication.team import membership, team_user
from tests.protocols.test_authentication_models import document


@pytest.mark.parametrize(
    ("approve", "platform"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_personal_namespace_access_keeps_content_separate(
    approve: bool, platform: bool
) -> None:
    principal = Principal.model_validate(
        document()
        | {
            "approve": approve,
            "platform": platform,
            "namespaces": (
                NamespaceGrant(namespace_id="one", transcripts=False),
                NamespaceGrant(namespace_id="two", transcripts=True),
            ),
        }
    )

    access = {
        operation: authorized_namespace_ids(principal, operation)
        for operation in NamespaceOperation
    }

    assert access == {
        NamespaceOperation.READ: ("one", "two"),
        NamespaceOperation.RESULT: ("two",),
        NamespaceOperation.START: ("one", "two"),
        NamespaceOperation.MANAGE_RUNS: ("one", "two"),
        NamespaceOperation.PUBLISH: ("one", "two"),
        NamespaceOperation.APPROVE: ("one", "two") if approve else (),
        NamespaceOperation.ADMIN: (),
    }


def test_a_worker_grant_cannot_authorize_user_operations() -> None:
    worker = Principal.model_validate(document("service"))

    access = [authorized_namespace_ids(worker, op) for op in NamespaceOperation]

    assert not any(access)


def test_team_roles_combine_only_within_their_namespace() -> None:
    principal = team_user(
        Principal.model_validate(document()),
        membership("viewer", viewer=True),
        membership("operator", operator=True, transcripts=True),
        membership("editor", editor=True),
        membership("admin", admin=True),
        membership("approver", approve=True),
        membership("both", viewer=True, operator=True, transcripts=True),
        membership("neither"),
    )

    access = {
        operation: authorized_namespace_ids(principal, operation)
        for operation in NamespaceOperation
    }
    individual = {
        operation: tuple(
            grant.namespace_id
            for grant in principal.team_grants
            if permits(principal, grant.namespace_id, operation)
        )
        for operation in NamespaceOperation
    }

    assert (
        individual
        == access
        == {
            NamespaceOperation.READ: ("viewer", "both"),
            NamespaceOperation.RESULT: ("both",),
            NamespaceOperation.START: ("operator", "both"),
            NamespaceOperation.MANAGE_RUNS: ("operator", "both"),
            NamespaceOperation.PUBLISH: ("editor",),
            NamespaceOperation.ADMIN: ("admin",),
            NamespaceOperation.APPROVE: ("approver",),
        }
    )


@pytest.mark.asyncio
async def test_only_operator_may_cancel_a_pending_run(database: Database) -> None:
    case = await pending_cancellation(database)
    viewer = team_user(case.principal, membership(case.namespace_id, viewer=True))
    operator = team_user(case.principal, membership(case.namespace_id, operator=True))
    before = await case.snapshot()

    denied = await case.apply(viewer)
    unchanged = await case.snapshot()
    cancelled = await case.apply(operator)

    assert denied.outcome is CancellationOutcome.REFUSED
    assert before == unchanged
    assert cancelled.outcome is CancellationOutcome.APPLIED


@pytest.mark.asyncio
async def test_engine_requires_operator_to_read_a_start_receipt(
    database: Database,
) -> None:
    case = await replay_scenario(database)
    editor = team_user(
        case.principal, membership(case.identity.namespace_id, editor=True)
    )

    async with database.read_transaction() as connection:
        result = await replay_manual_start(connection, editor, case.identity, KEY)

    assert result.outcome is ReplayOutcome.REFUSED
    assert result.response is None
