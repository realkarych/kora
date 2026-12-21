from dataclasses import dataclass
from enum import Enum

from sqlalchemy import (
    Executable,
    LargeBinary,
    String,
    case,
    column,
    false,
    func,
    literal_column,
    select,
    text,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from kora.db.connection import SNAPSHOT_NATIVE_ERRORS, Database
from kora.db.run_input_locator_v1 import SQLITE_RUN_INPUT_KEY
from kora.db.run_input_parent import (
    SQLITE_MAX_PARENT_ALLOWANCE,
    verify_run_input_parent,
)
from kora.db.tables import run_inputs
from kora.db.types import SQLITE

MIN_OBJECT_BYTES: int = 2
SQLITE_INPUTS = text("main.run_inputs INDEXED BY ix_run_inputs_locator")
SQLITE_PROJECTION = column("cel_projection", LargeBinary())
SQLITE_PARAMS = column("params", LargeBinary())
SQLITE_KEY = column("run_id", String()).collate("BINARY")


@dataclass(frozen=True, slots=True)
class RunInputBinding:
    namespace_id: str
    graph_id: str
    version_id: str
    run_id: str


@dataclass(frozen=True, slots=True)
class RunInputReadLimits:
    parent: int
    projection: int
    params: int


class RunInputField(Enum):
    PROJECTION = "projection"
    PARAMS = "params"


class _RunInputReadRefused(RuntimeError):
    pass


def _fits(
    dialect: str, value: ColumnElement[bytes], allowance: int
) -> ColumnElement[bool]:
    if dialect == SQLITE:
        return case(
            (
                func.typeof(value) == "blob",
                func.length(value).between(MIN_OBJECT_BYTES, allowance),
            ),
            else_=false(),
        )
    return func.pg_catalog.octet_length(value).between(MIN_OBJECT_BYTES, allowance)


def _input_columns(
    dialect: str,
) -> tuple[ColumnElement[bytes], ColumnElement[bytes], ColumnElement[str]]:
    if dialect == SQLITE:
        return SQLITE_PROJECTION, SQLITE_PARAMS, SQLITE_KEY
    columns = run_inputs.c
    return columns.cel_projection, columns.params, columns.run_id


def run_input_value_statement(
    dialect: str,
    run_id: str,
    field: RunInputField,
    limits: RunInputReadLimits,
) -> Executable:
    projection_column, raw_column, key = _input_columns(dialect)
    projection = _fits(dialect, projection_column, limits.projection)
    if field is RunInputField.PROJECTION:
        value = case((projection, projection_column))
    else:
        raw = _fits(dialect, raw_column, limits.params)
        value = case((projection, case((raw, raw_column))))
    statement = select(value).where(key == run_id)
    if dialect == SQLITE:
        return statement.select_from(SQLITE_INPUTS).where(
            literal_column(SQLITE_RUN_INPUT_KEY)
        )
    return statement


def valid_run_input_read(field: RunInputField, limits: RunInputReadLimits) -> bool:
    return type(field) is RunInputField and all(
        type(limit) is int and 0 < limit <= SQLITE_MAX_PARENT_ALLOWANCE
        for limit in (limits.parent, limits.projection, limits.params)
    )


async def acquire_run_input_on_connection(
    connection: AsyncConnection,
    binding: RunInputBinding,
    field: RunInputField,
    limits: RunInputReadLimits,
) -> bytes | None:
    if not valid_run_input_read(field, limits):
        return None
    namespace_id, graph_id, version_id, run_id = (
        binding.namespace_id,
        binding.graph_id,
        binding.version_id,
        binding.run_id,
    )
    limit = limits.projection if field is RunInputField.PROJECTION else limits.params
    admitted = RunInputReadLimits(limits.parent, limits.projection, limits.params)
    if not await verify_run_input_parent(
        connection,
        namespace_id,
        graph_id,
        version_id,
        run_id,
        max_parent_bytes=admitted.parent,
    ):
        return None
    payload: object = await connection.scalar(
        run_input_value_statement(connection.dialect.name, run_id, field, admitted)
    )
    if type(payload) is bytes and MIN_OBJECT_BYTES <= len(payload) <= limit:
        return payload
    return None


async def acquire_run_input(
    database: Database,
    binding: RunInputBinding,
    field: RunInputField,
    limits: RunInputReadLimits,
) -> bytes | None:
    if not valid_run_input_read(field, limits):
        return None
    try:
        async with database.read_snapshot() as connection:
            try:
                payload = await acquire_run_input_on_connection(
                    connection, binding, field, limits
                )
            except (OSError, SQLAlchemyError):
                raise _RunInputReadRefused() from None
    except (_RunInputReadRefused, *SNAPSHOT_NATIVE_ERRORS):
        return None
    return payload


async def read_params_preview(
    connection: AsyncConnection,
    binding: RunInputBinding,
    limits: RunInputReadLimits,
    preview_bytes: int,
) -> bytes | None:
    if not valid_run_input_read(RunInputField.PARAMS, limits) or not (
        MIN_OBJECT_BYTES <= preview_bytes <= limits.params
    ):
        raise ValueError("Invalid input preview bounds.")
    if not await verify_run_input_parent(
        connection,
        binding.namespace_id,
        binding.graph_id,
        binding.version_id,
        binding.run_id,
        max_parent_bytes=limits.parent,
    ):
        raise ValueError("Invalid run input parent.")
    dialect = connection.dialect.name
    projection, params, key = _input_columns(dialect)
    fits = _fits(dialect, params, preview_bytes)
    statement = select(fits, case((fits, params))).where(
        key == binding.run_id,
        _fits(dialect, projection, limits.projection),
        _fits(dialect, params, limits.params),
    )
    if dialect == SQLITE:
        statement = statement.select_from(SQLITE_INPUTS).where(
            literal_column(SQLITE_RUN_INPUT_KEY)
        )
    row = (await connection.execute(statement)).one_or_none()
    if row is None or (row[0] and type(row[1]) is not bytes):
        raise ValueError("Invalid run input storage.")
    return row[1]
