import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert, select

from kora.__main__ import compose_application, run_application
from kora.conformance.capture import Capture
from kora.db.bootstrap import DEFAULT_POLICY, initialize
from kora.db.connection import Database
from kora.db.tables import (
    api_token,
    namespace,
    team_identity,
    team_membership,
    worker,
)
from kora.db.team_bootstrap import (
    TeamBootstrapInputError,
    TeamBootstrapOutcome,
    WorkerTokenRefused,
    bootstrap_team,
    issue_worker_token,
)
from kora.db.token_statements import REVOKED
from tests.api.support import api_capture
from tests.db.seed import Seeder
from tests.observability.conftest import run_kora
from tests.observability.test_entry_point_exit_paths import shell
from tests.support.databases import copy_sqlite_template, sqlite_settings

__all__ = ["api_capture"]

ISSUER = "https://idp.example.test"
SUBJECT = "alice@example.test"
NAMESPACE = "team_alpha"
NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def clock() -> datetime:
    return NOW


def sqlite_env(path: Path) -> dict[str, str]:
    return {"KORA_DATABASE_URL": f"sqlite+aiosqlite:///{path}"}


@pytest.mark.asyncio
async def test_bootstrap_team_initializes_and_is_idempotent(
    database: Database, api_capture: Capture
) -> None:
    token_count_before = 0

    first = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    second = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    async with database.read_snapshot() as reader:
        namespaces = (await reader.execute(select(namespace))).mappings().all()
        identities = (await reader.execute(select(team_identity))).mappings().all()
        memberships = (await reader.execute(select(team_membership))).mappings().all()
        tokens = (await reader.execute(select(api_token))).mappings().all()
    events = api_capture.finish()

    assert first is TeamBootstrapOutcome.INITIALIZED
    assert second is TeamBootstrapOutcome.ALREADY_INITIALIZED
    assert len(namespaces) == 1
    assert namespaces[0]["name"] == NAMESPACE
    assert namespaces[0]["policy"] == DEFAULT_POLICY
    assert namespaces[0]["policy_revision"] == 1
    assert len(identities) == 1
    assert identities[0]["issuer"] == ISSUER
    assert identities[0]["subject"] == SUBJECT
    assert identities[0]["enabled"] is True
    assert len(memberships) == 1
    assert memberships[0]["owner_id"] == identities[0]["id"]
    assert memberships[0]["namespace_id"] == namespaces[0]["id"]
    assert memberships[0]["viewer"] is True
    assert memberships[0]["operator"] is True
    assert memberships[0]["editor"] is True
    assert memberships[0]["admin"] is True
    assert memberships[0]["transcripts"] is True
    assert memberships[0]["approve"] is False
    assert len(tokens) == token_count_before
    rendered = json.dumps(events)
    assert "db.team_bootstrap.completed" in rendered
    assert ISSUER not in rendered
    assert SUBJECT not in rendered
    assert NAMESPACE not in rendered


@pytest.mark.asyncio
async def test_bootstrap_team_refuses_mismatch_and_personal_authority(
    database: Database,
) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    wrong_subject = await bootstrap_team(database, NAMESPACE, ISSUER, "bob", clock)
    wrong_namespace = await bootstrap_team(database, "other_ns", ISSUER, SUBJECT, clock)

    assert wrong_subject is TeamBootstrapOutcome.REFUSED
    assert wrong_namespace is TeamBootstrapOutcome.REFUSED


@pytest.mark.asyncio
async def test_bootstrap_team_refuses_personal_bootstrap(database: Database) -> None:
    await initialize(database, clock)

    outcome = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    assert outcome is TeamBootstrapOutcome.REFUSED


@pytest.mark.asyncio
async def test_bootstrap_team_refuses_user_api_token(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns_id = await seed.namespace(NAMESPACE)
        await writer.execute(
            insert(api_token).values(
                id=seed.new_id(),
                kind="user",
                digest="a" * 64,
                owner=seed.new_id(),
                namespaces=[{"namespace_id": ns_id, "transcripts": True}],
                approve=False,
                platform=False,
                runtime=None,
                expires_at=None,
                **seed.stamps(),
            )
        )

    outcome = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    assert outcome is TeamBootstrapOutcome.REFUSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ns", "iss", "sub"),
    [
        ("Bad-Name", ISSUER, SUBJECT),
        (NAMESPACE, "http://idp.example.test", SUBJECT),
        (NAMESPACE, "https://idp.example.test?a=1", SUBJECT),
        (NAMESPACE, "https://idp.example.test#frag", SUBJECT),
        (NAMESPACE, "https://user@idp.example.test", SUBJECT),
        (NAMESPACE, "https://idp.example.test:99999", SUBJECT),
        (NAMESPACE, "https://idp.example.test:abc", SUBJECT),
        (NAMESPACE, ISSUER, ""),
        (NAMESPACE, ISSUER, "bad\x00sub"),
        (NAMESPACE, ISSUER, "ü"),
    ],
)
async def test_bootstrap_team_rejects_invalid_inputs(
    database: Database, ns: str, iss: str, sub: str
) -> None:
    error: TeamBootstrapInputError | None = None

    try:
        await bootstrap_team(database, ns, iss, sub, clock)
    except TeamBootstrapInputError as caught:
        error = caught

    assert error is not None


