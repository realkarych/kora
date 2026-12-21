from dataclasses import dataclass

import pytest
from sqlalchemy import event, insert
from sqlalchemy.engine import Connection

from kora.db.artifact_reads import (
    METADATA_JSON_MAX_BYTES,
    PREVIEW_MAX_BYTES,
    ArtifactReadRefused,
    ArtifactReadTooLarge,
    artifact_run_scope,
    read_artifact_detail,
    read_artifact_lineage_page,
    read_artifact_page,
    run_artifact_scope,
)
from kora.db.connection import Database, Dialect
from kora.db.tables import artifact_lineage, artifact_version
from kora.db.types import JsonValue
from tests.db.seed import DIGEST, Seeder

OTHER_DIGEST = "1" * 64
CONTRACT_DIGEST = "2" * 64


@dataclass(frozen=True, slots=True)
class ArtifactFixture:
    namespace_id: str
    run_id: str
    node_id: str
    attempt_id: str


async def _seed_run(database: Database, namespace_name: str) -> ArtifactFixture:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace_id = await seed.namespace(namespace_name)
        graph_id = await seed.graph(namespace_id)
        version_id = await seed.graph_version(graph_id)
        run_id = await seed.run(namespace_id, graph_id, version_id)
        node_id = await seed.node(run_id, "step")
        attempt_id = await seed.attempt(node_id)
        return ArtifactFixture(
            namespace_id=namespace_id,
            run_id=run_id,
            node_id=node_id,
            attempt_id=attempt_id,
        )


async def _insert_artifact(
    database: Database,
    fixture: ArtifactFixture,
    *,
    output_name: str = "report",
    type_name: str = "Report",
    status: str = "published",
    payload_state: str = "present",
    size: int = 42,
    validation_result: JsonValue = None,
    digest_selection: JsonValue = None,
    inline: JsonValue = None,
    derived_payload: JsonValue = None,
    storage_ref: str | None = "blob://bucket/key",
    worker_id: str | None = "worker-1",
    image_digest: str | None = "sha256:" + DIGEST,
    attempt_id: str | None = None,
) -> str:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        artifact_id = seed.new_id()
        await writer.execute(
            insert(artifact_version).values(
                id=artifact_id,
                run_id=fixture.run_id,
                node_instance_id=fixture.node_id,
                attempt_id=fixture.attempt_id if attempt_id is None else attempt_id,
                output_name=output_name,
                type_name=type_name,
                contract_digest=CONTRACT_DIGEST,
                validation_result={"valid": True}
                if validation_result is None
                else validation_result,
                digest_selection={"mode": "full"}
                if digest_selection is None
                else digest_selection,
                derived_payload=derived_payload,
                cel_projection=None,
                cel_projection_set=None,
                digest=DIGEST,
                storage_ref=storage_ref,
                size=size,
                inline=inline,
                payload_digest=OTHER_DIGEST,
                status=status,
                payload_state=payload_state,
                worker_id=worker_id,
                image_digest=image_digest,
                **seed.stamps(),
            )
        )
        return artifact_id


async def _insert_lineage(
    database: Database,
    artifact_version_id: str,
    input_name: str,
    consumed_artifact_version_id: str,
    relation: str = "direct",
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(artifact_lineage).values(
                artifact_version_id=artifact_version_id,
                input_name=input_name,
                consumed_artifact_version_id=consumed_artifact_version_id,
                relation=relation,
                **seed.stamps(),
            )
        )


@pytest.mark.asyncio
async def test_run_artifact_scope_enforces_namespace(database: Database) -> None:
    primary = await _seed_run(database, "primary")
    other = await _seed_run(database, "other")

    async with database.read_transaction() as connection:
        allowed = await run_artifact_scope(
            connection, primary.namespace_id, primary.run_id
        )
        cross = await run_artifact_scope(connection, primary.namespace_id, other.run_id)
        missing = await run_artifact_scope(connection, primary.namespace_id, "0" * 26)

    assert allowed is True
    assert cross is False
    assert missing is False


