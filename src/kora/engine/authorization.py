from collections.abc import Iterator
from enum import Enum, auto

from kora.protocols.authentication import Principal, TeamNamespaceGrant


class NamespaceOperation(Enum):
    READ = auto()
    RESULT = auto()
    START = auto()
    MANAGE_RUNS = auto()
    PUBLISH = auto()
    ADMIN = auto()
    APPROVE = auto()


def _team_permits(grant: TeamNamespaceGrant, operation: NamespaceOperation) -> bool:
    if operation is NamespaceOperation.READ:
        return grant.viewer
    if operation is NamespaceOperation.RESULT:
        return grant.viewer and grant.transcripts
    if operation in (NamespaceOperation.START, NamespaceOperation.MANAGE_RUNS):
        return grant.operator
    if operation is NamespaceOperation.PUBLISH:
        return grant.editor
    if operation is NamespaceOperation.ADMIN:
        return grant.admin
    if operation is NamespaceOperation.APPROVE:
        return grant.approve
    return False


def _namespace_ids(
    principal: Principal, operation: NamespaceOperation
) -> Iterator[str]:
    if principal.kind != "user":
        return
    if principal.team_grants:
        for membership in principal.team_grants:
            if _team_permits(membership, operation):
                yield membership.namespace_id
        return
    ordinary = operation in (
        NamespaceOperation.READ,
        NamespaceOperation.START,
        NamespaceOperation.MANAGE_RUNS,
        NamespaceOperation.PUBLISH,
    )
    for grant in principal.namespaces:
        if (
            ordinary
            or (operation is NamespaceOperation.RESULT and grant.transcripts)
            or (operation is NamespaceOperation.APPROVE and principal.approve)
        ):
            yield grant.namespace_id


def authorized_namespace_ids(
    principal: Principal, operation: NamespaceOperation
) -> tuple[str, ...]:
    return tuple(_namespace_ids(principal, operation))


def permits(
    principal: Principal, namespace_id: str, operation: NamespaceOperation
) -> bool:
    return namespace_id in _namespace_ids(principal, operation)
