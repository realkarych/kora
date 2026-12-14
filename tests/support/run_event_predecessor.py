import os
import subprocess
import sys
from collections.abc import Generator, Iterable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

PREDECESSOR_SELECTION = "run-event-predecessor"

PREDECESSOR_TESTS = frozenset(
    {
        "tests/db/test_admission_discovery_migration.py"
        "::test_admission_discovery_migration_preserves_history_and_resumes",
        "tests/db/test_admission_wait_migration.py"
        "::test_admission_wait_migration_preserves_history_and_recovers_indexes",
        "tests/db/test_attempt_cancel_cause_migration.py"
        "::test_attempt_cancel_cause_upgrade_refusal_is_content_free",
        "tests/db/test_attempt_capacity_migration.py"
        "::test_capacity_migration_preserves_attempts_and_recovers_indexes",
        "tests/db/test_attempt_deadline_migration.py"
        "::test_deadline_migration_refusal_is_content_free",
        "tests/db/test_attempt_outcome_migration.py"
        "::test_outcome_migration_refusal_is_content_free",
        "tests/db/test_db_upgrade_process.py"
        "::test_db_upgrade_partial_failure_is_content_free",
        "tests/db/test_db_upgrade_process.py"
        "::test_db_upgrade_index_failure_is_content_free_and_recoverable",
        "tests/db/test_deadline_discovery_migration.py"
        "::test_deadline_discovery_migration_preserves_attempts_and_recovers_indexes",
        "tests/db/test_run_event_metadata_migration.py"
        "::test_run_event_upgrade_refuses_exact_private_0034_and_preserves_database",
        "tests/db/test_run_input_storage_migration.py"
        "::test_run_input_migration_conflict_is_atomic_and_content_free",
    }
)
CATALOG_TESTS = frozenset(
    {
        "tests/db/test_run_event_metadata_migration.py"
        "::test_catalog_upgrade_refuses_exact_private_0034_and_preserves_database",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_a_foreign_wal_without_file_effects",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_orphaned_companion",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_shm_without_committed_wal",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_unversioned_nonempty_database",
        "tests/api/test_worker_claim_lifetime.py"
        "::test_lost_http_claim_survives_direct_catalog_upgrade",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_preserves_receipt_from_wal",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_accepts_an_original_0031_database",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_a_held_predecessor_writer",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_current_files_are_physically_unchanged",
        "tests/db/test_ordinary_sqlite_upgrade.py"
        "::test_ordinary_upgrade_cli_refuses_hot_rollback_until_recovered",
    }
)
PREDECESSOR_MODULES = frozenset(
    node.partition("::")[0] for node in PREDECESSOR_TESTS | CATALOG_TESTS
)
Selection = Literal["historical", "catalog", "both", "unused"]


def predecessor_selection(nodes: Iterable[str]) -> Selection:
    selected = {node.partition("[")[0] for node in nodes}
    historical = not PREDECESSOR_TESTS.isdisjoint(selected)
    if not CATALOG_TESTS.isdisjoint(selected):
        return "both" if historical else "catalog"
    return "historical" if historical else "unused"


@contextmanager
def predecessor_environment(scope: Selection) -> Generator[dict[str, str]]:
    environment = dict(os.environ)
    with ExitStack() as resources:
        for version in ("historical", "catalog"):
            if scope not in (version, "both"):
                continue
            scratch = resources.enter_context(
                TemporaryDirectory(
                    prefix="kora-run-event-predecessor.", dir=environment["RUNNER_TEMP"]
                )
            )
            subprocess.run(
                [
                    "/bin/bash",
                    "scripts/ci/setup_run_event_predecessor.sh",
                    version,
                    scratch,
                ],
                env=environment,
                check=True,
            )
            environment["PNPM_CONFIG_STORE_DIR"] = str(Path(scratch) / "store")
        yield environment


def main(arguments: list[str]) -> int:
    match arguments:
        case [("historical" | "catalog" | "both") as scope, executable, *options]:
            with predecessor_environment(scope) as environment:
                return subprocess.run(
                    [executable, *options], env=environment, check=False
                ).returncode
        case _:
            raise SystemExit(
                "usage: run_event_predecessor {historical|catalog|both} command"
            )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