@pytest.mark.asyncio
async def test_read_artifact_page_filters_published_and_paginates(
    database: Database,
) -> None:
    primary = await _seed_run(database, "primary")
    other = await _seed_run(database, "other")
    first = await _insert_artifact(database, primary, output_name="a")
    await _insert_artifact(database, primary, output_name="draft", status="pending")
    await _insert_artifact(database, primary, output_name="failed", status="failed")
    second = await _insert_artifact(database, primary, output_name="b")
    third = await _insert_artifact(database, primary, output_name="c")
    await _insert_artifact(database, other, output_name="foreign")
    published = sorted([first, second, third])

    async with database.read_transaction() as connection:
        page_one = await read_artifact_page(
            connection, primary.namespace_id, primary.run_id, limit=2
        )
        page_two = await read_artifact_page(
            connection,
            primary.namespace_id,
            primary.run_id,
            after_id=page_one[1].id,
            limit=2,
        )
        foreign = await read_artifact_page(
            connection, primary.namespace_id, other.run_id, limit=10
        )

    assert [item.id for item in page_one] == published
    assert all(item.node_path == "step" for item in page_one)
    assert [item.id for item in page_two] == [published[2]]
    assert foreign == ()


@pytest.mark.asyncio
async def test_read_artifact_page_rejects_invalid_limit(database: Database) -> None:
    primary = await _seed_run(database, "primary")

    async with database.read_transaction() as connection:
        with pytest.raises(ValueError, match="invalid artifact page limit"):
            await read_artifact_page(
                connection, primary.namespace_id, primary.run_id, limit=0
            )
        with pytest.raises(ValueError, match="invalid artifact page limit"):
            await read_artifact_page(
                connection, primary.namespace_id, primary.run_id, limit=101
            )


@pytest.mark.asyncio
async def test_read_artifact_detail_preview_precedence_and_redaction(
    database: Database,
) -> None:
    primary = await _seed_run(database, "primary")
    other = await _seed_run(database, "other")
    both_id = await _insert_artifact(
        database,
        primary,
        inline={"source": "inline"},
        derived_payload={"source": "derived"},
    )
    derived_id = await _insert_artifact(
        database,
        primary,
        inline=None,
        derived_payload={"source": "derived"},
    )
    empty_id = await _insert_artifact(
        database, primary, inline=None, derived_payload=None
    )
    unpublished_id = await _insert_artifact(
        database, primary, status="pending", inline={"secret": True}
    )
    foreign_id = await _insert_artifact(database, other, inline={"foreign": True})

    async with database.read_transaction() as connection:
        both = await read_artifact_detail(
            connection, primary.namespace_id, both_id, include_preview=True
        )
        redacted = await read_artifact_detail(
            connection, primary.namespace_id, both_id, include_preview=False
        )
        derived = await read_artifact_detail(
            connection, primary.namespace_id, derived_id, include_preview=True
        )
        empty = await read_artifact_detail(
            connection, primary.namespace_id, empty_id, include_preview=True
        )
        unpublished = await read_artifact_detail(
            connection, primary.namespace_id, unpublished_id, include_preview=True
        )
        foreign = await read_artifact_detail(
            connection, primary.namespace_id, foreign_id, include_preview=True
        )

    assert both is not None
    assert both.summary.node_path == "step"
    assert both.preview_source == "inline"
    assert both.preview == {"source": "inline"}
    assert both.preview_truncated is False
    assert both.preview_redacted is False
    assert redacted is not None
    assert redacted.preview_source is None
    assert redacted.preview is None
    assert redacted.preview_truncated is False
    assert redacted.preview_redacted is True
    assert derived is not None
    assert derived.preview_source == "derived_payload"
    assert derived.preview == {"source": "derived"}
    assert empty is not None
    assert empty.preview_source is None
    assert empty.preview is None
    assert empty.preview_truncated is False
    assert empty.preview_redacted is False
    assert unpublished is None
    assert foreign is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["expiring", "expired", "missing"])
async def test_unavailable_payload_keeps_metadata_without_previews(
    database: Database, state: str
) -> None:
    primary = await _seed_run(database, "primary")
    identifier = await _insert_artifact(
        database,
        primary,
        payload_state=state,
        inline={"text": "private"},
        derived_payload={"fallback": "private"},
    )

    async with database.read_transaction() as reader:
        detail = await read_artifact_detail(
            reader, primary.namespace_id, identifier, include_preview=True
        )

    assert detail is not None
    assert detail.summary.payload_state == state
    assert detail.preview is None
    assert detail.preview_source is None
    assert detail.preview_truncated is False
    assert detail.preview_redacted is False


