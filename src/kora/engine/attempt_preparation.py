from pydantic import MISSING, TypeAdapter

from kora.db.claim_source_values import prepare_claim_sources
from kora.db.claim_sources import ClaimSourceBinding, ClaimSourceReadLimits
from kora.db.claim_sources_v1 import SOURCE_FIELDS
from kora.db.run_input_reads import RunInputField
from kora.engine.attempt_admission import PreparedAttemptAdmission
from kora.engine.attempt_inputs import prepare_attempt_inputs, split_attempt_inputs
from kora.engine.attempt_preparation_budget import (
    AttemptPreparationLimits,
    admit_attempt_preparation,
)
from kora.engine.attempt_publication import PublishedInput
from kora.engine.claim_material import ClaimRuntimeSelection, prepare_claim_material
from kora.engine.claim_timing import prepare_claim_timeout
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_types import read_document
from kora.engine.namespace_policy import NamespacePolicyConfiguration
from kora.engine.readiness import PreparedReadiness
from kora.engine.run_input_reads import ReadRunInput
from kora.engine.run_input_values import decode_run_input_value
from kora.engine.start_facts import declares_agent_secrets
from kora.engine.start_records import MAX_PARAMS_BYTES
from kora.engine.team_execution import supported_attempt_policy, supported_tools
from kora.ir.agent_secrets import NamespaceSecretPolicy, agent_secret_findings
from kora.ir.config import AgentConfig, CommandConfig
from kora.ir.cost import PriceRevision
from kora.ir.deployment_checks import DeploymentSelection, installation_findings
from kora.ir.graph_json import TextBudget
from kora.ir.json import JsonObject
from kora.ir.personal_dag import supported_dag
from kora.ir.personal_extensions import Signal, WorkerStep
from kora.observability.errors import raise_safe
from kora.protocols.identity import Identifier
from kora.protocols.worker_claim_policy import prepare_claim_policy
from kora.protocols.worker_claim_wire import ClaimWireRejected

IDENTIFIER: TypeAdapter[str] = TypeAdapter(Identifier)


def _compatible(
    checked: CheckedExecutionContract,
    policy: JsonObject,
    installation: DeploymentSelection,
) -> bool:
    document = read_document(
        checked.canonical_ir, TextBudget(len(checked.canonical_ir))
    )
    if (
        declares_agent_secrets(document)
        or not installation_findings(document, installation).valid
        or not supported_attempt_policy(policy, installed_team=installation.team_agent)
        or document.runtime.protected_paths not in (MISSING, ())
    ):
        raise ClaimWireRejected()
    secret_policy = NamespaceSecretPolicy(
        policy.get("allow_unenforced_agent_secrets") is True,
        policy.get("require_network_enforcement") is True,
    )
    if not agent_secret_findings(
        document, {installation.runtime_name: installation.runtime}, secret_policy
    ).valid:
        raise ClaimWireRejected()
    bodies = document.graph.subgraphs
    for node in (
        node
        for graph in (document.graph, *(() if bodies is MISSING else bodies.values()))
        for node in graph.nodes.values()
    ):
        config = node.config
        if not isinstance(config, AgentConfig | CommandConfig):
            continue
        if node.protected_paths not in (MISSING, ()) or (
            config.network_policy is not MISSING
            and not installation.runtime.enforces_network_policy
        ):
            raise ClaimWireRejected()
        if isinstance(config, AgentConfig) and not supported_tools(config.tool_policy):
            raise ClaimWireRejected()
    return installation.supports_dag and supported_dag(document.graph)


def prepare_attempt_admission(
    checked: CheckedExecutionContract,
    readiness: PreparedReadiness,
    params: ReadRunInput | bytes,
    binding: ClaimSourceBinding,
    price: PriceRevision,
    policy: NamespacePolicyConfiguration,
    selection: ClaimRuntimeSelection,
    installation: DeploymentSelection,
    *,
    sources: ClaimSourceReadLimits,
    limits: AttemptPreparationLimits,
    published: dict[str, PublishedInput] | None = None,
) -> PreparedAttemptAdmission:
    try:
        scope, pin = checked.scope, checked.pin
        node = next(
            (
                node
                for node in readiness.nodes
                if node.instance_path == binding.node_path
            ),
            None,
        )
        if (
            not readiness.matches(scope, pin)
            or node is None
            or node.body != binding.body
            or node.kind not in ("agent", "command")
            or (isinstance(params, ReadRunInput) and params.binding != binding.run)
            or policy.namespace_id != scope.namespace_id
            or price.id != binding.price_table_id
            or not 1 <= len(binding.node_path) <= 1024
            or any(not "!" <= character <= "~" for character in binding.node_path)
        ):
            raise ClaimWireRejected()
        admit_attempt_preparation(
            checked, limits, node.inputs, reconstruct_params=isinstance(params, bytes)
        )
        if isinstance(params, bytes):
            params = ReadRunInput(
                binding.run,
                RunInputField.PARAMS,
                decode_run_input_value(params, max_bytes=MAX_PARAMS_BYTES),
            )
        if any(
            entry.producer != "$params" and entry.producer not in node.predecessors
            for entry in node.inputs
        ):
            raise ClaimWireRejected()
        for identifier in (
            binding.run.namespace_id,
            binding.run.run_id,
            binding.attempt_id,
            selection.runtime,
        ):
            IDENTIFIER.validate_python(identifier)
        value = policy.value()
        general = _compatible(checked, value, installation)
        artifacts, parameters = split_attempt_inputs(
            node.declared_inputs(), params, personal_dag=general
        )
        available = published or {}
        versions: dict[str, str | None] = dict.fromkeys(artifacts)
        versions.update((name, item.version_id) for name, item in available.items())
        inputs = prepare_attempt_inputs(artifacts, versions)
        material = prepare_claim_material(
            checked,
            params,
            binding.node_path,
            inputs.claim_map() | parameters,
            price,
            selection,
            body=binding.body,
        )
        if (
            isinstance(material.extension, WorkerStep)
            and material.extension.secrets
            and value.get("require_network_enforcement") is True
        ):
            raise ClaimWireRejected()
        if material.published_inputs != tuple(available.values()):
            raise ClaimWireRejected()
        prepare_claim_policy(value, policy.revision, material.node_policy)
        prepared_sources = prepare_claim_sources(
            {
                name: inputs.storage if name == "input_bindings" else None
                for name in SOURCE_FIELDS
            },
            dict(zip(SOURCE_FIELDS, sources.fields, strict=True)),
        )
        return PreparedAttemptAdmission(
            binding,
            pin,
            node,
            selection.runtime,
            policy.revision,
            prepared_sources,
            tuple(
                predecessor
                for predecessor in readiness.nodes
                if predecessor.path in node.predecessors
            ),
            tuple(
                path
                for path in node.predecessors
                if any(
                    entry.producer == path and entry.name not in available
                    for entry in node.inputs
                )
            ),
            prepare_claim_timeout(material.run_timeout),
            prepare_claim_timeout(material.attempt_timeout),
            material.published_inputs,
            material.gates,
            material.body_timeout,
            draft=general and bool(artifacts),
            signal=material.extension
            if isinstance(material.extension, Signal)
            else None,
        )
    except (ValueError, TypeError, RecursionError, OverflowError):
        del checked, readiness, params, binding, price, policy, selection, installation
        raise_safe(ClaimWireRejected())
