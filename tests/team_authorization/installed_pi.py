from typing import Literal

import pytest

from tests.team_authorization.installed_codex import (
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
    test_malformed_answer_keeps_usage_and_releases_the_worker,
    test_native_profile_denies_a_sibling_directory,
    test_no_output_after_interruption,
    test_replacing_the_registry_stops_new_work,
    test_selected_release_survives_restart,
    test_unconfirmed_access_keeps_service_closed,
)

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
    "test_selected_release_survives_restart",
    "test_unconfirmed_access_keeps_service_closed",
    "test_malformed_answer_keeps_usage_and_releases_the_worker",
    "test_native_profile_denies_a_sibling_directory",
    "test_no_output_after_interruption",
    "test_replacing_the_registry_stops_new_work",
]


@pytest.fixture
def team_harness() -> Literal["pi"]:
    return "pi"
