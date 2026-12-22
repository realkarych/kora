from typing import Literal

import pytest

from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts


@pytest.fixture
def accounts() -> GraphAccounts:
    return GraphAccounts()


@pytest.fixture
def directory() -> TeamDirectory:
    return TeamDirectory()


@pytest.fixture
def team_harness() -> Literal["codex", "pi"]:
    return "codex"