@pytest.mark.asyncio
async def test_bootstrap_team_refuses_disabled_identity_or_changed_flags(
    database: Database,
) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    async with database.transaction() as writer:
        await writer.execute(team_identity.update().values(enabled=False))

    disabled = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    async with database.transaction() as writer:
        await writer.execute(team_identity.update().values(enabled=True))
        await writer.execute(team_membership.update().values(approve=True))
    changed_flag = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    assert disabled is TeamBootstrapOutcome.REFUSED
    assert changed_flag is TeamBootstrapOutcome.REFUSED


@pytest.mark.asyncio
async def test_issue_and_rotate_worker_token(database: Database) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    first = await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
    with pytest.raises(WorkerTokenRefused):
        await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
    with pytest.raises(WorkerTokenRefused):
        await issue_worker_token(
            database, "worker-missing", NAMESPACE, "local", clock, rotate=True
        )
    async with database.transaction() as writer:
        await writer.execute(
            insert(worker).values(
                id="worker-1",
                incarnation_id=Seeder(writer).new_id(),
                execution_domain_id=Seeder(writer).new_id(),
                runtime="local",
                version="1",
                capacity=1,
                last_seen_at=NOW,
                token_id=first.token_id,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    rotated = await issue_worker_token(
        database, "worker-1", NAMESPACE, "local", clock, rotate=True
    )
    async with database.read_snapshot() as reader:
        ns_id = await reader.scalar(
            select(namespace.c.id).where(namespace.c.name == NAMESPACE)
        )
        rows = (await reader.execute(select(api_token))).mappings().all()

    assert first.rotated is False
    assert rotated.rotated is True
    assert rotated.token_id == first.token_id
    assert rotated.token != first.token
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "service"
    assert row["owner"] == "worker-1"
    assert row["runtime"] == "local"
    assert row["approve"] is False
    assert row["platform"] is False
    assert row["namespaces"] == [{"namespace_id": ns_id, "transcripts": False}]
    assert row["digest"] == hashlib.sha256(rotated.token.encode("ascii")).hexdigest()
    assert row["digest"] != first.token
    assert row["digest"] != rotated.token


@pytest.mark.asyncio
async def test_issue_worker_token_refuses_missing_namespace(
    database: Database,
) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)

    error: WorkerTokenRefused | None = None
    try:
        await issue_worker_token(database, "worker-1", "unknown_ns", "local", clock)
    except WorkerTokenRefused as caught:
        error = caught

    assert error is not None


@pytest.mark.asyncio
async def test_issue_worker_token_refuses_personal_authority(
    database: Database,
) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns_id = await writer.scalar(
            select(namespace.c.id).where(namespace.c.name == NAMESPACE)
        )
        await writer.execute(
            insert(api_token).values(
                id=seed.new_id(),
                kind="user",
                digest="b" * 64,
                owner=seed.new_id(),
                namespaces=[{"namespace_id": ns_id, "transcripts": False}],
                approve=False,
                platform=False,
                runtime=None,
                expires_at=None,
                **seed.stamps(),
            )
        )

    error: WorkerTokenRefused | None = None
    try:
        await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
    except WorkerTokenRefused as caught:
        error = caught

    assert error is not None


@pytest.mark.asyncio
async def test_issue_worker_token_refuses_rotation_when_revoked_or_shared(
    database: Database,
) -> None:
    await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
    first = await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(worker).values(
                id="other-worker",
                incarnation_id=seed.new_id(),
                execution_domain_id=seed.new_id(),
                runtime="local",
                version="1",
                capacity=1,
                last_seen_at=NOW,
                token_id=first.token_id,
                created_at=NOW,
                updated_at=NOW,
            )
        )

    shared_error: WorkerTokenRefused | None = None
    try:
        await issue_worker_token(
            database, "worker-1", NAMESPACE, "local", clock, rotate=True
        )
    except WorkerTokenRefused as caught:
        shared_error = caught
    async with database.transaction() as writer:
        await writer.execute(worker.delete())
        await writer.execute(
            api_token.update()
            .where(api_token.c.id == first.token_id)
            .values(expires_at=REVOKED)
        )
    revoked_error: WorkerTokenRefused | None = None
    try:
        await issue_worker_token(
            database, "worker-1", NAMESPACE, "local", clock, rotate=True
        )
    except WorkerTokenRefused as caught:
        revoked_error = caught

    assert shared_error is not None
    assert revoked_error is not None


@pytest.mark.asyncio
async def test_bootstrap_and_worker_token_refuse_unmigrated_database(
    tmp_path: Path, api_capture: Capture
) -> None:
    database = Database(sqlite_settings(tmp_path / "empty.sqlite3"))
    try:
        outcome = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
        token_error: WorkerTokenRefused | None = None
        try:
            await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
        except WorkerTokenRefused as caught:
            token_error = caught
    finally:
        await database.close()
    events = json.dumps(api_capture.finish())

    assert outcome is TeamBootstrapOutcome.REFUSED
    assert token_error is not None
    assert "db.team_bootstrap.completed" in events
    assert "refused" in events
    assert ISSUER not in events
    assert SUBJECT not in events


