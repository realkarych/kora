import pytest

from kora.db.team_authentication import TeamDirectory


@pytest.fixture
def directory() -> TeamDirectory:
    return TeamDirectory()
