import sys
from pathlib import Path

import pytest

from examples.sql_orders import compare
from kora.conformance.capture import Capture
from kora.conformance.vcs import Prepared, run
from kora.ir.command_result import (
    CommandResult,
    CommandResultValidationError,
    verify_command_result_captures,
)
from kora.plugins.vcs.git.plans import REPOSITORY
from kora.protocols.identity import Handle
from tests.plugins.runtime.local.test_command import (
    attempt_directory,
    command_workload,
    launched,
)
from tests.plugins.runtime.local.test_command_capture import log_bytes
from tests.plugins.runtime.local.test_command_observation import runtime_answer
from tests.plugins.runtime.local.test_command_workspace import (
    git_plan,
    kinds,
    record,
    request,
    settled,
)
from tests.plugins.vcs.test_sql_orders_revision import SQL, sql_patches
from tests.support.local_peers import until
from tests.support.local_runtime import protocol_error

CHECK = """
import runpy
import sys

report = runpy.run_path(sys.argv[1])["report"]
with open("orders.sql", "rb") as sql:
    raise SystemExit(report(sql.read(1025)))
"""


async def check_revisions(
    root: Path, capture: Capture, joined: Prepared, filtered: Prepared
) -> tuple[str, str]:
    async with launched(root, capture) as (runtime, ctx, state):

        async def submit(
            attempt: str, patch: Prepared, expected: str
        ) -> tuple[Handle, Path]:
            remote = Path(patch.result.revision.location) / REPOSITORY
            publication = patch.result.publication
            command = command_workload(
                runtime,
                attempt,
                (sys.executable, "-I", "-c", CHECK, compare.__file__),
                checkout=git_plan(remote, publication.commit),
                checkout_request=request(
                    str(remote), expected, (expected, publication.base_commit)
                ),
            )
            journal = attempt_directory(state, runtime, attempt) / "journal.jsonl"
            handle = await runtime.submit(command, ctx)
            await until(lambda: bool(settled(journal)))
            return handle, journal

        async def measure(attempt: str, patch: Prepared) -> tuple[CommandResult, bytes]:
            publication = patch.result.publication
            handle, journal = await submit(attempt, patch, publication.commit)
            assert settled(journal) == ["prepared"]
            await runtime.start(handle, ctx)
            observed = await runtime_answer(runtime, handle, ctx)
            _, stdout = await log_bytes(runtime, handle, ctx, "stdout", 0)
            _, stderr = await log_bytes(runtime, handle, ctx, "stderr", 0)

            result = observed.result(f"{attempt}-stdout", f"{attempt}-stderr")
            verify_command_result_captures(result, stdout=stdout, stderr=stderr)

            assert (observed.repo, observed.commit, observed.base_commit) == (
                str(Path(patch.result.revision.location) / REPOSITORY),
                publication.commit,
                publication.base_commit,
            )
            assert observed.protection == "unprotected"
            assert observed.stop_reason == "completed"
            assert observed.stdout.eof
            assert observed.stderr.eof
            assert not observed.stdout.truncated
            assert not observed.stderr.truncated
            assert stderr == b""
            return result, stdout

        rejected, join_output = await measure("join", joined)
        eligible, filter_output = await measure("filter", filtered)
        wrong, journal = await submit(
            "wrong-pin", joined, filtered.result.publication.commit
        )
        refusal = await protocol_error(runtime.start(wrong, ctx))
        with pytest.raises(CommandResultValidationError) as tampered:
            verify_command_result_captures(
                eligible,
                stdout=filter_output.replace(b" 72 ", b" 52 "),
                stderr=b"",
            )

        assert tampered.value.violation.code == "CR006"
        assert refusal.code == "workspace_failed"
        assert record(journal, "runner.workspace_failed") == {
            "code": "pinned_commit_mismatch"
        }
        assert "runner.candidate_started" not in kinds(journal)
        assert (rejected.value["exit_code"], eligible.value["exit_code"]) == (1, 0)
        return join_output.decode(), filter_output.decode()


def test_local_command_checks_the_prepared_sql_revisions(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world, filtered, joined = sql_patches(tmp_path, kora_capture)
    for patch in (joined, filtered):
        assert patch.result.publication.base_commit == world.base
        assert patch.result.publication.changed_paths == (SQL,)
    baseline, join, earlier = compare.benchmark()

    rejected, accepted = run(check_revisions(tmp_path, kora_capture, joined, filtered))

    for output, candidate, measurement, decision in (
        (rejected, join, "NEW_JOIN 54 54 13 0 Reject", "No query qualifies."),
        (
            accepted,
            earlier,
            "EARLIER_FILTER 72 67 0 0 Eligible",
            "Review EARLIER_FILTER",
        ),
    ):
        lines = output.splitlines()
        assert lines[:3] == [
            f"Snapshot SHA-256 {baseline.snapshot}",
            f"ORIGINAL SQL SHA-256 {baseline.query.revision}",
            f"{candidate.query.name} SQL SHA-256 {candidate.query.revision}",
        ]
        assert lines[4].split() == ["ORIGINAL", "100", "67", "-", "-", "Baseline"]
        assert lines[5].split() == measurement.split()
        assert lines[6:] == [decision]
    assert world.remote_head() is None
    assert world.remote_head("main") == world.base
