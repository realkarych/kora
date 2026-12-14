import ast
from pathlib import Path

from tests.support.run_event_predecessor import (
    CATALOG_TESTS,
    PREDECESSOR_TESTS,
    predecessor_selection,
)

REPOSITORY = Path(__file__).resolve().parents[2]
BUILD = "build_core_wheel"


def functions(relative: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((REPOSITORY / relative).read_text())
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def fixture_scope(function: ast.FunctionDef) -> str | None:
    for decorator in function.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and ast.unparse(decorator.func) == "pytest.fixture"
            and not any(keyword.arg == "params" for keyword in decorator.keywords)
        ):
            for keyword in decorator.keywords:
                if keyword.arg == "scope" and isinstance(keyword.value, ast.Constant):
                    return str(keyword.value.value)
    return None


def call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def called_names(function: ast.FunctionDef) -> frozenset[str]:
    return frozenset(
        name
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and (name := call_name(node)) is not None
    )


def build_sites() -> list[tuple[str, str]]:
    sites: list[tuple[str, str]] = []
    for path in sorted((REPOSITORY / "tests").rglob("*.py")):
        source = path.read_text()
        if BUILD not in source:
            continue
        tree = ast.parse(source)
        owners = {
            id(node): function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
            for node in ast.walk(function)
        }
        sites.extend(
            (path.relative_to(REPOSITORY).as_posix(), owners.get(id(node), "<module>"))
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and call_name(node) == BUILD
        )
    return sites


def test_core_wheel_is_built_once_per_session_and_installed_per_module() -> None:
    root = functions("tests/conftest.py")
    predecessors = functions("tests/db/conftest.py")
    wheelhouse = functions("tests/cli/conftest.py")["provider_tooling_wheelhouse"]
    installed = functions("tests/support/configured_conformance.py")[
        "installed_conformance"
    ]

    sites = build_sites()

    assert sites == [
        ("tests/conftest.py", "core_wheel"),
        ("tests/db/conftest.py", "install_predecessor"),
    ]
    assert fixture_scope(root["core_wheel"]) == "session"
    for fixture, pin in (
        ("predecessor_installation", "PREDECESSOR"),
        ("catalog_predecessor_installation", "CATALOG_PREDECESSOR"),
    ):
        assert fixture_scope(predecessors[fixture]) == "session"
        assert f"install_predecessor(tmp_path_factory, {pin})" in {
            ast.unparse(node)
            for node in ast.walk(predecessors[fixture])
            if isinstance(node, ast.Call)
        }
    assert fixture_scope(wheelhouse) == "session"
    assert fixture_scope(installed) == "module"
    for consumer in (wheelhouse, installed):
        assert "core_wheel" in {argument.arg for argument in consumer.args.args}
        assert "copy_core_wheel" in called_names(consumer)
    assert "install_tooling" in called_names(installed)


