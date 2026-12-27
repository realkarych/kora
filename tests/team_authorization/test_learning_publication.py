import json
from base64 import b64decode
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.graph_defaults import default_number
from kora.db.tables import graph, graph_version, run
from kora.ir.json import parse_json_object
from kora.models.graphs import DeployResponse
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.cli.test_flaky_learning import CHECK, PROPOSAL, assert_only_reviewed_changes
from tests.cli.test_flaky_publisher import TARGET, Simulation, running
from tests.cli.test_flaky_publisher_app import LIVE, AppHost, running_app
from tests.cli.test_flaky_test_example import EXAMPLE
from tests.cli.test_flaky_verifier import Server, cli
from tests.cli.test_flaky_verifier import running as checking
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import git
from tests.support.github_host import NUMBER
from tests.team_authorization.test_local_repair import (
    BASE,
    GRAPH,
    Practice,
    complete,
    pending,
    practice_flow,
    queue,
)
from tests.team_authorization.test_repair_publication import (
    Stand,
    app_target,
    bind_review,
    checkout_simulation,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "app_target",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
]

Learning = tuple[Practice, Simulation]


@pytest_asyncio.fixture
async def learning(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    tmp_path: Path,
    app_target: bool,
) -> AsyncGenerator[Learning]:
    target = LIVE if app_target else TARGET
    home = tmp_path / "home"
    home.mkdir()
    hosts: list[Simulation] = []
    async with AsyncExitStack() as services:
        directory = services.enter_context(TemporaryDirectory())
        socket = Path(directory).resolve() / "learning.sock"
        digest = cli(tmp_path, "--digest", script=CHECK)
        original = cli(tmp_path, "--original", script=CHECK)
        assert digest.returncode == original.returncode == 0
        checker = Server(
            socket, digest.stdout.decode().strip(), original.stdout.decode()
        )
        services.enter_context(checking(socket, script=CHECK))

        async def configure(repo: Path, base: str, path: str) -> str:
            fixture = checkout_simulation(repo, base, path, home)
            host, publisher = await services.enter_async_context(
                running_app(tmp_path, fixture)
                if app_target
                else running(tmp_path, simulation=fixture)
            )
            hosts.append(host)
            return json.dumps(
                {
                    "target": target.model_dump(mode="json"),
                    "socket": str(publisher.path),
                }
            )

        p = await services.enter_async_context(
            practice_flow(
                case,
                preparer,
                client,
                signer,
                storage_dir,
                checker,
                tmp_path,
                learning=True,
                publisher=configure,
            )
        )
        (host,) = hosts
        assert p.params == {"confirmed_case": "checkout_sleep_2"}
        yield p, host


async def pending_change(learning: Learning) -> Stand:
    p, sim = learning
    review = await pending(p.run)
    item = review.item
    ref = item.target_ref
    assert ref is not None
    assert ref.changed_paths == (PROPOSAL["file"],)
    assert ref.commit == item.bound_commit_sha
    assert ref.base_commit == p.base
    assert ref.branch == "kora/review/" + p.run.run_id.removeprefix("run_")
    assert item.bound_digests["repair.check"] == p.plan.check_digest
    assert "draft PR" in str(item.form["question"])
    target = LIVE if isinstance(sim, AppHost) else TARGET
    assert ("GitHub simulation" in str(item.form["question"])) == (target == TARGET)
    assert item.form["destination"] == {
        name: str(value) for name, value in target.model_dump(mode="json").items()
    }
    before, after = str(item.form["verification"]).split("Candidate.")
    assert "sleep(2) allowed, rejected by checker" in before
    assert "sleep(2) blocked by schema" in after
    assert "wait_for_update(4) passed" in after
    assert "missing update timed out" in after
    assert "stale banner failed the original assertion" in after
    bind_review(sim, review, p.home / "home")
    own = await p.run.browser.post(
        f"{PUBLIC}/{item.id}/respond",
        headers=p.run.operator,
        json={"decision": "approve", "revision": review.revision},
    )
    assert own.status_code == 403, own.text
    assert not sim.reads
    assert not sim.writes
    return Stand(p, sim, review)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_abstention_prepares_no_graph_change(learning: Learning) -> None:
    p, sim = learning
    p.run.case.runner.answer = {**PROPOSAL, "action": "abstain"}

    await complete(p.run)
    status = await p.settle()

    assert status == "failed"
    assert not (await queue(p.run)).items
    assert (
        git(p.home, "branch", "--format=%(refname)", cwd=p.directory)
        == "refs/heads/main"
    )
    assert not sim.reads
    assert not sim.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_reviewer_can_stop_a_verified_graph_change(learning: Learning) -> None:
    p, sim = learning
    reviewed = await pending_change(learning)

    await reviewed.decide("reject")
    status = await p.settle()
    page = await reviewed.actions()

    assert status == "failed"
    assert not page.items
    assert not sim.reads
    assert not sim.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_restoring_sleep_after_approval_never_reaches_the_host(
    learning: Learning,
) -> None:
    p, sim = learning
    reviewed = await pending_change(learning)
    await reviewed.decide("approve")
    regression = git(
        p.home,
        "commit-tree",
        p.base + "^{tree}",
        "-p",
        sim.source.commit,
        "-m",
        "Restore the graph that allows sleep",
        cwd=p.directory,
    )
    git(
        p.home,
        "update-ref",
        "refs/heads/" + sim.source.branch,
        regression,
        sim.source.commit,
        cwd=p.directory,
    )

    await p.settle()
    await p.settle()
    page = await reviewed.actions()

    (action,) = page.items
    assert action.status == "refused"
    assert action.bound_commit_sha == sim.source.commit
    assert action.number is None
    assert not sim.reads
    assert not sim.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize("app_target", [False, True])
