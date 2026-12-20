import ast
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from tests.support.ast_modules import SourceModule, parse_module, source_modules

CLIENT_MODULE = "kora.client.transport"
CLIENT_CLASS = "KoraClient"
REQUEST_METHOD = "_request_json"
CLIENT_RECEIVER = "client"
PARAMETER = re.compile(r"\{[^}]*\}")
FRONTEND_AUTH_OPERATIONS = frozenset(
    {
        ("POST", "/api/v1/auth/login-links"),
        ("GET", "/api/v1/auth/session/{}"),
        ("GET", "/api/v1/auth/current-session"),
        ("DELETE", "/api/v1/auth/session"),
    }
)
EXCLUDED_OPERATIONS: frozenset[tuple[str, str]] = FRONTEND_AUTH_OPERATIONS | frozenset(
    {
        ("GET", "/healthz"),
        ("POST", "/api/v1/workers"),
        ("POST", "/api/v1/workers/{}/claims"),
        ("GET", "/api/v1/attempts/{}/grants"),
        ("POST", "/api/v1/attempts/{}/usage"),
        ("POST", "/api/v1/attempts/{}/heartbeat"),
        ("POST", "/api/v1/worker-agent/attempts/{}/seal"),
        ("POST", "/api/v1/worker-agent/attempts/{}/complete"),
    }
)


def normalized(path: str) -> str:
    return PARAMETER.sub("{}", path)


def schema_operations(paths: Mapping[str, object]) -> set[tuple[str, str]]:
    operations: set[tuple[str, str]] = set()
    for path, item in paths.items():
        assert isinstance(item, dict)
        methods = cast("dict[str, object]", item)
        for method in methods:
            operations.add((method.upper(), normalized(path)))
    return operations


def module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[node.target.id] = node.value.value
    return constants


MAX_BRANCH_STATES = 256


@dataclass(frozen=True)
class BranchState:
    bindings: tuple[tuple[str, str], ...]
    nullness: tuple[tuple[str, bool], ...] = ()
    truth: tuple[tuple[str, bool], ...] = ()


def _dedupe(states: Sequence[BranchState]) -> list[BranchState]:
    unique = list(dict.fromkeys(states))
    if len(unique) > MAX_BRANCH_STATES:
        raise ValueError(f"Parity scanner exceeded {MAX_BRANCH_STATES} branch states.")
    return unique


def _dedupe_eval(
    results: Sequence[tuple[str | None, BranchState]],
) -> list[tuple[str | None, BranchState]]:
    unique = list(dict.fromkeys(results))
    if len(unique) > MAX_BRANCH_STATES:
        raise ValueError(f"Parity scanner exceeded {MAX_BRANCH_STATES} branch states.")
    return unique


def _live_names(statements: Sequence[ast.stmt]) -> frozenset[str]:
    names: set[str] = set()
    for stmt in statements:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                names.add(node.id)
    return frozenset(names)


def _prune_facts(
    states: Sequence[BranchState], live: frozenset[str]
) -> list[BranchState]:
    return _dedupe(
        [
            BranchState(
                state.bindings,
                tuple((k, v) for k, v in state.nullness if k in live),
                tuple((k, v) for k, v in state.truth if k in live),
            )
            for state in states
        ]
    )


def _set_binding(state: BranchState, name: str, value: str | None) -> BranchState:
    bindings = dict(state.bindings)
    if value is None:
        bindings.pop(name, None)
    else:
        bindings[name] = value
    nullness = tuple((k, v) for k, v in state.nullness if k != name)
    truth = tuple((k, v) for k, v in state.truth if k != name)
    return BranchState(tuple(sorted(bindings.items())), nullness, truth)


def _clear_names(state: BranchState, names: Sequence[str]) -> BranchState:
    updated = state
    for name in names:
        updated = _set_binding(updated, name, None)
    return updated


def _target_names(target: ast.expr) -> list[str]:
    return [
        node.id
        for node in ast.walk(target)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    ]


def _refine_nullness(
    state: BranchState, name: str, present: bool
) -> BranchState | None:
    if not present and dict(state.truth).get(name) is True:
        return None
    facts = dict(state.nullness)
    if name in facts:
        return state if facts[name] == present else None
    facts[name] = present
    return BranchState(state.bindings, tuple(sorted(facts.items())), state.truth)