@pytest.mark.asyncio
async def test_read_artifact_detail_bounds_preview_and_metadata(
    database: Database,
) -> None:
    primary = await _seed_run(database, "primary")
    large_preview_id = await _insert_artifact(
        database,
        primary,
        inline={"text": "a" * (PREVIEW_MAX_BYTES + 100)},
    )
    large_derived_id = await _insert_artifact(
        database,
        primary,
        inline=None,
        derived_payload={"text": "d" * (PREVIEW_MAX_BYTES + 100)},
    )
    huge_preview_id = await _insert_artifact(
        database,
        primary,
        inline={"text": "b" * (PREVIEW_MAX_BYTES * 8)},
    )
    large_meta_id = await _insert_artifact(
        database,
        primary,
        validation_result={"errors": ["e" * (METADATA_JSON_MAX_BYTES + 10)]},
    )
    invalid_nested: JsonValue = "x"
    for _ in range(40):
        invalid_nested = [invalid_nested]
    deep_preview_id = await _insert_artifact(database, primary, inline=invalid_nested)
    deep_meta_id = await _insert_artifact(
        database, primary, digest_selection=invalid_nested
    )

    async with database.read_transaction() as connection:
        large_preview = await read_artifact_detail(
            connection, primary.namespace_id, large_preview_id, include_preview=True
        )
        large_derived = await read_artifact_detail(
            connection, primary.namespace_id, large_derived_id, include_preview=True
        )
        huge_preview = await read_artifact_detail(
            connection, primary.namespace_id, huge_preview_id, include_preview=True
        )
        deep_preview = await read_artifact_detail(
            connection, primary.namespace_id, deep_preview_id, include_preview=True
        )
        redacted_huge = await read_artifact_detail(
            connection, primary.namespace_id, huge_preview_id, include_preview=False
        )
        with pytest.raises(ArtifactReadTooLarge):
            await read_artifact_detail(
                connection, primary.namespace_id, large_meta_id, include_preview=True
            )
        with pytest.raises(ArtifactReadRefused):
            await read_artifact_detail(
                connection, primary.namespace_id, deep_meta_id, include_preview=True
            )

    assert large_preview is not None
    assert large_preview.preview_source == "inline"
    assert large_preview.preview is None
    assert large_preview.preview_truncated is True
    assert large_derived is not None
    assert large_derived.preview_source == "derived_payload"
    assert large_derived.preview is None
    assert large_derived.preview_truncated is True
    assert huge_preview is not None
    assert huge_preview.preview_source == "inline"
    assert huge_preview.preview is None
    assert huge_preview.preview_truncated is True
    assert deep_preview is not None
    assert deep_preview.preview_source == "inline"
    assert deep_preview.preview is None
    assert deep_preview.preview_truncated is True
    assert redacted_huge is not None
    assert redacted_huge.preview_redacted is True
    assert redacted_huge.preview_truncated is False


@pytest.mark.asyncio
async def test_read_artifact_lineage_traversal_pagination_and_isolation(
    database: Database,
) -> None:
    primary = await _seed_run(database, "primary")
    other = await _seed_run(database, "other")
    up_one = await _insert_artifact(database, primary, output_name="up1")
    up_two = await _insert_artifact(database, primary, output_name="up2")
    up_draft = await _insert_artifact(
        database, primary, output_name="up_draft", status="pending"
    )
    up_foreign = await _insert_artifact(database, other, output_name="up_foreign")
    anchor = await _insert_artifact(database, primary, output_name="anchor")
    down_one = await _insert_artifact(database, primary, output_name="down1")
    down_two = await _insert_artifact(database, primary, output_name="down2")
    down_foreign = await _insert_artifact(database, other, output_name="down_foreign")
    await _insert_lineage(database, anchor, "beta", up_one, relation="direct")
    await _insert_lineage(database, anchor, "alpha", up_two, relation="derived")
    await _insert_lineage(database, anchor, "alpha", up_one, relation="direct")
    await _insert_lineage(database, anchor, "draft", up_draft, relation="direct")
    await _insert_lineage(database, anchor, "foreign", up_foreign, relation="direct")
    await _insert_lineage(database, down_one, "src", anchor, relation="direct")
    await _insert_lineage(database, down_two, "src", anchor, relation="direct")
    await _insert_lineage(database, down_foreign, "src", anchor, relation="direct")

    async with database.read_transaction() as connection:
        upstream_page_one = await read_artifact_lineage_page(
            connection, primary.namespace_id, anchor, "upstream", limit=2
        )
        assert upstream_page_one is not None
        upstream_page_two = await read_artifact_lineage_page(
            connection,
            primary.namespace_id,
            anchor,
            "upstream",
            after_input_name=upstream_page_one[1].input_name,
            after_peer_id=upstream_page_one[1].consumed_artifact_version_id,
            limit=2,
        )
        downstream_page_one = await read_artifact_lineage_page(
            connection, primary.namespace_id, anchor, "downstream", limit=1
        )
        assert downstream_page_one is not None
        downstream_page_two = await read_artifact_lineage_page(
            connection,
            primary.namespace_id,
            anchor,
            "downstream",
            after_input_name=downstream_page_one[0].input_name,
            after_peer_id=downstream_page_one[0].artifact_version_id,
            limit=1,
        )
        foreign_anchor = await read_artifact_lineage_page(
            connection, other.namespace_id, anchor, "upstream", limit=10
        )
        unpublished_anchor = await read_artifact_lineage_page(
            connection, primary.namespace_id, up_draft, "downstream", limit=10
        )
        anchor_scope = await artifact_run_scope(
            connection, primary.namespace_id, anchor
        )
        foreign_scope = await artifact_run_scope(connection, other.namespace_id, anchor)
        unpublished_scope = await artifact_run_scope(
            connection, primary.namespace_id, up_draft
        )

    assert upstream_page_two is not None
    assert downstream_page_two is not None
    expected_alpha = sorted([up_one, up_two])
    expected_down = sorted([down_one, down_two])
    assert [
        (edge.input_name, edge.consumed_artifact_version_id, edge.artifact.id)
        for edge in upstream_page_one
    ] == [
        ("alpha", expected_alpha[0], expected_alpha[0]),
        ("alpha", expected_alpha[1], expected_alpha[1]),
        ("beta", up_one, up_one),
    ]
    assert [
        (edge.input_name, edge.consumed_artifact_version_id)
        for edge in upstream_page_two
    ] == [("beta", up_one)]
    assert [edge.artifact_version_id for edge in downstream_page_one] == expected_down
    assert all(edge.artifact.node_path == "step" for edge in downstream_page_one)
    assert [edge.artifact_version_id for edge in downstream_page_two] == [
        expected_down[1]
    ]
    assert all(
        edge.artifact.id == edge.artifact_version_id for edge in downstream_page_one
    )
    assert foreign_anchor is None
    assert unpublished_anchor is None
    assert anchor_scope == primary.run_id
    assert foreign_scope is None
    assert unpublished_scope is None


