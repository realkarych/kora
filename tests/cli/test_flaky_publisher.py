import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import pytest

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.vcs.git.local_candidate import LocalCandidateRepository
from kora.standalone.repair_publisher import (
    Publisher,
    Source,
    Target,
    intent_digest,
)
from tests.plugins.vcs.git_support import git, seeded_remote
from tests.support.github_host import (
    API_RESOURCE,
    BOT_ID,
    BOT_LOGIN,
    NUMBER,
    OWNER,
    REPOSITORY,
    REPOSITORY_ID,
    GitHubState,
    PublishedGit,
    Reply,
    github_host,
    refused,
    response,
)
from tests.support.https_fixture import create_authority

SCRIPT = (
    Path(__file__).resolve().parents[2] / "examples/flaky-test/publisher/publisher.py"
)
RUN = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
BRANCH = f"kora/review/{RUN}"
FILE = "keep/old.txt"
OTHER = "a" * 40
TARGET = Target(
    mode="simulation",
    owner=OWNER,
    repository=REPOSITORY,
    repository_id=REPOSITORY_ID,
    base_branch="main",
    app_id=10,
    installation_id=11,
    bot_account_id=BOT_ID,
)
AUTHORIZATION = f"Bearer simulation-10-11-{BOT_ID}"


def reference(branch: str, sha: str) -> JsonObject:
    return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": sha}}


class Simulation(GitHubState):
    def __init__(self, root: Path, source: Source, home: Path) -> None:
        super().__init__(PublishedGit(root, source.commit, source.base_commit, OTHER))
        self.source = source
        self.base = source.base_commit
        self.head: str | None = None
        self.repo_id = REPOSITORY_ID
        self.authorization = AUTHORIZATION
        self.records: list[JsonObject] = []
        self.history_links: tuple[str, ...] = ()
        self.reads: list[str] = []
        self.writes: list[tuple[str, JsonObject]] = []
        self.fault = ""
        self.base_tree = git(home, "rev-parse", self.base + "^{tree}", cwd=root)
        self.bind(source, home)

    def bind(self, source: Source, home: Path) -> None:
        self.source = source
        root = self.published.root
        self.tree = git(home, "rev-parse", source.commit + "^{tree}", cwd=root)
        self.blob = git(home, "rev-parse", source.commit + ":" + source.path, cwd=root)

    def take_reads(self) -> list[str]:
        paths = [urlsplit(read).path.removeprefix(API_RESOURCE) for read in self.reads]
        self.reads.clear()
        return paths

    def draft(self) -> JsonObject:
        return {
            "user": {"id": BOT_ID, "type": "Bot", "login": BOT_LOGIN},
            "state": "open",
            "draft": True,
            "merged_at": None,
            "number": NUMBER,
            "head": {
                "repo": {"id": REPOSITORY_ID},
                "ref": self.source.branch,
                "sha": self.source.commit,
            },
            "base": {"repo": {"id": REPOSITORY_ID}, "ref": "main", "sha": self.base},
        }

    def get(self, path: str, authorization: str, origin: str) -> Reply:
        self.reads.append(path)
        assert authorization == self.authorization
        url = urlsplit(path)
        assert url.path.startswith(API_RESOURCE)
        resource = url.path.removeprefix(API_RESOURCE)
        if resource == "":
            return response(
                200, {"id": self.repo_id, "full_name": f"{OWNER}/{REPOSITORY}"}
            )
        if resource == "/git/ref/heads/main":
            return response(200, reference("main", self.base))
        if resource == "/git/ref/heads/" + self.source.branch:
            if self.head is None:
                return refused(404)
            return response(200, reference(self.source.branch, self.head))
        if resource == "/git/commits/" + self.base:
            return response(200, {"sha": self.base, "tree": {"sha": self.base_tree}})
        assert resource == "/pulls"
        assert parse_qs(url.query) == {
            "state": ["all"],
            "head": [f"{OWNER}:{self.source.branch}"],
            "per_page": ["100"],
        }
        return response(200, self.records, self.history_links)

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        assert authorization == self.authorization
        assert path.startswith(API_RESOURCE)
        resource = path.removeprefix(API_RESOURCE)
        self.writes.append((resource, payload))
        if resource == "/git/blobs":
            return response(201, {"sha": OTHER if self.fault == "blob" else self.blob})
        if resource == "/git/trees":
            return response(201, {"sha": OTHER if self.fault == "tree" else self.tree})
        if resource == "/git/commits":
            parent = self.base
            if self.fault == "base_moved":
                self.base = OTHER
            return response(
                201,
                {
                    "sha": OTHER if self.fault == "commit" else self.source.commit,
                    "tree": {"sha": self.tree},
                    "parents": [{"sha": OTHER if self.fault == "parent" else parent}],
                },
            )
        if resource == "/git/refs":
            assert self.head is None
            self.head = OTHER if self.fault == "ref_moved" else self.source.commit
            if self.fault == "ref_lost":
                return None
            return response(201, reference(self.source.branch, self.source.commit))
        assert resource == "/pulls"
        if self.fault == "failed":
            return refused(503)
        item = self.draft()
        self.records.append(item)
        if self.fault == "lost":
            return None
        if self.fault == "wrong_bot":
            item["user"] = {"id": BOT_ID + 1, "type": "Bot", "login": BOT_LOGIN}
        if self.fault == "wrong_number":
            return response(201, {**item, "number": NUMBER + 1})
        return response(201, item)


