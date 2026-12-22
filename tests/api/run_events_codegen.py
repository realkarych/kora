import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

from kora.api.routes import RouteName
from kora.ir.json import JsonObject, JsonValue, parse_json_object

WEB_ROOT: Path = Path(__file__).resolve().parents[2] / "web"
SCHEMA_INPUT: Path = WEB_ROOT / "openapi/run-events.openapi.json"
GENERATED_OUTPUT: Path = WEB_ROOT / "src/api/generated/run-events"
SCHEMA_REFERENCE_PREFIX = "#/components/schemas/"


def schema_object(value: JsonValue) -> JsonObject:
    assert isinstance(value, dict)
    return value


def schema_references(value: JsonValue) -> Iterator[str]:
    if isinstance(value, dict):
        if "$ref" in value:
            reference = value["$ref"]
            assert isinstance(reference, str)
            assert reference.startswith(SCHEMA_REFERENCE_PREFIX)
            yield reference.removeprefix(SCHEMA_REFERENCE_PREFIX)
        for child in value.values():
            yield from schema_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from schema_references(child)


def project_run_events_schema(installed_schema: bytes, graph_schema: bytes) -> bytes:
    document = parse_json_object(json.loads(installed_schema))
    operation_path = RouteName.RUN_EVENTS.value
    paths = schema_object(document["paths"])
    path_item = schema_object(paths[operation_path])
    operation = schema_object(path_item["get"])
    assert operation["operationId"] == "list_run_events"
    inputs_path = RouteName.RUN_INPUTS.value
    inputs_get = schema_object(schema_object(paths[inputs_path])["get"])
    assert inputs_get["operationId"] == "get_run_inputs"
    session_path = RouteName.CURRENT_SESSION.value
    session_get = schema_object(schema_object(paths[session_path])["get"])
    assert session_get["operationId"] == "read_current_session"
    graphs = parse_json_object(json.loads(graph_schema))
    graph_paths = schema_object(graphs["paths"])
    launchable = schema_object(
        schema_object(graph_paths[RouteName.LAUNCHABLE_GRAPHS])["get"]
    )
    details = schema_object(
        schema_object(graph_paths[RouteName.LAUNCHABLE_GRAPH])["get"]
    )
    topology = schema_object(
        schema_object(graph_paths[RouteName.GRAPH_TOPOLOGY])["get"]
    )
    assert topology["operationId"] == "get_graph_topology"
    assert launchable["operationId"] == "list_launchable_graphs"
    assert details["operationId"] == "get_launchable_graph"
    for selected in (operation, inputs_get, session_get, launchable, details, topology):
        responses = schema_object(selected["responses"])
        validation_response = schema_object(responses["422"])
        if validation_response.get("description") == "Unprocessable Content":
            validation_response["description"] = "Unprocessable Entity"
    path_metadata = {"parameters", "servers", "summary", "description"}
    selected_path = {key: path_item[key] for key in path_metadata & path_item.keys()}
    selected_path["get"] = operation
    schemas = schema_object(schema_object(document["components"])["schemas"])
    for name, schema in schema_object(
        schema_object(graphs["components"])["schemas"]
    ).items():
        if name in schemas:
            assert schemas[name] == schema
        else:
            schemas[name] = schema
    referenced: JsonObject = {}
    selected_paths: JsonObject = {
        operation_path: selected_path,
        inputs_path: {"get": inputs_get},
        session_path: {"get": session_get},
        RouteName.LAUNCHABLE_GRAPHS.value: {"get": launchable},
        RouteName.LAUNCHABLE_GRAPH.value: {"get": details},
        RouteName.GRAPH_TOPOLOGY.value: {"get": topology},
    }
    pending = set(schema_references(selected_paths))
    while pending:
        name = pending.pop()
        schema = schemas[name]
        referenced[name] = schema
        pending.update(set(schema_references(schema)) - referenced.keys())
    selected_document = {
        key: value
        for key, value in document.items()
        if key not in {"paths", "components"}
    }
    selected_document["paths"] = selected_paths
    selected_document["components"] = {
        "schemas": referenced,
        "securitySchemes": schema_object(document["components"])["securitySchemes"],
    }
    return (json.dumps(selected_document, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )


def generated_files(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def regenerate_run_events(output: Path) -> dict[str, bytes]:
    pnpm = shutil.which("pnpm")
    assert pnpm is not None
    result = subprocess.run(
        [
            pnpm,
            "exec",
            "openapi-ts",
            "--no-log-file",
            "-f",
            "openapi-ts.config.mjs",
            "-o",
            str(output),
        ],
        cwd=WEB_ROOT,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return generated_files(output)


def verify_run_events_codegen(
    installed_schema: bytes, graph_schema: bytes, tmp_path: Path
) -> None:
    assert (
        project_run_events_schema(installed_schema, graph_schema)
        == SCHEMA_INPUT.read_bytes()
    )
    first = regenerate_run_events(tmp_path / "generated-first")
    second = regenerate_run_events(tmp_path / "generated-second")
    committed = generated_files(GENERATED_OUTPUT)
    assert first == second == committed
