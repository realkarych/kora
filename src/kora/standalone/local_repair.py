import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import Field, StrictInt

from kora.db.identifiers import is_identifier
from kora.db.types import canonical_json
from kora.engine.bound_approval import MAX_FORM_BYTES
from kora.engine.repair_plan import (
    CheckedChange,
    DraftPublisher,
    RepairPlan,
    repair_delivery,
    review_form,
)
from kora.engine.repair_plan import repair_key as repair_key
from kora.engine.start_records import StartRecord, StoredIdentifier
from kora.engine.webhook_start import webhook_key
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.vcs.git.local_candidate import (
    LocalCandidateError,
    LocalCandidateRepository,
)
from kora.standalone.repair_check import RepairCheck, RepairCheckRefused
from kora.standalone.repair_publisher import configured_publisher

GitHubId = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]


class RepairLabel(StartRecord):
    binding_id: StoredIdentifier
    owner_id: StoredIdentifier
    repository_id: GitHubId
    issue_id: GitHubId
    issue_number: GitHubId
    sender_id: GitHubId
    run_id: GitHubId
    attempt: GitHubId

    def request(self) -> JsonObject:
        return {
            name: str(value) for name, value in self.model_dump(mode="json").items()
        }


def read_label(raw: str) -> RepairLabel:
    return RepairLabel.model_validate(decode_strict_json(raw.encode(), 4096, 1))


def label_delivery(key: str, label: RepairLabel) -> str:
    return repair_delivery(key, label.model_dump(mode="json"))


@dataclass(slots=True, repr=False)
class LocalRepair:
    repository: LocalCandidateRepository
    checker: RepairCheck
    publisher: DraftPublisher | None = None
    label: RepairLabel | None = None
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
                        question,
                        diff,
                        before.report,
                        after.report,
                        self.publisher,
                        self.label,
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
    label: str | None = None,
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
    key = repair_key(version, repo, base, path, digest)
    request = None
    if label is not None:
        request = read_label(label)
        if (
            repo != "checkout"
            or len(base) != 40
            or path != "tests/test_checkout.py"
            or publisher is not None
            and publisher.destination["repository_id"] != str(request.repository_id)
        ):
            raise ValueError("invalid repair label")
        key = webhook_key(request.binding_id, label_delivery(key, request))
    local = LocalRepair(repository, checker, publisher, request)
    return RepairPlan(
        version[3:],
        repo,
        base,
        path,
        digest,
        key,
        local.reproduce,
        local.verify,
        publisher,
        request,
    )