@pytest.mark.asyncio
async def test_read_artifact_lineage_rejects_invalid_cursor_pair(
    database: Database,
) -> None:
    primary = await _seed_run(database, "primary")
    anchor = await _insert_artifact(database, primary)

    async with database.read_transaction() as connection:
        with pytest.raises(ValueError, match="invalid lineage cursor pair"):
            await read_artifact_lineage_page(
                connection,
                primary.namespace_id,
                anchor,
                "upstream",
                after_input_name="only-name",
            )
        with pytest.raises(ValueError, match="invalid lineage cursor value"):
            await read_artifact_lineage_page(
                connection,
                primary.namespace_id,
                anchor,
                "upstream",
                after_input_name="bad\x00name",
                after_peer_id=anchor,
            )
        with pytest.raises(ValueError, match="invalid artifact identifier"):
            await artifact_run_scope(connection, primary.namespace_id, "bad\x00id")


@pytest.mark.asyncio
async def test_preview_sizes_cte_executes_on_live_dialect(
    database: Database,
) -> None:
    primary = await _seed_run(database, "cte-ns")
    inline_id = await _insert_artifact(
        database,
        primary,
        inline={"message": "hello-cte"},
        derived_payload={"ignored": True},
    )
    derived_id = await _insert_artifact(
        database,
        primary,
        inline=None,
        derived_payload={"fallback": "ok"},
    )
    captured: list[str] = []

    def record_sql(
        conn: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        del conn, cursor, parameters, context, executemany
        captured.append(statement)

    engine = database.reader_engine.sync_engine
    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        async with database.read_transaction() as connection:
            inline_detail = await read_artifact_detail(
                connection, primary.namespace_id, inline_id, include_preview=True
            )
            derived_detail = await read_artifact_detail(
                connection, primary.namespace_id, derived_id, include_preview=True
            )
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)

    assert inline_detail is not None
    assert inline_detail.preview_source == "inline"
    assert inline_detail.preview == {"message": "hello-cte"}
    assert inline_detail.preview_truncated is False
    assert derived_detail is not None
    assert derived_detail.preview_source == "derived_payload"
    assert derived_detail.preview == {"fallback": "ok"}
    assert derived_detail.preview_truncated is False
    preview_queries = [
        sql for sql in captured if "WITH artifact_preview_sizes AS MATERIALIZED" in sql
    ]
    assert len(preview_queries) == 2
    if database.dialect is Dialect.POSTGRESQL:
        assert all("OCTET_LENGTH(CAST(" in sql.upper() for sql in preview_queries)
        assert all("AS TEXT)" in sql.upper() for sql in preview_queries)