async def prepare(root: Path) -> Simulation:
    home = root / "home"
    home.mkdir()
    remote, _, base = seeded_remote(root, home)
    repository = LocalCandidateRepository(
        repo="local",
        directory=remote,
        base_commit=base,
        path=FILE,
        search_path=os.get_exec_path(),
    )
    original = await repository.read_original()
    candidate = await repository.commit_verified(RUN, original, b"new\n")
    source = Source(
        repo="local",
        base_commit=base,
        commit=candidate.ref.commit,
        branch=BRANCH,
        path=FILE,
        diff_sha256=candidate.diff_sha256,
        replacement_sha256=candidate.replacement_sha256,
        approval_id="0" * 26,
        revision="1" * 64,
    )
    return Simulation(remote, source, home)


@asynccontextmanager
async def running(
    root: Path, *, wrong_ca: bool = False, simulation: Simulation | None = None
) -> AsyncGenerator[tuple[Simulation, Publisher]]:
    sim = simulation or await prepare(root)
    ca = create_authority(root)
    if wrong_ca:
        ca = create_authority(root / "home")
    with (
        github_host(sim, root / "server.pem") as host,
        TemporaryDirectory(dir=Path("/", "tmp").resolve()) as directory,
    ):
        socket_path = Path(directory) / "p.sock"
        config = root / "settings.json"
        config.write_bytes(
            canonical_bytes(
                {
                    "target": TARGET.model_dump(mode="json"),
                    "repo": sim.source.repo,
                    "directory": str(sim.published.root),
                    "base_commit": sim.base,
                    "path": sim.source.path,
                    "port": host.server_port,
                    "ca_file": str(ca.bundle),
                }
            )
        )
        async with launch(
            root, socket_path, config, TARGET, str(SCRIPT), "--simulate"
        ) as client:
            yield sim, client