def _refine_truth(state: BranchState, name: str, value: bool) -> BranchState | None:
    if value and dict(state.nullness).get(name) is False:
        return None
    facts = dict(state.truth)
    if name in facts:
        return state if facts[name] == value else None
    facts[name] = value
    return BranchState(state.bindings, state.nullness, tuple(sorted(facts.items())))


def _satisfy(test: ast.expr, expected: bool, state: BranchState) -> list[BranchState]:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _satisfy(test.operand, not expected, state)
    if isinstance(test, ast.Name):
        refined = _refine_truth(state, test.id, expected)
        return [] if refined is None else [refined]
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        operator = test.ops[0]
        if isinstance(operator, ast.Is):
            refined = _refine_nullness(state, test.left.id, not expected)
            return [] if refined is None else [refined]
        if isinstance(operator, ast.IsNot):
            refined = _refine_nullness(state, test.left.id, expected)
            return [] if refined is None else [refined]
    if isinstance(test, ast.BoolOp):
        is_conjunction = (isinstance(test.op, ast.And) and expected) or (
            isinstance(test.op, ast.Or) and not expected
        )
        if is_conjunction:
            current = [state]
            for operand in test.values:
                current = _dedupe(
                    [
                        branch
                        for item in current
                        for branch in _satisfy(operand, expected, item)
                    ]
                )
            return current
        return _dedupe(
            [
                branch
                for operand in test.values
                for branch in _satisfy(operand, expected, state)
            ]
        )
    return [state]


def _eval_joined(node: ast.JoinedStr, state: BranchState) -> str | None:
    bindings = dict(state.bindings)
    parts: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            parts.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            if isinstance(part.value, ast.Name) and part.value.id in bindings:
                parts.append(bindings[part.value.id])
            else:
                parts.append("{}")
        else:
            return None
    return "".join(parts)


def _concat_values(
    left_value: str | None,
    right_value: str | None,
    right_node: ast.expr,
) -> str | None:
    if left_value is not None and right_value is not None:
        return left_value + right_value
    if (
        left_value is not None
        and left_value.endswith("/")
        and isinstance(right_node, (ast.Name, ast.Attribute, ast.Call))
    ):
        return left_value + "{}"
    return None


def _eval_expr(
    node: ast.expr, state: BranchState
) -> list[tuple[str | None, BranchState]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [(node.value, state)]
    if isinstance(node, ast.Name):
        return [(dict(state.bindings).get(node.id), state)]
    if isinstance(node, ast.JoinedStr):
        return [(_eval_joined(node, state), state)]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        return _eval_expr(node.func.value, state)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        results: list[tuple[str | None, BranchState]] = []
        for left_value, left_state in _eval_expr(node.left, state):
            for right_value, right_state in _eval_expr(node.right, left_state):
                results.append(
                    (_concat_values(left_value, right_value, node.right), right_state)
                )
        return _dedupe_eval(results)
    if isinstance(node, ast.IfExp):
        results = []
        for branch in _satisfy(node.test, True, state):
            results.extend(_eval_expr(node.body, branch))
        for branch in _satisfy(node.test, False, state):
            results.extend(_eval_expr(node.orelse, branch))
        return _dedupe_eval(results)
    return [(None, state)]


def _scan_expr(node: ast.expr, state: BranchState, found: set[tuple[str, str]]) -> None:
    if isinstance(node, ast.IfExp):
        _scan_expr(node.test, state, found)
        for branch in _satisfy(node.test, True, state):
            _scan_expr(node.body, branch, found)
        for branch in _satisfy(node.test, False, state):
            _scan_expr(node.orelse, branch, found)
        return
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == REQUEST_METHOD
        and len(node.args) >= 2
    ):
        for method_value, method_state in _eval_expr(node.args[0], state):
            if method_value is None:
                continue
            for path_value, _path_state in _eval_expr(node.args[1], method_state):
                if path_value is not None and path_value.startswith("/"):
                    found.add((method_value, normalized(path_value)))
        return
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.expr):
            _scan_expr(child, state, found)


def _exec_assign(
    target: ast.Name, value: ast.expr, states: list[BranchState]
) -> list[BranchState]:
    updated: list[BranchState] = []
    for state in states:
        for resolved, next_state in _eval_expr(value, state):
            updated.append(_set_binding(next_state, target.id, resolved))
    return _dedupe(updated)


