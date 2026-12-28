import asyncio
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from kora.client.extension_files import MODULE_BYTES, SECRET_BYTES, binding_file
from kora.ir.json import JsonObject
from kora.ir.personal_extensions import Module, WorkerStep
from kora.ir.structured_json import (
    StructuredOutputValidationError,
    decode_json,
    encode_snapshot,
)
from kora.models.worker_claims import WorkerClaim
from kora.observability import SecretAdmissionError, current_diagnostics
from kora.plugins.harness.codex.personal_closure import PersonalClosure
from kora.protocols.secret_patterns import SecretMatcher
from kora.protocols.secret_value import (
    SecretRevealRefused,
    SecretScope,
    encode_step_request,
)
from kora.runner.filesystem import (
    FilesystemError,
    open_local_directory,
    read_private_file,
)
from kora.standalone.report_process import ReportInvalid, ReportProcessError, run_report


def prepare_module(
    root: Path, claim: WorkerClaim, spec: Module, inputs: JsonObject, scope: SecretScope
) -> tuple[bytes, bytes, SecretMatcher]:
    version, node = claim.execution_context.graph_version_id, claim.node_path
    with closing(open_local_directory(root)) as directory:
        source = read_private_file(
            directory, binding_file(version, node, None), MODULE_BYTES
        )
        if sha256(source).hexdigest() != spec.sha256:
            raise ValueError("module pin mismatch")
        source.decode()
        values = {
            alias: scope.admit(
                read_private_file(
                    directory, binding_file(version, node, alias), SECRET_BYTES
                ).decode()
            )
            for alias in (spec.secrets if isinstance(spec, WorkerStep) else ())
        }
    matcher = SecretMatcher(scope.result_spellings())
    if matcher.hits(encode_snapshot(inputs)):
        raise ValueError("unsafe step input")
    key = sha256(
        encode_snapshot(
            [
                "kora.personal.step.v1",
                claim.namespace_id,
                version,
                claim.run_id,
                node,
                spec.sha256,
            ]
        )
    ).hexdigest()
    return (
        source,
        encode_step_request(inputs, key, frozenset(values), scope, values),
        matcher,
    )


async def run_module(
    root: Path,
    claim: WorkerClaim,
    spec: Module,
    inputs: JsonObject,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure,
) -> bytes:
    scope = SecretScope(current_diagnostics())
    try:
        try:
            source, payload, matcher = await asyncio.to_thread(
                prepare_module, root, claim, spec, inputs, scope
            )
        except (
            FilesystemError,
            OSError,
            ValueError,
            SecretAdmissionError,
            SecretRevealRefused,
            StructuredOutputValidationError,
        ):
            raise ReportProcessError() from None
        raw = await run_report(
            payload=payload,
            builtin=True,
            deadline=deadline,
            stop=stop,
            closure=closure,
            module_source=source,
        )
        try:
            checked = encode_snapshot(decode_json(raw))
        except StructuredOutputValidationError:
            raise ReportInvalid() from None
        if matcher.hits(raw) or matcher.hits(checked):
            raise ReportInvalid()
        return checked
    finally:
        scope.release()