@asynccontextmanager
async def launch(
    root: Path, socket_path: Path, config: Path, target: Target, *command: str
) -> AsyncGenerator[Publisher]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        *command,
        "--socket",
        socket_path,
        "--config",
        config,
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "TMPDIR": str(root),
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b"ready\n"
        yield Publisher(socket_path, target)
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            output, errors = await asyncio.wait_for(process.communicate(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        assert (process.returncode, output, errors) == (0, b"", b"")
        assert not socket_path.exists()


@pytest.mark.asyncio
async def test_publish_create_and_observe_one_exact_draft(tmp_path: Path) -> None:
    async with running(tmp_path) as (sim, client):
        identity: JsonObject = {
            "name": "Kora",
            "email": "kora@example.invalid",
            "date": "2000-01-01T00:00:00Z",
        }

        branch = await client.call("publish", sim.source)
        created = await client.call("create", sim.source)
        observed = await client.call("lookup", sim.source)

        assert (branch.status, branch.number, branch.account_id) == (
            "published",
            None,
            BOT_ID,
        )
        assert (created.status, created.number, created.account_id) == (
            "created",
            NUMBER,
            BOT_ID,
        )
        assert (observed.status, observed.number, observed.account_id) == (
            "observed",
            NUMBER,
            BOT_ID,
        )
        assert sim.head == sim.source.commit
        assert sim.writes == [
            ("/git/blobs", {"encoding": "base64", "content": "bmV3Cg=="}),
            (
                "/git/trees",
                {
                    "base_tree": sim.base_tree,
                    "tree": [
                        {
                            "mode": "100644",
                            "type": "blob",
                            "path": FILE,
                            "sha": sim.blob,
                        }
                    ],
                },
            ),
            (
                "/git/commits",
                {
                    "tree": sim.tree,
                    "parents": [sim.base],
                    "author": identity,
                    "committer": identity,
                    "message": f"Kora review local {RUN}\n",
                },
            ),
            ("/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": sim.source.commit}),
            (
                "/pulls",
                {
                    "title": "Review the verified local repair",
                    "body": "Review the code and test results before merging.",
                    "head": BRANCH,
                    "base": "main",
                    "draft": True,
                },
            ),
        ]


@pytest.mark.asyncio
async def test_rejects_wrong_admin_scope_and_tampered_git_evidence(
    tmp_path: Path,
) -> None:
    async with running(tmp_path) as (sim, client):
        targets = [
            TARGET.model_copy(update={field: value})
            for field, value in (
                ("owner", "other"),
                ("repository", "other"),
                ("repository_id", 1),
                ("base_branch", "other"),
                ("app_id", 1),
                ("installation_id", 1),
                ("bot_account_id", 1),
            )
        ]
        sources = [
            sim.source.model_copy(update={field: value})
            for field, value in (
                ("repo", "other"),
                ("path", "a.txt"),
                ("base_commit", OTHER),
                ("branch", "kora/review/" + "0" * 26),
                ("commit", OTHER),
                ("replacement_sha256", "0" * 64),
                ("diff_sha256", "0" * 64),
            )
        ]

        replies = [
            await Publisher(client.path, target).call("publish", sim.source)
            for target in targets
        ] + [await client.call("publish", source) for source in sources]

        assert all(
            (r.status, r.number, r.account_id) == ("refused", None, None)
            for r in replies
        )
        assert not sim.reads
        assert not sim.writes


async def send(path: Path, payload: bytes) -> bytes:
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            writer.write(payload)
            await writer.drain()
            writer.write_eof()
            return await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_one_strict_bounded_frame_per_connection(tmp_path: Path) -> None:
    async with running(tmp_path) as (sim, client):
        request: JsonObject = {
            "version": 1,
            "nonce": "1" * 32,
            "intent_sha256": intent_digest(TARGET, sim.source),
            "operation": "publish",
            "target": TARGET.model_dump(mode="json"),
            "source": sim.source.model_dump(mode="json"),
        }
        frame = canonical_bytes(request) + b"\n"
        limit = 16 * 1024
        padding = limit - len(frame)
        create = canonical_bytes({**request, "operation": "create"}) + b"\n"
        at_limit = create[:1] + b" " * (limit - len(create)) + create[1:]
        invalid = [
            frame[:-1],
            frame[:1] + b" " * (padding + 1) + frame[1:-1],
            frame[:1] + b" " * (padding + 1) + frame[1:],
            frame[:1] + b" " * (padding + 1 + limit) + frame[1:],
            frame + frame,
            frame + b" ",
            frame.replace(b"\n", b"\r\n"),
            b'{"version":1,' + frame[1:],
            b"\xff" + frame,
            frame[:1] + b" " * 16384 + frame[1:],
            frame.replace(b'"version":1', b'"version":true'),
            frame.replace(b'"app_id":10', b'"app_id":true'),
            frame.replace(b'"approval_id":"0', b'"approval_id":"A'),
            frame.replace(b'"revision":"1', b'"revision":"a'),
            frame.replace(b'"commit":', b'"title":"untrusted","commit":'),
            frame.replace(b'"publish"', b'"merge"'),
            b'{"title":"untrusted",' + frame[1:],
        ]

        responses = [await send(client.path, payload) for payload in invalid]
        refused_create = await send(client.path, at_limit)

        assert responses == [b""] * len(invalid)
        assert (
            refused_create
            == canonical_bytes(
                {
                    "version": 1,
                    "nonce": request["nonce"],
                    "intent_sha256": request["intent_sha256"],
                    "status": "refused",
                    "number": None,
                    "account_id": None,
                }
            )
            + b"\n"
        )
        assert not sim.reads
        assert not sim.writes


@pytest.mark.asyncio
async def test_untrusted_ca_blocks_even_history(tmp_path: Path) -> None:
    async with running(tmp_path, wrong_ca=True) as (sim, client):
        sim.records.append(sim.draft())

        lookup = await client.call("lookup", sim.source)

        assert (lookup.status, lookup.number, lookup.account_id) == (
            "unknown",
            None,
            None,
        )
        assert not sim.reads
        assert not sim.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "last"),
    [
        ("blob", "/git/blobs"),
        ("tree", "/git/trees"),
        ("parent", "/git/commits"),
        ("commit", "/git/commits"),
        ("base_moved", "/git/commits"),
        ("ref_moved", "/git/refs"),
        ("ref_lost", "/git/refs"),
    ],
)
async def test_no_publication_proof_or_retry_after_uncertainty(
    tmp_path: Path, fault: str, last: str
) -> None:
    async with running(tmp_path) as (sim, client):
        sim.fault = fault
        sequence = ["/git/blobs", "/git/trees", "/git/commits", "/git/refs"]

        initial = await client.call("publish", sim.source)
        repeated = await client.call("publish", sim.source)
        create = await client.call("create", sim.source)

        assert all(
            (r.status, r.number, r.account_id) == ("unknown", None, None)
            for r in (initial, repeated, create)
        )
        assert [path for path, _ in sim.writes] == sequence[: sequence.index(last) + 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "outcome"),
    [
        ("lost", "observed"),
        ("failed", "unknown"),
        ("wrong_bot", "unknown"),
        ("wrong_number", "observed"),
    ],
)
async def test_unknown_create_only_reconciles_through_history(
    tmp_path: Path, fault: str, outcome: str
) -> None:
    async with running(tmp_path) as (sim, client):
        assert (await client.call("publish", sim.source)).status == "published"
        before = len(sim.writes)
        sim.fault = fault

        first = await client.call("create", sim.source)
        duplicate = await client.call("create", sim.source)
        lookup = await client.call("lookup", sim.source)

        assert all(
            (r.status, r.number, r.account_id) == ("unknown", None, None)
            for r in (first, duplicate)
        )
        assert lookup.status == outcome
        assert lookup.number == (NUMBER if outcome == "observed" else None)
        assert lookup.account_id == (BOT_ID if outcome == "observed" else None)
        assert [path for path, _ in sim.writes[before:]] == ["/pulls"]