async def test_only_the_approved_graph_edit_becomes_a_draft(
    learning: Learning, tmp_path: Path, app_target: bool
) -> None:
    p, sim = learning
    exported = cli(p.home, script=EXAMPLE / "export_docker.py")
    assert exported.returncode == 0, exported.stderr
    release = await p.run.browser.post(
        BASE + "/versions",
        headers=p.run.operator,
        json={
            "graph": GRAPH,
            "ir": parse_json_object(json.loads(exported.stdout)),
            "resources": [],
        },
    )
    assert release.status_code == 201, release.text
    version = DeployResponse.model_validate_json(release.content).graph_version_id
    reviewed = await pending_change(learning)
    source = sim.source

    await reviewed.decide("approve")
    writes_at_approval = len(sim.writes)
    publishing = await p.settle()
    pushed = sim.head
    drafts_at_push = len(sim.records)
    await p.settle()
    status = await p.settle()
    page = await reviewed.actions()
    transfer = await reviewed.pilot_number(tmp_path, page)
    async with p.run.case.service.database.read_snapshot() as reader:
        releases = (
            await reader.execute(
                select(
                    graph.c.name,
                    graph_version.c.id,
                    graph_version.c.status,
                    default_number(graph.c.id),
                ).select_from(graph.join(graph_version))
            )
        ).all()
        starts = (await reader.execute(select(run.c.id, run.c.graph_version_id))).all()

    assert writes_at_approval == 0
    assert publishing == "running"
    assert pushed == source.commit
    assert drafts_at_push == 0
    assert status == "succeeded"
    assert set(releases) == {
        (GRAPH, version.removeprefix("gv_"), "active", 1),
        ("review_checkout_learning", p.plan.version_id, "active", 1),
    }
    assert starts == [(p.run.run_id.removeprefix("run_"), p.plan.version_id)]
    assert p.run.case.runner.turns == 1
    assert git(p.home, "rev-parse", "main", cwd=p.directory) == p.base
    assert [path for path, _ in sim.writes] == [
        "/git/blobs",
        "/git/trees",
        "/git/commits",
        "/git/refs",
        "/pulls",
    ]
    blob, tree, commit, ref, draft = [body for _, body in sim.writes]
    content = blob["content"]
    assert isinstance(content, str)
    replacement = b64decode(content, validate=True)
    assert sha256(replacement).hexdigest() == source.replacement_sha256
    original = (p.home / "developer" / source.path).read_bytes()
    assert_only_reviewed_changes(p.home, original, replacement.decode())
    assert tree["tree"] == [
        {"path": PROPOSAL["file"], "mode": "100644", "type": "blob", "sha": sim.blob}
    ]
    assert tree["base_tree"] == sim.base_tree
    assert commit["tree"] == sim.tree
    assert commit["parents"] == [p.base]
    assert ref == {"ref": "refs/heads/" + source.branch, "sha": source.commit}
    assert draft["draft"] is True
    assert draft["head"] == source.branch
    assert draft["base"] == "main"
    (action,) = page.items
    assert action.approval_id == reviewed.review.item.id
    assert action.bound_commit_sha == source.commit == sim.head
    assert action.status == "created"
    assert action.confirmed_draft is True
    assert action.external_id == str(TARGET.repository_id)
    assert action.number == NUMBER
    assert action.step == reviewed.review.item.step == "review"
    assert (action.url is not None) == app_target
    assert transfer.returncode == 2
    assert not transfer.stdout
