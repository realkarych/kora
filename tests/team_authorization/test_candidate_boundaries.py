import json
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_protection import ProtectionRejected, prompt_profile
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
)
from kora.db.tables import graph_version, release_candidate
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.test_oidc import ISSUER, client, signer
from tests.team_authorization.test_candidates import (
    GRAPH,
    SOURCE,
    STAGE,
    Stand,
    document,
    headers,
    stand,
)

__all__ = ["api_capture", "client", "preparer", "signer", "stand"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("editor", (False, False)),
        ("transcripts", (True, False)),
        ("viewer", (True, False)),
        ("restore", (True, True)),
        ("disable", None),
        ("revoke", None),
    ],
)
async def test_status_uses_one_current_snapshot_after_authentication(
    stand: Stand,
    database: Database,
    directory: TeamDirectory,
    change: str,
    expected: tuple[bool, bool] | None,
) -> None:
    await stand.configure(stand.settings)
    async with database.transaction() as writer:
        owner = await directory.owner(writer, ISSUER, "reviewer")
        assert owner is not None
        membership = update(directory.membership).where(
            directory.membership.c.owner_id == owner
        )
        if change == "restore":
            await writer.execute(membership.values(editor=False))

    async def body() -> AsyncGenerator[bytes]:
        async with database.transaction() as writer:
            if change == "disable":
                await writer.execute(
                    update(directory.identity)
                    .where(directory.identity.c.id == owner)
                    .values(enabled=False)
                )
            elif change == "revoke":
                await writer.execute(
                    update(directory.token)
                    .where(directory.token.c.owner_id == owner)
                    .values(revoked_at=stand.clock.now())
                )
            elif change == "restore":
                await writer.execute(membership.values(editor=True))
            else:
                await writer.execute(membership.values({change: False}))
        yield b""

    async with stand.http(stand.settings) as http:
        response = await http.request(
            "GET", STAGE, headers=headers(stand.reviewer), content=body()
        )

    if expected is None:
        assert response.status_code == 403
        assert "candidates" not in response.json()
    else:
        assert response.status_code == 200
        status = response.json()
        assert (status["can_stage"], status["decision_maker"]) == expected


@pytest.mark.asyncio
async def test_expired_session_during_status_read_returns_unauthenticated(
    stand: Stand,
) -> None:
    await stand.configure(stand.settings)
    session = stand.team.console.sessions.start_team(stand.author)
    assert session is not None

    async def body() -> AsyncGenerator[bytes]:
        stand.team.console.sessions.sessions.clear()
        yield b""

    async with stand.http(stand.settings) as http:
        http.cookies.set(SESSION, session[0])
        http.cookies.set(CSRF, session[1].csrf)
        response = await http.request(
            "GET", "/console" + STAGE, headers=SAME_ORIGIN, content=body()
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "API009"


@pytest.mark.asyncio
async def test_post_distinguishes_missing_or_retired_release_from_bad_candidate(
    stand: Stand, database: Database, tmp_path: Path
) -> None:
    await stand.configure(stand.settings)
    editor = headers(stand.editor)
    absent = document(tmp_path, SOURCE.replace(GRAPH, "absent"))
    async with database.transaction() as writer:
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == stand.settings.expected_graph_version[3:])
            .values(status="retired")
        )

    async with stand.http(stand.settings) as http:
        missing = await http.post(
            STAGE.replace(GRAPH, "absent"),
            headers=editor,
            json=absent | {"graph": "absent", "expected_revision": 1},
        )
        retired = await http.post(STAGE, headers=editor, json=stand.candidate)
        invalid = await http.post(STAGE, headers=editor, json={"ir": {}})
        status = await http.get(STAGE, headers=editor)

    assert missing.status_code == retired.status_code == status.status_code == 404
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_candidate_errors_have_bounded_responses_and_roll_back(
    stand: Stand, database: Database
) -> None:
    await stand.configure(stand.settings)
    editor = headers(stand.editor)
    cases = (
        (
            "GET",
            DatabaseSnapshotRejected(DatabaseSnapshotFailure.UNAVAILABLE),
            503,
            "API011",
        ),
        ("GET", TeamAuthorityInvalid(), 403, "API005"),
        ("POST", DatabaseWriterRejected(DatabaseWriterFailure.DEADLINE), 503, "API011"),
    )
    responses: list[tuple[int, str]] = []

    async with stand.http(stand.settings) as http:
        for method, error, _, _ in cases:
            engine = (
                database.reader_engine if method == "GET" else database.writer_engine
            )

            def reject(
                connection: object,
                cursor: object,
                statement: str,
                *args: object,
                failure: Exception = error,
            ) -> None:
                marker = (
                    "INSERT INTO release_candidate"
                    if isinstance(failure, DatabaseWriterRejected)
                    else "FROM graph_protection"
                )
                if marker in statement:
                    raise failure

            sql_event.listen(engine.sync_engine, "after_cursor_execute", reject)
            try:
                response = await http.request(
                    method,
                    STAGE,
                    headers=editor,
                    json=stand.candidate if method == "POST" else None,
                )
            finally:
                sql_event.remove(engine.sync_engine, "after_cursor_execute", reject)
            envelope = response.json()["error"]
            assert envelope["details"] == {}
            responses.append((response.status_code, envelope["code"]))
    async with database.read_snapshot() as reader:
        trials = (await reader.execute(select(release_candidate))).all()

    assert responses == [(status, code) for _, _, status, code in cases]
    assert trials == []
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "team"),
    [("unknown", True), ("pi", False)],
)
async def test_only_supported_team_selections_can_enable_protection(
    stand: Stand, harness: str, team: bool
) -> None:
    selection = replace(stand.services.selection, harness=harness, team_agent=team)
    other = replace(stand, services=replace(stand.services, selection=selection))
    await stand.configure(stand.settings)

    with pytest.raises(ProtectionRejected):
        await other.configure(stand.settings)
    async with other.http(stand.settings) as http:
        status = await http.get(STAGE, headers=headers(stand.editor))
        denied = await http.post(
            STAGE, headers=headers(stand.editor), json=stand.candidate
        )

    assert status.json()["mode"] == "locked"
    assert not status.json()["can_stage"]
    assert denied.status_code == 409


