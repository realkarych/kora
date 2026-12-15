from sqlalchemy import Boolean, String, bindparam, literal_column, select, text
from sqlalchemy.sql import Executable

from kora.db.known_run_queries import RunColumns
from kora.db.types import IDENTIFIER_LENGTH


def _siblings(sqlite: bool) -> Executable:
    fields = RunColumns(sqlite)
    namespace = bindparam("ns", type_=String())
    owner = (
        select(fields.key("g.namespace_id") == namespace)
        .select_from(text("graph AS g"))
        .where(literal_column("g.id", String()) == fields.key("r.graph_id"))
        .scalar_subquery()
    )
    source = (
        text("main.run AS r INDEXED BY ix_run_namespace_target")
        if sqlite
        else text("run AS r")
    )
    return (
        select(
            fields.scalar("r.id", IDENTIFIER_LENGTH),
            fields.scalar("r.graph_id", IDENTIFIER_LENGTH),
            fields.scalar("r.graph_version_id", IDENTIFIER_LENGTH),
            fields.scalar("r.status", 9),
            fields.timestamp("r.target_held_since"),
            literal_column("r.target_held_since IS NULL", Boolean()),
            owner,
            fields.version_number(),
        )
        .select_from(source)
        .where(
            literal_column("r.namespace_id", String()) == namespace,
            literal_column("r.id", String()).not_in(
                bindparam("selected", type_=String(), expanding=True)
            ),
        )
        .limit(bindparam("capacity"))
    )


SIBLINGS = {sqlite: _siblings(sqlite) for sqlite in (False, True)}