@pytest.mark.asyncio
async def test_bootstrap_and_worker_token_refuse_pre_0036_database(
    tmp_path: Path, api_capture: Capture
) -> None:
    from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
    from tests.db.test_ordinary_sqlite_upgrade import prepare_revision

    db_path = tmp_path / "pre0036.sqlite3"
    settings = sqlite_settings(db_path)
    await prepare_revision(settings, FIRST_CLAIM_CATALOG_REVISION)
    database = Database(settings)
    try:
        outcome = await bootstrap_team(database, NAMESPACE, ISSUER, SUBJECT, clock)
        token_error: WorkerTokenRefused | None = None
        try:
            await issue_worker_token(database, "worker-1", NAMESPACE, "local", clock)
        except WorkerTokenRefused as caught:
            token_error = caught
    finally:
        await database.close()
    events = json.dumps(api_capture.finish())

    assert outcome is TeamBootstrapOutcome.REFUSED
    assert token_error is not None
    assert "db.team_bootstrap.completed" in events
    assert "refused" in events


def test_db_cli_bootstrap_and_worker_token(
    tmp_path: Path, api_capture: Capture, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "team.sqlite3"
    env = sqlite_env(db_path)
    diagnostics = api_capture.diagnostics

    upgrade_code = run_application(
        compose_application(env, diagnostics), ["db", "upgrade"], diagnostics
    )
    capsys.readouterr()
    init_code = run_application(
        compose_application(env, diagnostics),
        [
            "db",
            "bootstrap-team",
            "--namespace",
            NAMESPACE,
            "--issuer",
            ISSUER,
            "--subject",
            SUBJECT,
        ],
        diagnostics,
    )
    init_out = capsys.readouterr()
    idem_code = run_application(
        compose_application(env, diagnostics),
        [
            "db",
            "bootstrap-team",
            "--namespace",
            NAMESPACE,
            "--issuer",
            ISSUER,
            "--subject",
            SUBJECT,
        ],
        diagnostics,
    )
    idem_out = capsys.readouterr()
    refuse_code = run_application(
        compose_application(env, diagnostics),
        [
            "db",
            "bootstrap-team",
            "--namespace",
            NAMESPACE,
            "--issuer",
            ISSUER,
            "--subject",
            "other",
        ],
        diagnostics,
    )
    capsys.readouterr()
    token_code = run_application(
        compose_application(env, diagnostics),
        [
            "db",
            "issue-worker-token",
            "--worker-id",
            "worker-cli",
            "--namespace",
            NAMESPACE,
            "--runtime",
            "local",
        ],
        diagnostics,
    )
    token_out = capsys.readouterr()

    assert upgrade_code == 0
    assert init_code == 0
    assert init_out.out.strip() == "initialized"
    assert idem_code == 0
    assert idem_out.out.strip() == "already_initialized"
    assert refuse_code == 1
    assert token_code == 0
    issued = token_out.out.strip()
    assert len(issued) >= 32
    assert "\n" not in issued
    assert issued not in init_out.out
    assert issued not in idem_out.out


@pytest.mark.parametrize("redirection", ["1>&-", "1</dev/null", "1>/dev/null"])
def test_unusable_stdout_preserves_worker_access(
    tmp_path: Path, sqlite_template: Path, redirection: str
) -> None:
    path = tmp_path / "team.sqlite3"
    copy_sqlite_template(sqlite_template, path)
    env = sqlite_env(path)
    bootstrap = run_kora(
        [
            "db",
            "bootstrap-team",
            "--namespace",
            NAMESPACE,
            "--issuer",
            ISSUER,
            "--subject",
            SUBJECT,
        ],
        env,
    )
    issue = [
        "db",
        "issue-worker-token",
        "--namespace",
        NAMESPACE,
        "--runtime",
        "local",
        "--worker-id",
    ]
    initial = run_kora([*issue, "active"], env)
    command = [
        shell(),
        "-c",
        f'exec "$0" "$@" {redirection}',
        sys.executable,
        "-I",
        "-m",
        "kora",
        *issue,
    ]

    refused = [
        subprocess.run(
            [*command, *args], env=env, capture_output=True, timeout=60, check=False
        )
        for args in (["active", "--rotate"], ["new"])
    ]
    retry = run_kora([*issue, "new"], env)
    codes = (bootstrap.code, initial.code, retry.code)
    with closing(sqlite3.connect(path)) as connection:
        saved = dict(connection.execute("SELECT owner, digest FROM api_token"))

    assert codes == (0, 0, 0)
    for result in refused:
        assert result.returncode == 78
        assert result.stdout == b""
        assert b"stdout" in result.stderr
        assert b"process.failed" not in result.stderr
    assert saved == {
        "active": hashlib.sha256(initial.stdout.strip()).hexdigest(),
        "new": hashlib.sha256(retry.stdout.strip()).hexdigest(),
    }