def _exec_aug_assign(
    target: ast.Name, value: ast.expr, states: list[BranchState]
) -> list[BranchState]:
    updated: list[BranchState] = []
    for state in states:
        current = dict(state.bindings).get(target.id)
        for rhs, next_state in _eval_expr(value, state):
            combined = _concat_values(current, rhs, value)
            updated.append(_set_binding(next_state, target.id, combined))
    return _dedupe(updated)


def _exec_block(
    statements: Sequence[ast.stmt],
    states: list[BranchState],
    found: set[tuple[str, str]],
    exits: list[BranchState] | None = None,
    outer_live: frozenset[str] = frozenset(),
) -> list[BranchState]:
    current = states
    for index, stmt in enumerate(statements):
        if not current:
            break
        after_live = outer_live | _live_names(statements[index + 1 :])
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                for state in current:
                    _scan_expr(stmt.value, state, found)
            if exits is not None:
                exits.extend(current)
            return []
        if isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                for state in current:
                    _scan_expr(stmt.exc, state, found)
            if stmt.cause is not None:
                for state in current:
                    _scan_expr(stmt.cause, state, found)
            if exits is not None:
                exits.extend(current)
            return []
        if isinstance(stmt, (ast.Break, ast.Continue)):
            return []
        if isinstance(stmt, ast.Expr):
            for state in current:
                _scan_expr(stmt.value, state, found)
            current = _prune_facts(current, after_live)
            continue
        if isinstance(stmt, ast.Assign):
            for state in current:
                _scan_expr(stmt.value, state, found)
            if len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                current = _exec_assign(stmt.targets[0], stmt.value, current)
            else:
                names = [
                    name for target in stmt.targets for name in _target_names(target)
                ]
                current = _dedupe([_clear_names(state, names) for state in current])
            current = _prune_facts(current, after_live)
            continue
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                for state in current:
                    _scan_expr(stmt.value, state, found)
                if isinstance(stmt.target, ast.Name):
                    current = _exec_assign(stmt.target, stmt.value, current)
                else:
                    names = _target_names(stmt.target)
                    current = _dedupe([_clear_names(state, names) for state in current])
                current = _prune_facts(current, after_live)
            continue
        if isinstance(stmt, ast.AugAssign):
            for state in current:
                _scan_expr(stmt.value, state, found)
            if isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add):
                current = _exec_aug_assign(stmt.target, stmt.value, current)
            else:
                names = _target_names(stmt.target)
                current = _dedupe([_clear_names(state, names) for state in current])
            current = _prune_facts(current, after_live)
            continue
        if isinstance(stmt, ast.If):
            for state in current:
                _scan_expr(stmt.test, state, found)
            true_states = _dedupe(
                [
                    branch
                    for state in current
                    for branch in _satisfy(stmt.test, True, state)
                ]
            )
            false_states = _dedupe(
                [
                    branch
                    for state in current
                    for branch in _satisfy(stmt.test, False, state)
                ]
            )
            after_true = _exec_block(stmt.body, true_states, found, exits, after_live)
            after_false = _exec_block(
                stmt.orelse, false_states, found, exits, after_live
            )
            current = _prune_facts([*after_true, *after_false], after_live)
            continue
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            for state in current:
                _scan_expr(stmt.iter, state, found)
            body_live = after_live | _live_names((stmt,))
            loop_names = _target_names(stmt.target)
            body_entry = _dedupe([_clear_names(state, loop_names) for state in current])
            after_body = _exec_block(stmt.body, body_entry, found, exits, body_live)
            after_else = _exec_block(stmt.orelse, current, found, exits, after_live)
            current = _prune_facts([*current, *after_body, *after_else], after_live)
            continue
        if isinstance(stmt, ast.While):
            for state in current:
                _scan_expr(stmt.test, state, found)
            body_live = after_live | _live_names((stmt,))
            after_body = _exec_block(stmt.body, current, found, exits, body_live)
            after_else = _exec_block(stmt.orelse, current, found, exits, after_live)
            current = _prune_facts([*current, *after_body, *after_else], after_live)
            continue
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                for state in current:
                    _scan_expr(item.context_expr, state, found)
            names = [
                name
                for item in stmt.items
                if item.optional_vars is not None
                for name in _target_names(item.optional_vars)
            ]
            entered = _dedupe([_clear_names(state, names) for state in current])
            current = _prune_facts(
                _exec_block(stmt.body, entered, found, exits, after_live), after_live
            )
            continue
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            final_live = _live_names(stmt.finalbody)
            handler_live = _live_names(
                [node for handler in stmt.handlers for node in handler.body]
            )
            body_live = (
                after_live | final_live | handler_live | _live_names(stmt.orelse)
            )
            branch_live = after_live | final_live
            try_exits: list[BranchState] = []
            after_body = _exec_block(stmt.body, current, found, try_exits, body_live)
            after_else = _exec_block(
                stmt.orelse, after_body, found, try_exits, branch_live
            )
            handler_states: list[BranchState] = []
            for handler in stmt.handlers:
                entry = (
                    _dedupe([_clear_names(state, [handler.name]) for state in current])
                    if handler.name is not None
                    else current
                )
                handler_states.extend(
                    _exec_block(handler.body, entry, found, try_exits, branch_live)
                )
            combined = _prune_facts([*after_else, *handler_states], branch_live)
            deduped_exits = _prune_facts(try_exits, branch_live)
            if stmt.finalbody:
                current = _prune_facts(
                    _exec_block(stmt.finalbody, combined, found, exits, after_live),
                    after_live,
                )
                if deduped_exits:
                    _exec_block(stmt.finalbody, deduped_exits, found, exits, after_live)
                    if exits is not None:
                        exits.extend(deduped_exits)
            else:
                if exits is not None and deduped_exits:
                    exits.extend(deduped_exits)
                current = _prune_facts(combined, after_live)
            continue
    return current