@pytest.mark.asyncio
async def test_personal_selection_cannot_reuse_team_protection(stand: Stand) -> None:
    selection = replace(stand.services.selection, personal=True)
    other = replace(stand, services=replace(stand.services, selection=selection))
    await stand.configure(stand.settings)

    with pytest.raises(ProtectionRejected):
        await other.configure(stand.settings)

    with pytest.raises(
        ValueError, match="Team sign-in requires a separate application"
    ):
        other.app(stand.settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi", "claude"])
async def test_protection_rejects_different_selection_and_compiled_harness(
    tmp_path: Path,
    stand: Stand,
    database: Database,
) -> None:
    settings = stand.settings
    selected = stand.services.selection.harness
    alternate = "pi" if selected == "codex" else "codex"
    changed = stand.source.replace(
        f"Harness.{selected.upper()}", f"Harness.{alternate.upper()}"
    )
    candidate = document(tmp_path, changed.replace("Return", "Now return")) | {
        "expected_revision": 1
    }
    other = replace(
        stand,
        services=replace(
            stand.services,
            selection=replace(stand.services.selection, harness=alternate),
        ),
    )
    ir = json.dumps(stand.candidate["ir"], separators=(",", ":"))
    assert f'"harness":"{selected}"' in ir
    assert prompt_profile(ir, selected).source is not None

    with pytest.raises(ProtectionRejected):
        prompt_profile(ir, alternate)
    with pytest.raises(ProtectionRejected):
        prompt_profile(ir.replace(f'"{selected}"', '"unknown"'), "unknown")
    with pytest.raises(ProtectionRejected):
        await other.configure(settings)
    await stand.configure(settings)
    with pytest.raises(ProtectionRejected):
        await other.configure(settings)
    async with stand.http(settings) as http:
        mismatched = await http.post(
            STAGE, headers=headers(stand.editor), json=candidate
        )
    async with other.http(settings) as http:
        status = await http.get(STAGE, headers=headers(stand.editor))
        denied = await http.post(STAGE, headers=headers(stand.editor), json=candidate)
    async with database.read_snapshot() as reader:
        saved = (await reader.execute(select(release_candidate))).all()

    assert status.json()["mode"] == "locked"
    assert not status.json()["can_stage"]
    assert mismatched.status_code == 422
    assert denied.status_code == 409
    assert saved == []


@pytest.mark.asyncio
async def test_invalid_stored_release_fails_both_operations_without_disclosing_content(
    stand: Stand, database: Database
) -> None:
    await stand.configure(stand.settings)
    editor = headers(stand.editor)
    marker = "invalid-private-release"
    async with database.transaction() as writer:
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == stand.settings.expected_graph_version[3:])
            .values(deployment_digest=marker)
        )

    async with stand.http(stand.settings) as http:
        status = await http.get(STAGE, headers=editor)
        stage = await http.post(STAGE, headers=editor, json=stand.candidate)
    async with database.read_snapshot() as reader:
        trials = (await reader.execute(select(release_candidate))).all()

    for response in (status, stage):
        assert response.status_code == 500
        assert response.json()["error"]["code"] == "API010"
        assert marker not in response.text
    assert trials == []