@pytest.mark.asyncio
async def test_no_write_on_wrong_repo_moved_or_existing_ref(tmp_path: Path) -> None:
    async with running(tmp_path) as (sim, client):
        source = sim.source
        sim.head = source.commit

        unowned = await client.call("create", source)
        unowned_reads = sim.take_reads()
        existing = await client.call("publish", source)
        existing_reads = sim.take_reads()
        sim.head = None
        sim.base = OTHER
        wrong_base = await client.call("publish", source)
        wrong_base_reads = sim.take_reads()
        sim.base = source.base_commit
        sim.repo_id = REPOSITORY_ID + 1
        wrong_repository = await client.call("publish", source)
        wrong_repository_reads = sim.take_reads()

        assert not unowned_reads
        assert existing_reads == [
            "",
            "/pulls",
            "/git/ref/heads/main",
            "/git/ref/heads/" + source.branch,
        ]
        assert wrong_base_reads == ["", "/pulls", "/git/ref/heads/main"]
        assert wrong_repository_reads == [""]
        assert unowned.status == "refused"
        assert all(
            r.status == "unknown" for r in (existing, wrong_base, wrong_repository)
        )
        assert not sim.writes


@pytest.mark.asyncio
async def test_create_rechecks_missing_or_moved_refs(tmp_path: Path) -> None:
    async with running(tmp_path) as (sim, client):
        source = sim.source
        assert (await client.call("publish", source)).status == "published"
        before = list(sim.writes)
        sim.reads.clear()

        sim.head = None
        missing = await client.call("create", source)
        missing_reads = sim.take_reads()
        sim.head = OTHER
        moved = await client.call("create", source)
        moved_reads = sim.take_reads()
        sim.head = source.commit
        sim.base = OTHER
        wrong_base = await client.call("create", source)
        wrong_base_reads = sim.take_reads()
        sim.base = source.base_commit
        sim.repo_id = REPOSITORY_ID + 1
        wrong_repository = await client.call("create", source)
        wrong_repository_reads = sim.take_reads()

        assert all(
            r.status == "unknown"
            for r in (missing, moved, wrong_base, wrong_repository)
        )
        assert (
            missing_reads
            == moved_reads
            == ["", "/pulls", "/git/ref/heads/main", "/git/ref/heads/" + source.branch]
        )
        assert wrong_base_reads == ["", "/pulls", "/git/ref/heads/main"]
        assert wrong_repository_reads == [""]
        assert sim.writes == before