def request_path(node: ast.expr, constants: dict[str, str]) -> str | None:
    state = BranchState(tuple(sorted(constants.items())))
    values = list(
        dict.fromkeys(
            value for value, _ in _eval_expr(node, state) if value is not None
        )
    )
    return values[0] if len(values) == 1 else None


def method_requests(
    method: ast.AsyncFunctionDef, constants: dict[str, str]
) -> Iterator[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    initial = BranchState(tuple(sorted(constants.items())))
    _exec_block(method.body, [initial], found)
    yield from sorted(found)


def client_operations(source_root: Path) -> dict[str, set[tuple[str, str]]]:
    module = SourceModule(
        source_root.joinpath(*CLIENT_MODULE.split(".")).with_suffix(".py"),
        CLIENT_MODULE,
    )
    tree = parse_module(module)
    constants = module_constants(tree)
    operations: dict[str, set[tuple[str, str]]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == CLIENT_CLASS:
            for member in node.body:
                if isinstance(
                    member, ast.AsyncFunctionDef
                ) and not member.name.startswith("_"):
                    operations[member.name] = set(method_requests(member, constants))
    return operations


def is_client_receiver(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == CLIENT_RECEIVER) or (
        isinstance(node, ast.Attribute) and node.attr == CLIENT_RECEIVER
    )


def called_attributes(modules: list[SourceModule]) -> set[str]:
    names: set[str] = set()
    for module in modules:
        for node in ast.walk(parse_module(module)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and is_client_receiver(node.func.value)
            ):
                names.add(node.func.attr)
    return names


def surface_modules(source_root: Path, surface: str) -> list[SourceModule]:
    if surface == "cli":
        entry = source_root / "kora" / "__main__.py"
        return [
            *source_modules(source_root, "kora/cli", (".py",)),
            SourceModule(entry, "kora.__main__"),
        ]
    return source_modules(source_root, "kora/mcp", (".py",))


def uncovered_operations(paths: Mapping[str, object], source_root: Path) -> list[str]:
    operations = schema_operations(paths) - EXCLUDED_OPERATIONS
    clients = client_operations(source_root)
    uncovered: list[str] = []
    for surface in ("cli", "mcp"):
        called = called_attributes(surface_modules(source_root, surface))
        reached = {
            operation
            for name, requests in clients.items()
            if name in called
            for operation in requests
        }
        uncovered.extend(
            f"{surface}: {method} {path}"
            for method, path in sorted(operations - reached)
        )
    return uncovered