def test_core_wheel_uses_the_private_archive_and_tooling_remains_direct() -> None:
    tooling = functions("tests/support/provider_tooling.py")
    fixture = functions("tests/conftest.py")["core_wheel"]
    predecessor = functions("tests/db/conftest.py")["install_predecessor"]
    core = tooling["build_core_wheel"]

    builds = [
        tuple(ast.unparse(argument) for argument in node.args)
        for node in ast.walk(core)
        if isinstance(node, ast.Call) and call_name(node) == "run_core_wheel_build"
    ]
    common = next(
        ast.unparse(node.value)
        for node in ast.walk(core)
        if isinstance(node, ast.Assign)
        and any(ast.unparse(target) == "arguments" for target in node.targets)
    )
    direct = next(
        ast.unparse(node.args[0])
        for node in ast.walk(tooling["build_wheel"])
        if isinstance(node, ast.Call) and call_name(node) == "run_setup"
    )

    shared_inputs = ("output", "variables", "deadline", "stop")
    assert builds == [
        ("[*arguments, '--sdist', str(source)]", *shared_inputs),
        ("[*arguments, '--wheel', str(archive)]", *shared_inputs),
    ]
    assert [argument.arg for argument in core.args.kwonlyargs] == ["phases", "source"]
    assert [ast.unparse(value) for value in core.args.kw_defaults if value] == [
        "REPOSITORY"
    ]
    environment = next(
        node
        for node in ast.walk(core)
        if isinstance(node, ast.Call) and call_name(node) == "core_wheel_environment"
    )
    assert ast.unparse(environment) == (
        "core_wheel_environment(temporary, deadline, stop, "
        "phases=phases, source=source)"
    )
    store_probe = next(
        node
        for node in ast.walk(tooling["core_wheel_environment"])
        if isinstance(node, ast.Call) and call_name(node) == "execute"
    )
    assert ast.unparse(store_probe.args[1]) == "source"
    for owner, expected in (
        (fixture, "build_core_wheel(output, phases=phases)"),
        (predecessor, "build_core_wheel(root, source=source, phases=phases)"),
    ):
        call = next(
            node
            for node in ast.walk(owner)
            if isinstance(node, ast.Call) and call_name(node) == BUILD
        )
        assert ast.unparse(call) == expected
    assert "source = archive_predecessor(root, revision_file)" in {
        ast.unparse(node)
        for node in ast.walk(predecessor)
        if isinstance(node, ast.Assign)
    }
    build_prefix = (
        "['uv', 'build', '--offline', '--no-build-isolation', "
        "'--python', sys.executable"
    )
    assert common == build_prefix + ", '--out-dir', str(output)]"
    assert (
        direct == build_prefix + ", '--wheel', '--out-dir', str(output), str(source)]"
    )
    assert "core_wheel_workspace" in called_names(fixture)
    assert "build_wheel" not in called_names(core)
    assert "build_wheel" in called_names(tooling["build_fixture_wheel"])


def test_predecessor_frontend_preparation_tracks_the_exact_fixture_consumers() -> None:
    historical_fixtures = {
        "predecessor_installation",
        "predecessor_db_upgrade",
        "predecessor_write",
    }
    catalog_fixtures = {
        "catalog_predecessor_installation",
        "catalog_predecessor_db_upgrade",
    }
    database_fixtures = functions("tests/db/conftest.py")
    historical: set[str] = set()
    catalog: set[str] = set()

    for path in (REPOSITORY / "tests").rglob("*.py"):
        source = path.read_text()
        if not any(
            fixture in source for fixture in historical_fixtures | catalog_fixtures
        ):
            continue
        relative = path.relative_to(REPOSITORY).as_posix()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(
                node, ast.FunctionDef | ast.AsyncFunctionDef
            ) or not node.name.startswith("test_"):
                continue
            arguments = {argument.arg for argument in node.args.args}
            if historical_fixtures & arguments:
                historical.add(f"{relative}::{node.name}")
            if catalog_fixtures & arguments:
                catalog.add(f"{relative}::{node.name}")

    assert historical == PREDECESSOR_TESTS
    assert catalog == CATALOG_TESTS | {
        "tests/db/run_event_maintenance_installed_fixture.py"
        "::test_installed_sqlite_managed_transition",
        "tests/db/run_event_postgres_qualification_fixture.py"
        "::test_managed_postgres_waits_for_original_work_and_resumes_native_positions",
    }
    assert historical.isdisjoint(catalog)
    for fixtures, installation in (
        (historical_fixtures, "predecessor_installation"),
        (catalog_fixtures, "catalog_predecessor_installation"),
    ):
        for fixture in fixtures - {installation}:
            assert installation in {
                argument.arg for argument in database_fixtures[fixture].args.args
            }
    for members, scope in ((historical, "historical"), (CATALOG_TESTS, "catalog")):
        for node in members:
            assert predecessor_selection([f"{node}[sqlite-nested::case]"]) == scope
            assert predecessor_selection([f"{node}_other[sqlite]"]) == "unused"
    assert predecessor_selection(historical | catalog) == "both"
    assert predecessor_selection(catalog - CATALOG_TESTS) == "unused"
