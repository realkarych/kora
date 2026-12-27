import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from kora.db.identifiers import is_identifier
from kora.db.types import canonical_json
from kora.engine.bound_approval import MAX_FORM_BYTES
from kora.engine.repair_plan import (
    CheckedChange,
    DraftPublisher,
    RepairPlan,
    review_form,
)
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.vcs.git.local_candidate import (
    LocalCandidateError,
    LocalCandidateRepository,
)
from kora.standalone.repair_check import RepairCheck, RepairCheckRefused
from kora.standalone.repair_publisher import configured_publisher


def repair_key(version: str, repo: str, base: str, path: str, check: str) -> str:
    request: JsonObject = {
        "graph_version": version,
        "repo": repo,
        "base_commit": base,
        "path": path,
        "check_sha256": check,
    }
    return "repair-" + sha256(canonical_bytes(request)).hexdigest()


@dataclass(slots=True, repr=False)
class LocalRepair:
    repository: LocalCandidateRepository
    checker: RepairCheck
    publisher: DraftPublisher | None = None
    busy: bool = False

    async def reproduce(self) -> bool:
        if self.busy:
            return False
        self.busy = True
        try:
            original = await self.repository.read_original()
            await self.checker.check(original=original.content, proposal=None)
            return True
        except (LocalCandidateError, RepairCheckRefused, TimeoutError):
            return False
        finally:
            self.busy = False

    async def verify(
        self, run_id: str, proposal: bytes, question: str
    ) -> CheckedChange | ErrorClass | None:
        if self.busy:
            raise LocalCandidateError("verification_busy")
        self.busy = True
        try:
            async with asyncio.timeout(10):
                original = await self.repository.read_original()
                before = await self.checker.check(
                    original=original.content, proposal=None
                )
                after = await self.checker.check(
                    original=original.content, proposal=proposal
                )
                if after.replacement is None:
                    return None

                def fits(diff: str) -> bool:
                    form = review_form(
                        question, diff, before.report, after.report, self.publisher
                    )
                    return len(canonical_json(form).encode()) <= MAX_FORM_BYTES

                candidate = await self.repository.commit_verified(
                    run_id,
                    original,
                    after.replacement,
                    allow_diff=fits,
                    stage_only=True,
                )

                async def attach() -> None:
                    try:
                        async with asyncio.timeout(3):
                            await self.repository.attach(candidate)
                    except (LocalCandidateError, TimeoutError):
                        raise LocalCandidateError("review_ref_unavailable") from None

                return CheckedChange(
                    candidate.ref,
                    candidate.diff.decode(),
                    before.report,
                    after.report,
                    candidate.original_sha256,
                    candidate.replacement_sha256,
                    attach,
                )
        except RepairCheckRefused as refusal:
            if refusal.reason in ("not_reproduced", "rejected", "invalid_input"):
                return None
            return ErrorClass.INFRASTRUCTURE
        except (LocalCandidateError, TimeoutError, UnicodeDecodeError):
            return ErrorClass.INFRASTRUCTURE
        finally:
            self.busy = False


def read_repair(
    raw: str,
    repositories: Mapping[str, str],
    search: Sequence[str],
    *,
    publication: str | None = None,
) -> RepairPlan:
    config = decode_strict_json(raw.encode(), 16_384, 1)
    if not isinstance(config, dict) or config.keys() != {
        "graph_version",
        "repo",
        "base_commit",
        "path",
        "check_socket",
        "check_sha256",
    }:
        raise ValueError("invalid repair settings")
    version, repo, base, path, endpoint, digest = (
        config["graph_version"],
        config["repo"],
        config["base_commit"],
        config["path"],
        config["check_socket"],
        config["check_sha256"],
    )
    if (
        not isinstance(version, str)
        or not version.startswith("gv_")
        or not is_identifier(version[3:])
        or not isinstance(repo, str)
        or repo not in repositories
        or not isinstance(base, str)
        or not isinstance(path, str)
        or not isinstance(endpoint, str)
        or not isinstance(digest, str)
    ):
        raise ValueError("invalid repair settings")
    repository = LocalCandidateRepository(
        repo=repo,
        directory=Path(repositories[repo]),
        base_commit=base,
        path=path,
        search_path=search,
    )
    checker = RepairCheck(Path(endpoint), digest)
    publisher = None
    if publication is not None:
        if len(base) != 40:
            raise ValueError("invalid publication base")
        publisher = configured_publisher(publication, checker.path)
    local = LocalRepair(repository, checker, publisher)
    return RepairPlan(
        version[3:],
        repo,
        base,
        path,
        digest,
        repair_key(version, repo, base, path, digest),
        local.reproduce,
        local.verify,
        publisher,
    )
