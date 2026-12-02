import os
import subprocess
import sys
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

PREDECESSOR_SELECTION = "run-event-predecessor"

PREDECESSOR_TESTS = frozenset(
    {
        "tests/db/run_event_maintenance_installed_fixture.py"
        "::test_installed_sqlite_managed_transition",
        "tests/db/run_event_postgres_qualification_fixture.py"
        "::test_managed_postgres_waits_for_original_work_and_resumes_native_positions",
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
PREDECESSOR_MODULES = frozenset(node.partition("::")[0] for node in PREDECESSOR_TESTS)


def requires_predecessor(nodes: Iterable[str]) -> bool:
    return any(node.partition("[")[0] in PREDECESSOR_TESTS for node in nodes)


@contextmanager
def predecessor_environment(required: bool) -> Generator[dict[str, str]]:
    environment = dict(os.environ)
    if not required:
        yield environment
        return
    with TemporaryDirectory(
        prefix="kora-run-event-predecessor.", dir=environment["RUNNER_TEMP"]
    ) as scratch:
        subprocess.run(
            [
                "/bin/bash",
                "scripts/ci/setup_run_event_predecessor.sh",
                "frontend",
                scratch,
            ],
            check=True,
        )
        environment["PNPM_CONFIG_STORE_DIR"] = str(Path(scratch) / "store")
        yield environment


def main(arguments: list[str]) -> int:
    with predecessor_environment(required=True) as environment:
        return subprocess.run(arguments, env=environment, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
