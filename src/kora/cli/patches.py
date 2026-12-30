import os
import re
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import invalid_argument, safe_text
from kora.client import KoraClient, SavedRunPatches
from kora.client.run_patches import OFFSET_ISSUE, patch_issue
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.models.run_patches import PatchSummary, RunPatchesQuery
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.patches.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora patches finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def format_patches(result: SavedRunPatches | PatchSummary) -> str:
    if isinstance(result, PatchSummary):
        if result.empty:
            return "No changes. Saved an empty patch."
        return f"Saved {result.size_bytes} bytes. SHA-256 {result.sha256}"
    lines: list[str] = []
    for item in result.response.items:
        size = "No changes" if item.empty else f"{item.size_bytes} bytes"
        lines.append(
            f"{item.attempt_id}  {safe_text(item.node_path)}  {item.availability}  "
            f"{size}  base={item.base_rev}  sha256={item.sha256}"
        )
    return "\n".join(lines) if lines else "No patches."


def _save(directory: int, name: str, data: bytes) -> None:
    stage = f".kora-patch-{uuid4().hex}"
    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        os.link(
            stage,
            name,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
    finally:
        os.unlink(stage, dir_fd=directory)


async def download_patch(
    client: KoraClient, namespace: str, run_id: str, attempt: str, output: Path
) -> PatchSummary:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as scope:
        root = output.anchor or "."
        directory = os.open(root, flags)
        scope.callback(os.close, directory)
        for part in output.parent.relative_to(root).parts:
            directory = os.open(part, flags, dir_fd=directory)
            scope.callback(os.close, directory)
        try:
            os.stat(output.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError
        patch = await client.download_run_patch(namespace, run_id, attempt_id=attempt)
        _save(directory, output.name, patch.data)
        return patch.summary


def patches_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    attempt: str | None,
    output: Path | None,
    offset: str | None,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)
    check_namespace(namespace, as_json)
    if output is not None:
        if attempt is None or offset is not None:
            invalid_argument(
                "Use --output with --attempt and without --offset.", as_json
            )
        if not output.name:
            invalid_argument("Choose a new file for --output.", as_json)
    if offset is not None and (attempt is None or not as_json):
        invalid_argument("Use --offset with --attempt and --json.", as_json)
    if attempt is not None and output is None and offset is None:
        invalid_argument(
            "Choose --output or --offset with --json for --attempt.", as_json
        )
    start = 0 if output is not None else None
    if offset is not None:
        if not re.fullmatch(r"0|[1-9][0-9]{0,6}", offset):
            invalid_argument(
                OFFSET_ISSUE.message, as_json, details=OFFSET_ISSUE.details
            )
        start = int(offset)
    try:
        query = RunPatchesQuery(attempt_id=attempt, offset=start)
    except ValidationError as error:
        issue = patch_issue(error)
        invalid_argument(issue.message, as_json, details=issue.details)

    async def call() -> SavedRunPatches | PatchSummary:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if output is not None and query.attempt_id is not None:
                try:
                    return await download_patch(
                        client, ns, run_id, query.attempt_id, output
                    )
                except FileExistsError:
                    invalid_argument(
                        "The output file already exists.", as_json, exit_code=1
                    )
                except OSError:
                    invalid_argument(
                        "Cannot save the patch. Choose a new file in a "
                        "writable directory without symlinks.",
                        as_json,
                        exit_code=1,
                    )
            return await client.list_run_patches(
                ns, run_id, attempt_id=query.attempt_id, offset=query.offset
            )

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        format_patches,
        lambda result: (
            result.document
            if isinstance(result, SavedRunPatches)
            else result.model_dump(mode="json")
        ),
    )
