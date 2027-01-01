import pytest
from typer.core import TyperGroup
from typer.main import get_command

from kora.__main__ import compose_application
from kora.conformance.capture import Capture
from kora.models.runs import TriggerRequest
from tests.api.support import api_capture
from tests.client.test_argument_guidance import local_clients
from tests.engine.graph_output_cases import child

__all__ = ["api_capture"]


@pytest.mark.asyncio
async def test_registered_commands_match_operating_tool_inputs(
    api_capture: Capture,
) -> None:
    app = compose_application({}, api_capture.diagnostics)
    aliases = {
        "--param": "params",
        "--rotation-target": "rotation_target_id",
        "--misfire-grace": "misfire_grace_seconds",
    }

    root = get_command(app)
    async with local_clients() as (_, session):
        response = await session.request("tools/list", {})

    assert isinstance(root, TyperGroup)
    tools = child(response, "result")["tools"]
    assert isinstance(tools, list)
    schemas = {
        str(item["name"]): child(item, "inputSchema")
        for item in tools
        if isinstance(item, dict)
    }
    assert len(schemas) == len(tools)
    trigger = schemas["kora_trigger"]
    assert trigger["required"] == ["namespace", "graph"]
    assert trigger["additionalProperties"] is False
    properties = child(trigger, "properties")
    assert set(properties) == {
        "namespace",
        "graph",
        "idempotency_key",
        *TriggerRequest.model_fields,
    }
    types = {"params": "object", "allow_unenforced_secrets": "boolean"}
    for field in properties:
        assert child(properties, field)["type"] == types.get(field, "string")
    params = root.commands["trigger"].params
    assert [p.name for p in params if p.required] == ["graph"]
    assert [p.opts for p in params if p.multiple] == [["--param"]]
    for name in ("trigger", "schedule", "webhook"):
        options = {flag for param in root.commands[name].params for flag in param.opts}
        local = {"--json"}
        if name == "trigger":
            local.update({"--state-dir", "--wait", "--timeout"})
        assert local <= options
        fields = {
            aliases.get(flag, flag.removeprefix("--").replace("-", "_"))
            for flag in options - local
        }
        assert fields == set(child(schemas[f"kora_{name}"], "properties"))

    admin = root.commands["admin"]
    assert isinstance(admin, TyperGroup)
    assert set(admin.commands) == {
        name.removeprefix("kora_admin_")
        for name in schemas
        if name.startswith("kora_admin_")
    }
    for name, group in admin.commands.items():
        assert isinstance(group, TyperGroup)
        properties = child(schemas[f"kora_admin_{name}"], "properties")
        action = child(properties, "action")
        choices = action["enum"] if "enum" in action else [action["const"]]
        assert isinstance(choices, list)
        assert set(group.commands) == set(choices)
        arguments = {
            param.name
            for command in group.commands.values()
            for param in command.params
        }
        assert arguments - {"as_json"} == properties.keys() - {"action"}
