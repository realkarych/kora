from typing import cast

from sqlalchemy import LargeBinary, case, func, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.run_failure_summary import ENCODINGS, encoding_code
from kora.db.tables import namespace
from kora.db.types import SQLITE
from kora.ir.agent_secrets import NamespaceSecretPolicy


class InvalidNamespacePolicy(ValueError):
    pass


class InvalidNamespaceName(ValueError):
    pass


async def granted_namespace_names(
    connection: AsyncConnection, granted: tuple[str, ...], limit: int
) -> dict[str, str]:
    name = namespace.c.name
    if connection.dialect.name == SQLITE:
        fits = (func.typeof(name) == "text") & (func.octet_length(name) <= 128)
        raw = case((fits, sql_cast(name, LargeBinary())))
    else:
        raw = func.pg_catalog.convert_to(name, "UTF8", type_=LargeBinary())
    order = {key: index for index, key in enumerate(granted)}
    statement = (
        select(namespace.c.id, raw, encoding_code(connection))
        .where(namespace.c.id.in_(granted))
        .order_by(case(order, value=namespace.c.id))
        .limit(limit)
    )
    names: dict[str, str] = {}
    for key, encoded, encoding in await connection.execute(statement):
        if type(encoded) is not bytes or not 1 <= encoding <= len(ENCODINGS):
            raise InvalidNamespaceName()
        try:
            names[str(key)] = encoded.decode(ENCODINGS[encoding - 1])
        except UnicodeError:
            raise InvalidNamespaceName() from None
    return names


async def granted_namespace_id(
    connection: AsyncConnection, name: str, granted: tuple[str, ...]
) -> str | None:
    if not granted:
        return None
    found = await connection.scalar(
        select(namespace.c.id).where(
            namespace.c.name == name, namespace.c.id.in_(granted)
        )
    )
    return None if found is None else str(found)


def _flag(policy: dict[object, object], name: str) -> bool:
    value = policy.get(name, False)
    if type(value) is not bool:
        raise InvalidNamespacePolicy()
    return value


async def read_namespace_secret_policy(
    connection: AsyncConnection, namespace_id: str
) -> NamespaceSecretPolicy:
    policy: object = await connection.scalar(
        select(namespace.c.policy).where(namespace.c.id == namespace_id)
    )
    if type(policy) is not dict:
        raise InvalidNamespacePolicy()
    fields = cast("dict[object, object]", policy)
    return NamespaceSecretPolicy(
        allow_unenforced_agent_secrets=_flag(fields, "allow_unenforced_agent_secrets"),
        require_network_enforcement=_flag(fields, "require_network_enforcement"),
    )