@pytest.mark.asyncio
async def test_ambiguous_or_closed_history_blocks_creation(tmp_path: Path) -> None:
    async with running(tmp_path) as (sim, client):
        draft = sim.draft()
        cases: list[list[JsonObject]] = [
            [draft, draft],
            [{**draft, "state": "closed"}],
            [{**draft, "draft": False}],
            [{**draft, "merged_at": "2026-01-01T00:00:00Z"}],
            [{**draft, "number": True}],
            [{**draft, "number": 2**31}],
            [{**draft, "user": {"id": BOT_ID, "type": "User", "login": "someone"}}],
        ]
        for side in ("base", "head"):
            ref = draft[side]
            assert isinstance(ref, dict)
            cases.extend(
                [
                    [{**draft, side: {**ref, "repo": {"id": REPOSITORY_ID + 1}}}],
                    [{**draft, side: {**ref, "ref": "other"}}],
                    [{**draft, side: {**ref, "sha": OTHER}}],
                ]
            )
        sim.records = [{**draft, "state": "closed"}]

        blocked = await client.call("publish", sim.source)
        sim.records = []
        published = await client.call("publish", sim.source)
        results: list[str] = []
        for records in cases:
            sim.records = records
            results.append((await client.call("lookup", sim.source)).status)
            results.append((await client.call("create", sim.source)).status)
        sim.records = []
        sim.history_links = ('</pulls?page=2>; rel="next"',)
        incomplete = await client.call("create", sim.source)
        sim.records = [draft]
        ambiguous = await client.call("lookup", sim.source)

        assert blocked.status == "refused"
        assert published.status == "published"
        assert results == ["unknown", "refused"] * len(cases)
        assert incomplete.status == ambiguous.status == "unknown"
        assert not [path for path, _ in sim.writes if path == "/pulls"]


@pytest.mark.asyncio
async def test_published_branch_cannot_change_approval_or_revision(
    tmp_path: Path,
) -> None:
    async with running(tmp_path) as (sim, client):
        published = await client.call("publish", sim.source)
        altered = sim.source.model_copy(update={"approval_id": "1" * 26})
        revised = sim.source.model_copy(update={"revision": "2" * 64})

        wrong_approval = await client.call("create", altered)
        wrong_revision = await client.call("create", revised)
        valid = await client.call("create", sim.source)
        wrong_lookup = await client.call("lookup", altered)

        assert published.status == "published"
        assert (
            wrong_approval.status
            == wrong_revision.status
            == wrong_lookup.status
            == "refused"
        )
        assert valid.status == "created"
        assert len(sim.records) == 1


async def rejected_start(
    root: Path, config: Path, socket_path: Path, *mode: str
) -> int:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        SCRIPT,
        *mode,
        "--config",
        config,
        "--socket",
        socket_path,
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "TMPDIR": str(root),
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, errors = await asyncio.wait_for(process.communicate(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert not out
    assert not socket_path.exists()
    assert process.returncode in (1, 2)
    if process.returncode == 1:
        assert errors == b"Publisher configuration or socket unavailable.\n"
    return process.returncode


@pytest.mark.asyncio
async def test_cli_requires_one_matching_mode_and_refuses_credentials(
    tmp_path: Path,
) -> None:
    async with running(tmp_path) as (sim, client):
        config = tmp_path / "settings.json"
        valid = config.read_bytes()
        extra = client.path.with_name("other.sock")

        absent = await rejected_start(tmp_path, config, extra)
        both = await rejected_start(tmp_path, config, extra, "--github", "--simulate")
        wrong = await rejected_start(tmp_path, config, extra, "--github")
        config.write_bytes(b'{"token":"user-value",' + valid[1:])
        secret = await rejected_start(tmp_path, config, extra, "--simulate")
        config.write_bytes(valid.replace(b'"simulation"', b'"github"'))
        mismatch = await rejected_start(tmp_path, config, extra, "--simulate")

        assert (absent, both, wrong, secret, mismatch) == (2, 2, 1, 1, 1)
        assert client.path.is_socket()
        assert not sim.reads
        assert not sim.writes
