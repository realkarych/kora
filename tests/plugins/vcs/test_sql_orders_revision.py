from pathlib import Path

import pytest

from examples.sql_orders.compare import Query, benchmark, evaluate
from kora.conformance.capture import Capture
from kora.conformance.vcs import Checkout, Prepared, authorization, grant, run
from kora.executor.entry import PublishPermit
from kora.executor.failures import ExecutorError
from kora.plugins.vcs.git.plans import REPOSITORY
from tests.plugins.vcs.git_support import World, git, make_world, write
from tests.plugins.vcs.launchers import RecordingLauncher

SQL = "orders.sql"


def patch(world: World, checkout: Checkout, sql: str, subject: str) -> Prepared:
    assert checkout.result.commit == world.base
    original = world.candidate(checkout) / SQL
    assert original.read_bytes() == Query.ORIGINAL.value.encode()
    commit = world.commit(checkout, {SQL: sql}, subject)
    prepared = world.prepare(checkout)
    assert prepared.result.publication.commit == commit
    return prepared


async def verified_query(world: World, prepared: Prepared) -> Query:
    publication = prepared.result.publication
    assert publication.base_commit == world.base
    assert publication.changed_paths == (SQL,)
    location = prepared.result.revision.location
    blob = git(
        world.home,
        f"--git-dir={Path(location) / REPOSITORY}",
        "rev-parse",
        "--verify",
        f"{publication.commit}:{SQL}",
    )
    async with world.provider.open(location) as source:
        data = b"".join([part async for part in source.content(blob, 1024)])
    for query in (Query.NEW_JOIN, Query.EARLIER_FILTER):
        if data == query.value.encode():
            return query
    raise ValueError("Unrecognized SQL")


def select_patch(world: World, first: Prepared, second: Prepared) -> Prepared:
    patches = {run(verified_query(world, p)): p for p in (first, second)}
    assert set(patches) == set(Query) - {Query.ORIGINAL}
    scans = {scan.query: scan for scan in benchmark()}
    checks, winner = evaluate(scans[Query.ORIGINAL], [scans[q] for q in patches])
    assert {check.scan.query: check.missing for check in checks} == {
        Query.NEW_JOIN: 13,
        Query.EARLIER_FILTER: 0,
    }
    assert winner is not None
    return patches[winner.query]


def refuse_substitution(world: World, selected: Prepared, changed: Prepared) -> None:
    previous = authorization(selected.result)
    current = authorization(changed.result)
    assert changed.result.publication.commit != selected.result.publication.commit
    assert current.prepared_digest != previous.prepared_digest
    assert (
        current.model_copy(update={"prepared_digest": previous.prepared_digest})
        == previous
    )

    with pytest.raises(ExecutorError) as refusal:
        run(
            world.executor.publish(
                changed.result,
                changed.plan,
                previous,
                grant(),
                PublishPermit(current.operation_id),
                world.context(),
            )
        )

    assert refusal.value.code == "publication_authorization_mismatch"


def test_sql_winner_is_bound_to_the_inspected_git_revision(
    tmp_path: Path, kora_capture: Capture
) -> None:
    launcher = RecordingLauncher()
    world = make_world(tmp_path, kora_capture, launcher=launcher)
    write(world.seed, {SQL: Query.ORIGINAL.value})
    git(world.home, "add", SQL, cwd=world.seed)
    git(world.home, "commit", "-qm", "Baseline", cwd=world.seed)
    git(
        world.home,
        "push",
        "-q",
        str(world.remote),
        "HEAD:refs/heads/main",
        cwd=world.seed,
    )
    world.base = git(world.home, "rev-parse", "HEAD", cwd=world.seed)
    first, second = world.checkout(), world.checkout()
    sql = Query.EARLIER_FILTER.value
    filtered = patch(world, first, sql, "Filter earlier")
    joined = patch(world, second, Query.NEW_JOIN.value, "Change join")
    write(world.candidate(first), {SQL: Query.NEW_JOIN.value})
    same = patch(world, world.checkout(), sql, "Different commit")
    unknown = patch(world, world.checkout(), sql.replace("LEFT", "left"), "Other SQL")

    winner = select_patch(world, filtered, joined)
    with pytest.raises(ValueError, match="Unrecognized SQL"):
        select_patch(world, unknown, joined)
    refuse_substitution(world, winner, same)
    refuse_substitution(world, winner, unknown)

    assert not world.candidate(first).samefile(world.candidate(second))
    assert winner is filtered
    assert run(verified_query(world, same)) is Query.EARLIER_FILTER
    assert launcher.pushes() == 0
    assert world.remote_head() is None
    assert world.remote_head("main") == world.base
