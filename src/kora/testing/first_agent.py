import re
from hashlib import sha256
from typing import Final

from kora.observability import ProcessDiagnostics
from kora.plugins.harness.fake import FakeHarness
from kora.plugins.runtime.local.installation import InstallationConfiguration
from kora.protocols.first_agent import FirstAgentInputs, FirstAgentMismatch
from kora.protocols.harness import SessionSpec
from kora.protocols.vcs import WorkspaceRef, WorkspaceTarget
from kora.testing.runner import testing_sources

SCRIPT_SIZE: Final = 1150
SCRIPT_SHA256: Final = (
    "1e96d7a7b8bcae47d7a71ad01a67668f5d5e6d66653d68feebfa96529e9ed280"
)


def build_first_agent_spec(
    inputs: FirstAgentInputs,
    script: bytes,
    workspace: WorkspaceRef,
    *,
    seed_commit: str,
    diagnostics: ProcessDiagnostics,
) -> SessionSpec:
    if (
        len(script) != SCRIPT_SIZE
        or sha256(script).hexdigest() != SCRIPT_SHA256
        or workspace.attempt_id != inputs.history.attempt_id
        or workspace.repo != "local"
        or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", seed_commit)
        or workspace.commit != seed_commit
        or workspace.base_commit != seed_commit
    ):
        raise FirstAgentMismatch()
    sources = testing_sources(diagnostics, InstallationConfiguration.empty())
    if sources.scripts is None:
        raise FirstAgentMismatch()
    sources.scripts.verified(script)
    hosted = sources.resolver.resolve(inputs.execution, workspace)
    adapter = hosted.adapter
    if (
        not isinstance(adapter, FakeHarness)
        or adapter.name != "fake"
        or adapter.installed_version() != "fake-1"
    ):
        raise FirstAgentMismatch()
    spec = adapter.build_session_spec(
        inputs.config(),
        WorkspaceTarget(root=workspace.root, host_path=workspace.root),
        None,
        inputs=inputs.session,
    )
    inputs.check_spec(spec)
    return spec
