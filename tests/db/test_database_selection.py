import pytest

from tests.support.databases import (
    DATABASES_VARIABLE,
    POSTGRES_DIGEST,
    POSTGRES_TAG,
    DatabaseKind,
    postgres_image,
    selected_databases,
)


def test_postgres_image_uses_the_same_digest_only_mirrored_in_actions() -> None:
    image = f"{POSTGRES_TAG}@{POSTGRES_DIGEST}"

    local = postgres_image({})
    other_ci = postgres_image({"CI": "true", "GITHUB_ACTIONS": "false"})
    actions = postgres_image({"GITHUB_ACTIONS": "true"})

    assert local == other_ci == image
    assert actions == f"mirror.gcr.io/library/{image}"


def test_database_selection_is_explicit() -> None:
    both = (DatabaseKind.SQLITE, DatabaseKind.POSTGRESQL)

    assert selected_databases({}) == both
    assert selected_databases({DATABASES_VARIABLE: "sqlite"}) == (DatabaseKind.SQLITE,)
    assert selected_databases({DATABASES_VARIABLE: "postgresql"}) == (
        DatabaseKind.POSTGRESQL,
    )
    assert selected_databases({DATABASES_VARIABLE: " postgresql , sqlite "}) == (
        DatabaseKind.POSTGRESQL,
        DatabaseKind.SQLITE,
    )
    assert selected_databases({DATABASES_VARIABLE: "sqlite,sqlite"}) == (
        DatabaseKind.SQLITE,
    )
    for rejected in ("", " , ", "mysql", "SQLite", "sqlite;postgresql"):
        with pytest.raises(pytest.UsageError):
            selected_databases({DATABASES_VARIABLE: rejected})
