import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from scripts.ci import ci_recovery
from scripts.ci.editorial_scope import COMMAND_FILES
from scripts.ci.lane_plan import UBUNTU_MAXIMUM_LANES, general_lane_limit
from tests.scaffold_evidence import (
    ENVIRONMENTS,
    MACOS_TYPE_CHECK_LANE,
    STATIC_CHECK_LANE,
    MatrixRow,
    environment_key,
    matrix_rows,
)
from tests.support.workflows import (
    Workflows,
    action_name,
    job_of,
    jobs_of,
    repository_workflows,
    step_list,
    table,
    workflow_document,
)

Mutation = Callable[[Workflows], None]
Plan = dict[str, list[MatrixRow]]
PlanMutation = Callable[[Workflows, Plan], None]
Leaf = tuple[tuple[str, ...], object]

ROOT = Path(__file__).resolve().parents[2]
FULL_COMMIT_PIN = re.compile(
    r"[a-z0-9_.-]+/[a-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}"
)
REVIEWED_ACTION_COMMITS = {
    "actions/cache": "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
    "actions/checkout": "3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/deploy-pages": "368f82528645a54fb793d4d04e342629a3f51346",
    "actions/download-artifact": "9000827ccba6bdab643e8b6fd33ac0654aef8333",
    "actions/setup-node": "8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce",
    "actions/upload-artifact": "cf430e030ddbb5b0abf93d22962f4752f3646cd9",
    "actions/upload-pages-artifact": "184611a949513b20f61dfa428290541c8711cfdf",
    "astral-sh/setup-uv": "36300bab3f61b84e19f32b6bd26b7897f3c7e951",
    "github/codeql-action": "536ab0cf61cdc964bbc218ac93b5274e7c297b2c",
    "google/osv-scanner-action": "32d3cd482bdadfb38b186c0ad1b031902d55d932",
    "pnpm/action-setup": "73e46992e05b19abd31f2f3c20e0e7370d762115",
}
READ_ONLY_WORKFLOW_PERMISSIONS = {"contents": "read"}
READ_ACCESS = frozenset({"read", "none"})
ALLOWED_WRITE_SCOPES = frozenset(
    {
        "ci-recovery.yml:recover:actions",
        "ci.yml:report-master-lanes:issues",
        "codeql.yml:analyze:security-events",
        "daily-lanes.yml:report:issues",
        "osv-scanner.yml:pull-request:security-events",
        "osv-scanner.yml:full-scan:security-events",
        "pages.yml:deploy:id-token",
        "pages.yml:deploy:pages",
        "publish.yml:publish:actions",
        "publish.yml:publish:contents",
        "publish.yml:pypi:id-token",
    }
)
ALLOWED_TRIGGERS = frozenset({"pull_request", "push", "schedule", "workflow_dispatch"})
RECOVERY_WORKFLOW = "ci-recovery.yml"
RECOVERY_TRIGGER = {"workflow_run": {"workflows": ["CI"], "types": ["completed"]}}
PUBLISH_TRIGGER = {
    "workflow_run": {"workflows": ["Release packages"], "types": ["completed"]}
}
RECOVERY_STEP = "Classify the run and rerun an infrastructure failure once"
RECOVERY_JOB = {
    "name": "Rerun a CI run that GitHub never executed",
    "if": "${{ github.event.workflow_run.conclusion == 'failure'"
    " && github.event.workflow_run.run_attempt == 1"
    " && github.event.workflow_run.head_repository.id"
    " == github.event.workflow_run.repository.id }}",
    "runs-on": "ubuntu-24.04",
    "timeout-minutes": 5,
    "permissions": {"actions": "write", "checks": "read", "contents": "read"},
    "steps": [
        {
            "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "with": {"persist-credentials": False},
        },
        {
            "name": RECOVERY_STEP,
            "env": {"GITHUB_TOKEN": "${{ github.token }}"},
            "run": "python3 -I scripts/ci/ci_recovery.py",
        },
    ],
}
RECOVERY_CONCURRENCY = {
    "group": "ci-recovery-${{ github.event.workflow_run.head_sha }}",
    "cancel-in-progress": False,
}
FORBIDDEN_ENVIRONMENT = re.compile(
    r"PYTEST_[A-Z0-9_]*|PYTHONWARNINGS|PATH|BASH_ENV|ENV|GITHUB_PATH"
    r"|LD_PRELOAD|LD_LIBRARY_PATH|DYLD_[A-Z0-9_]*"
)
EXPRESSION = r"\$\{\{(?:(?!\}\}).)*?"
UNTRUSTED_CONTEXT = re.compile(
    EXPRESSION + r"\b(?:github\.event\.|github\.event_name\b|github\.head_ref\b"
    r"|inputs\.)",
    re.S,
)
SECRET_CONTEXT = re.compile(EXPRESSION + r"\b(?:secrets\.|github\.token\b)", re.S)
ALLOWED_SECRET_SITES = frozenset(
    {
        "mutation.yml:jobs:audit:steps:"
        "Audit the frozen master revision:env:GITHUB_TOKEN",
        "daily-lanes.yml:jobs:report:steps:report:env:GITHUB_TOKEN",
        f"{RECOVERY_WORKFLOW}:jobs:recover:steps:{RECOVERY_STEP}:env:GITHUB_TOKEN",
        "ci.yml:jobs:report-master-lanes:steps:report:env:GITHUB_TOKEN",
        "publish.yml:jobs:review:steps:candidate:env:GH_TOKEN",
        "publish.yml:jobs:publish:steps:download:env:GH_TOKEN",
        "publish.yml:jobs:pypi:steps:download:env:GH_TOKEN",
        "publish.yml:jobs:publish:steps:sign:env:KORA_APT_SIGNING_KEY",
        "publish.yml:jobs:publish:steps:sign:env:KORA_APT_PASSPHRASE",
        "publish.yml:jobs:publish:steps:distribute:env:GH_TOKEN",
        "publish.yml:jobs:publish:steps:distribute:env:KORA_TAP_DEPLOY_KEY",
    }
)
ISSUE_WRITER_CONDITIONS = {
    "ci.yml:report-master-lanes": (
        "${{ always() && github.ref == 'refs/heads/master' "
        "&& (github.event_name == 'push' || github.event_name == 'schedule' "
        "|| github.event_name == 'workflow_dispatch') }}"
    ),
    "daily-lanes.yml:report": "${{ always() && github.ref == 'refs/heads/master' }}",
}
PROTECTED_STATUS_NAMES = frozenset(
    {
        "Markdown lint",
        "Links and anchors",
        "Mermaid diagrams",
        "Example graph documents",
        "GitHub templates",
        "Scaffold (ubuntu-24.04, Python 3.11.17)",
        "Scaffold (ubuntu-24.04, Python 3.15.0)",
        "Scaffold (macos-15, Python 3.11.17)",
        "CodeQL (python)",
        "CodeQL (javascript-typescript)",
        "CodeQL (actions)",
        "Secret scan",
        "Dependencies introduced by the pull request / osv-scan",
        "CEL evaluator lifetime",
        "Console browser checks",
    }
)
RELEASE_STATUS_NAMES = frozenset({"Required storage evidence"})
REQUIRED_STATUS_NAMES = PROTECTED_STATUS_NAMES | RELEASE_STATUS_NAMES
REUSABLE_WORKFLOW_JOBS = {
    "google/osv-scanner-action/.github/workflows/osv-scanner-reusable-pr.yml": (
        "osv-scan"
    ),
}
GATING_JOB_CONDITIONS = {
    "ci.yml:browser": "${{ always() }}",
    "ci.yml:scaffold": "${{ always() }}",
    "ci.yml:cel-measurements": "${{ always() }}",
    "osv-scanner.yml:pull-request": "github.event_name == 'pull_request'",
    "storage.yml:storage-evidence": "${{ always() }}",
}
GATE_SCRIPT = "scripts/ci/require_outcomes.sh"
GATE_JOBS = {
    "ci.yml:scaffold-tests": "scaffold-lane",
    "ci.yml:scaffold-tests-macos": "scaffold-lane",
    "ci.yml:scaffold-tests-macos-general": "macos-general",
    "ci.yml:scaffold-evidence": "scaffold-evidence",
    "ci.yml:scaffold": "check",
    "ci.yml:cel-producer": "verify",
    "ci.yml:cel-measurements": "cel-measurements",
    "ci.yml:browser": "browser",
    "conformance-lifetime.yml:qualification": "verify",
    "conformance-lifetime.yml:installed-qualification": "check",
    "conformance-lifetime.yml:lifetime-evidence": "check",
    "daily-lanes.yml:resource-measurements": "verify",
    "daily-lanes.yml:provider-protocol-measurements": "verify",
    "daily-lanes.yml:pricing-measurements": "verify",
    "daily-lanes.yml:git-publication-measurements": "verify",
    "daily-lanes.yml:ir-evidence": "check",
    "daily-lanes.yml:lifetime-tests": "check",
    "daily-lanes.yml:storage-pressure-tests": "check",
    "storage.yml:storage-evidence": "check",
}
PROOF_ORIGINS = frozenset({"ci.yml:change-scope"})
ALWAYS = "${{ always() }}"
SCAFFOLD_IDENTITY_EXPRESSIONS = {
    "KORA_SCAFFOLD_RUN": "github.run_id",
    "KORA_SCAFFOLD_ATTEMPT": "github.run_attempt",
    "KORA_WORKFLOW_REVISION": "github.sha",
    "KORA_REQUESTED_REVISION": "github.event.pull_request.head.sha || github.sha",
}
SCAFFOLD_CONTEXT_VALUES = dict(
    zip(
        SCAFFOLD_IDENTITY_EXPRESSIONS.values(),
        ("123", "2", "1" * 40, "2" * 40),
        strict=True,
    )
)
MACOS_OFFLINE_BUILD_OUTPUT = "needs.scaffold-tests-macos.outputs.offline_build"
MACOS_TYPE_OUTPUT = "needs.scaffold-tests-macos.outputs.type_checks"
MACOS_OFFLINE_BUILD = ":".join(SCAFFOLD_CONTEXT_VALUES.values())
FLIPPED = {
    "success": "skipped",
    "skipped": "success",
    "true": "false",
    "false": "true",
    "push": "pull_request",
}
UNGATED_STEPS = {
    "ci.yml:scaffold-tests:unit_collisions": (
        "precedes Linux host fixture preparation; its failure fails the lane job itself"
    ),
    "ci.yml:scaffold-evidence:timings": (
        "prints planned and recorded child times as a diagnostic; its failure "
        "fails the evidence job, whose success the Scaffold joins require; the "
        "gate reads verification, never this step"
    ),
}
COMPUTED_MATRIX_ROWS = {
    "ci.yml:scaffold-tests": "linux",
    "ci.yml:scaffold-tests-macos": "macos",
    "ci.yml:scaffold-tests-macos-general": "macos_general",
}
SAMPLE_LANE_COUNTS = {
    environment_key(system, python): 2 for system, python, _ in ENVIRONMENTS
}
PLANNED_MATRIX = "${{{{ fromJSON(needs.scaffold-plan.outputs.{platform}) }}}}"
SCAFFOLD_JOIN = "ci.yml:scaffold"
STATIC_CHECK_STEP = "static_checks"
SOURCE_CHECK_COMMANDS = (
    "uv lock --check",
    "uv run --no-sync ruff format --check .",
    "uv run --no-sync ruff check --ignore-noqa .",
)
PYRIGHT_COMMAND = "NODE_OPTIONS=--max-old-space-size=6144 uv run --no-sync pyright"
STATIC_CHECK_COMMANDS = (
    PYRIGHT_COMMAND,
    "pnpm --dir web run lint",
    "pnpm --dir web run build",
)
STATIC_CHECK_MARKERS = (
    "uv lock --check",
    "ruff format",
    "ruff check",
    "uv run --no-sync pyright",
)
STATIC_CHECK_CONDITIONS = {
    STATIC_CHECK_STEP: f"${{{{ matrix.lane == '{STATIC_CHECK_LANE}' }}}}",
    "tests": "${{ matrix.lane != 'static-checks' && matrix.lane != 'type-checks' }}",
}
STATIC_CHECK_STEP_KEYS = frozenset({"name", "id", "if", "run"})
LANE_JOB_DEFAULTS = {"run": {"shell": "bash"}}
PLANNED_LANE_COUNTS = range(1, UBUNTU_MAXIMUM_LANES + 1)
LANE_TEST_COMMAND = "scaffold_lane.sh tests"
MACOS = "macos-15"
MACOS_PARALLEL_LIMIT = 4
MACOS_PLATFORMS = frozenset({"macos", "macos_general"})
MACOS_STORAGE_PREPARER = "scaffold-macos-storage-prepare"
LINUX_LANE_JOB = "ci.yml:scaffold-tests"
LINUX_STORAGE_TESTS_CONDITION = (
    "matrix.lane != 'static-checks' || matrix.python == '3.11.18'"
)
LINUX_RECEIPT_LANE_EXPRESSION = (
    "${{ matrix.lane == 'static-checks' && matrix.python == '3.11.18' "
    "&& 'storage-source' || matrix.lane }}"
)
MACOS_PLATFORM_JOB = "ci.yml:scaffold-tests-macos"
MACOS_GENERAL_JOB = "ci.yml:scaffold-tests-macos-general"
MACOS_GENERAL_CONDITION = (
    "${{ !cancelled() && (github.event_name == 'schedule' "
    "|| github.event_name == 'workflow_dispatch') "
    "&& needs.change-scope.outputs.full != 'false' "
    "&& needs.scaffold-plan.result == 'success' }}"
)
NON_PULL_REQUEST_CONDITIONS = {
    MACOS_GENERAL_JOB: MACOS_GENERAL_CONDITION,
    "ci.yml:report-master-lanes": ISSUE_WRITER_CONDITIONS["ci.yml:report-master-lanes"],
}
EVENT_MATRIX = re.compile(
    r"\$\{\{ fromJSON\(\(github\.event_name == 'schedule' "
    r"\|\| github\.event_name == 'workflow_dispatch'\) && '([^']*)' "
    r"\|\| '([^']*)'\) \}\}"
)
COMPLETE_MACOS_ROWS = {
    "ci.yml:mutation-tooling": "os",
    "ci.yml:local-runtime-diagnostics": "include",
}
PULL_REQUEST_MACOS_JOBS = frozenset(
    {MACOS_PLATFORM_JOB, f"ci.yml:{MACOS_STORAGE_PREPARER}"}
)
MATRIX_REFERENCE = re.compile(r"matrix\.([\w-]+)")
MATRIX_VALUE = re.compile(r"\$\{\{ matrix\.([\w-]+) \}\}")
STEP_OUTCOME = re.compile(r"steps\.([\w-]+)\.outcome")
UNREVIEWED_COMMIT = "0" * 40
CLASSIFIER_PROGRAM = (
    "import os\n\n"
    'with open(os.environ["GITHUB_OUTPUT"], "a") as output:\n'
    '    output.write("full={origin}\\n")\n'
)
CLASSIFIED_FROM_BASE = "full=base\nverified=true\n"
CLASSIFIER_OUTPUTS = {
    "full": "${{ steps.scope.outputs.full }}",
    "component": "${{ steps.scope.outputs.component }}",
    "browser": "${{ steps.scope.outputs.component == 'console' && 'true' "
    "|| steps.scope.outputs.full }}",
    "verified": "${{ steps.scope.outputs.verified }}",
}
CHECKOUT_AUTHENTICATION_INPUT = "token"
ACQUISITION_CACHE_INPUTS = {"path": "${{ runner.temp }}/kora-acquisitions"}
ACQUISITION_CACHE_KEY = re.compile(
    r"kora-acquisitions-\$\{\{ runner\.os \}\}-\$\{\{ runner\.arch \}\}"
    r"-[a-z0-9.-]+(?:\$\{\{ matrix\.python \}\})?"
    r"-\$\{\{ hashFiles\('scripts/ci/acquire\.py'\) \}\}"
)


def action_references(workflows: Workflows) -> list[tuple[str, str]]:
    return [
        (location, str(entry["uses"]))
        for location, job in jobs_of(workflows)
        for entry in (job, *step_list(job))
        if "uses" in entry
    ]


def action_repository(uses: str) -> str:
    return "/".join(action_name(uses).lower().split("/")[:2])


def unpinned_actions(workflows: Workflows) -> list[str]:
    return [
        f"{location}: {uses}"
        for location, uses in action_references(workflows)
        if FULL_COMMIT_PIN.fullmatch(uses) is None
        or REVIEWED_ACTION_COMMITS.get(action_repository(uses))
        != uses.rpartition("@")[2]
    ]


def excess_job_permissions(location: str, job: dict[str, object]) -> list[str]:
    granted: object = job.get("permissions", {})
    if not isinstance(granted, dict):
        return [f"{location}: permissions {granted}"]
    return [
        f"{location}: {scope} {access}"
        for scope, access in cast(dict[str, object], granted).items()
        if access not in READ_ACCESS
        and not (access == "write" and f"{location}:{scope}" in ALLOWED_WRITE_SCOPES)
    ]


def persisted_tokens(location: str, job: dict[str, object]) -> list[str]:
    return [
        f"{location}: {step['uses']} persists credentials"
        for step in step_list(job)
        if action_name(step.get("uses", "")) == "actions/checkout"
        and table(step.get("with", {})).get("persist-credentials") is not False
    ]


def writes_issues(job: dict[str, object]) -> bool:
    granted: object = job.get("permissions", {})
    if isinstance(granted, dict):
        return cast(dict[str, object], granted).get("issues") == "write"
    return granted == "write-all"


def issue_writers_beyond_master(workflows: Workflows) -> list[str]:
    jobs = dict(jobs_of(workflows))
    return [
        *(
            f"{location}: writes issues under {job.get('if')}"
            for location, job in jobs.items()
            if writes_issues(job)
            and job.get("if") != ISSUE_WRITER_CONDITIONS.get(location)
        ),
        *(
            f"{location}: missing issue writer"
            for location in ISSUE_WRITER_CONDITIONS
            if location not in jobs
        ),
    ]


def excess_token_access(workflows: Workflows) -> list[str]:
    violations = [
        f"{name}: workflow permissions {document.get('permissions')}"
        for name, document in workflows.items()
        if document.get("permissions") != READ_ONLY_WORKFLOW_PERMISSIONS
    ]
    for location, job in jobs_of(workflows):
        violations.extend(excess_job_permissions(location, job))
        violations.extend(persisted_tokens(location, job))
        if "secrets" in job:
            violations.append(f"{location}: passes secrets")
    return [*violations, *issue_writers_beyond_master(workflows)]


def triggers(document: dict[str, object]) -> frozenset[str]:
    value = document["on"]
    if isinstance(value, str):
        return frozenset({value})
    if isinstance(value, list):
        return frozenset(str(entry) for entry in cast(list[object], value))
    return frozenset(table(value))


def unreviewed_triggers(workflows: Workflows) -> list[str]:
    return [
        f"{name}: {trigger}"
        for name, document in workflows.items()
        if not (name == RECOVERY_WORKFLOW and document["on"] == RECOVERY_TRIGGER)
        if not (name == "publish.yml" and document["on"] == PUBLISH_TRIGGER)
        for trigger in sorted(triggers(document) - ALLOWED_TRIGGERS)
        if not (
            name == "packages.yml"
            and trigger == "release"
            and table(document["on"])[trigger] == {"types": ["published"]}
        )
    ]


def item_name(entry: object, index: int) -> str:
    if isinstance(entry, dict):
        named = cast(dict[str, object], entry)
        return str(named.get("id", named.get("name", index)))
    return str(index)


def leaves(value: object, path: tuple[str, ...]) -> list[Leaf]:
    if isinstance(value, dict):
        return [
            leaf
            for key, entry in cast(dict[str, object], value).items()
            for leaf in leaves(entry, (*path, str(key)))
        ]
    if isinstance(value, list):
        return [
            leaf
            for index, entry in enumerate(cast(list[object], value))
            for leaf in leaves(entry, (*path, item_name(entry, index)))
        ]
    return [(path, value)]


def workflow_leaves(workflows: Workflows) -> list[Leaf]:
    return [
        leaf
        for name, document in workflows.items()
        for leaf in leaves(document, (name,))
    ]


def environment_overrides(workflows: Workflows) -> list[str]:
    return [
        ":".join(path)
        for path, _ in workflow_leaves(workflows)
        if path[-1] == "env"
        or (
            len(path) > 1
            and path[-2] == "env"
            and FORBIDDEN_ENVIRONMENT.fullmatch(path[-1]) is not None
        )
    ]


def secret_sites(workflows: Workflows) -> list[str]:
    return [
        ":".join(path)
        for path, value in workflow_leaves(workflows)
        if path[-1] != "run" and SECRET_CONTEXT.search(str(value)) is not None
    ]


def unsafe_interpolations(workflows: Workflows) -> list[str]:
    in_scripts = [
        ":".join(path)
        for path, value in workflow_leaves(workflows)
        if path[-1] == "run"
        and (
            UNTRUSTED_CONTEXT.search(str(value)) is not None
            or SECRET_CONTEXT.search(str(value)) is not None
        )
    ]
    unlisted = [
        site for site in secret_sites(workflows) if site not in ALLOWED_SECRET_SITES
    ]
    return [*in_scripts, *unlisted]


def matrix_document(job: dict[str, object]) -> object:
    return table(job.get("strategy", {})).get("matrix", {})


def event_matrix_rows(value: object) -> tuple[list[object], list[object]] | None:
    match = EVENT_MATRIX.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    complete: object = json.loads(match[1])
    pull_request: object = json.loads(match[2])
    if not isinstance(complete, list) or not isinstance(pull_request, list):
        return None
    return cast(list[object], complete), cast(list[object], pull_request)


def static_rows(job: dict[str, object]) -> list[dict[str, object]]:
    matrix = matrix_document(job)
    if isinstance(matrix, str):
        return []
    include = table(matrix).get("include", [])
    by_event = event_matrix_rows(include)
    rows = cast(list[object], include) if by_event is None else by_event[0]
    return [table(row) for row in rows]


def names_macos(row: object) -> bool:
    return MACOS in json.dumps(row)


def event_matrix_violations(workflows: Workflows) -> list[str]:
    violations: list[str] = []
    for location, job in jobs_of(workflows):
        matrix = matrix_document(job)
        values = {} if isinstance(matrix, str) else table(matrix)
        expected = COMPLETE_MACOS_ROWS.get(location)
        if expected is not None and not isinstance(values.get(expected), str):
            violations.append(f"{location}: {expected} is not chosen by event")
        for key, value in values.items():
            if not isinstance(value, str):
                continue
            rows = event_matrix_rows(value)
            if key != expected or rows is None:
                violations.append(f"{location}: computed matrix {key}")
                continue
            complete, pull_request = rows
            if (
                any(names_macos(row) for row in pull_request)
                or not any(names_macos(row) for row in complete)
                or [row for row in complete if not names_macos(row)] != pull_request
            ):
                violations.append(f"{location}: event rows of {key}")
    return violations


def gate_rows(location: str, job: dict[str, object]) -> list[dict[str, object]] | None:
    if not isinstance(matrix_document(job), str):
        return static_rows(job)
    platform = COMPUTED_MATRIX_ROWS.get(location)
    if platform is None:
        return None
    return [dict(row) for row in matrix_rows(SAMPLE_LANE_COUNTS)[platform]]


def computed_matrix_violations(workflows: Workflows) -> list[str]:
    computed = {
        location: matrix
        for location, job in jobs_of(workflows)
        if isinstance(matrix := matrix_document(job), str)
    }
    return [
        *(
            f"{location}: computed matrix {matrix}"
            for location, matrix in computed.items()
            if location not in COMPUTED_MATRIX_ROWS
            or matrix != PLANNED_MATRIX.format(platform=COMPUTED_MATRIX_ROWS[location])
        ),
        *(
            f"{location}: missing planned matrix"
            for location in COMPUTED_MATRIX_ROWS
            if location not in computed
        ),
        *event_matrix_violations(workflows),
    ]


def status_names(job: dict[str, object]) -> list[str]:
    template = str(job.get("name", ""))
    rows = static_rows(job)
    suffix = REUSABLE_WORKFLOW_JOBS.get(action_name(job.get("uses", "")))
    names: list[str] = []
    for row in rows or [{}]:
        name = template
        for key, value in row.items():
            name = name.replace(f"${{{{ matrix.{key} }}}}", str(value))
        names.append(name if suffix is None else f"{name} / {suffix}")
    return names


def may_render_a_required_status(name: str) -> bool:
    parts = re.split(r"\$\{\{.*?\}\}", name)
    pattern = re.compile(".*".join(re.escape(part) for part in parts))
    return "${{" in name and any(
        pattern.fullmatch(required) for required in REQUIRED_STATUS_NAMES
    )


def needs_of(job: dict[str, object]) -> list[str]:
    needs = job.get("needs", [])
    if isinstance(needs, str):
        return [needs]
    return [str(need) for need in cast(list[object], needs)]


def required_status_jobs(workflows: Workflows) -> dict[str, dict[str, object]]:
    return {
        location: job
        for location, job in jobs_of(workflows)
        if REQUIRED_STATUS_NAMES.intersection(status_names(job))
    }


def unguarded_required_statuses(workflows: Workflows) -> list[str]:
    produced = [
        (location, name)
        for location, job in jobs_of(workflows)
        for name in status_names(job)
    ]
    gating = required_status_jobs(workflows)
    names = [name for _, name in produced]
    return [
        *(
            f"{required}: produced {names.count(required)} times"
            for required in sorted(REQUIRED_STATUS_NAMES)
            if names.count(required) != 1
        ),
        *(
            f"{location}: unresolved name {name}"
            for location, name in produced
            if may_render_a_required_status(name)
        ),
        *(
            f"{location}: condition {job.get('if')}"
            for location, job in gating.items()
            if job.get("if") != GATING_JOB_CONDITIONS.get(location)
        ),
        *(
            f"{location}: needs without always()"
            for location, job in gating.items()
            if needs_of(job) and "always()" not in str(job.get("if", ""))
        ),
        *(
            f"{location}: continues on error"
            for location, job in gating.items()
            if "continue-on-error" in job
            or any("continue-on-error" in step for step in step_list(job))
        ),
    ]


def passing_value(expression: object) -> str:
    inner = str(expression).removeprefix("${{").removesuffix("}}").strip()
    if inner == "skipped":
        return inner
    if "==" in inner or "!=" in inner:
        return "false"
    if inner.endswith((".result", ".outcome")):
        return "success"
    if inner.endswith((".outputs.verified", ".outputs.full", ".outputs.browser")):
        return "true"
    if inner == "github.event_name":
        return "schedule"
    if inner == MACOS_OFFLINE_BUILD_OUTPUT:
        return MACOS_OFFLINE_BUILD
    if inner == MACOS_TYPE_OUTPUT:
        return f"pyright:{MACOS_OFFLINE_BUILD}"
    return ""


def recorded(output: Path) -> str:
    return output.read_text() if output.exists() else ""


def run_gate(
    gate: dict[str, object], values: dict[str, str], output: Path
) -> subprocess.CompletedProcess[bytes]:
    environment = {
        name: value for name, value in os.environ.items() if name not in values
    }
    environment.update(values)
    environment["GITHUB_OUTPUT"] = str(output)
    environment["GITHUB_STEP_SUMMARY"] = str(output.with_suffix(".md"))
    return subprocess.run(
        ["/bin/bash", "-e", "-c", str(gate.get("run", ""))],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        check=False,
        timeout=5,
    )


def matrix_scenarios(
    location: str, job: dict[str, object]
) -> list[dict[str, str]] | None:
    conditions = " ".join(str(step.get("if", "")) for step in step_list(job))
    keys = set(MATRIX_REFERENCE.findall(conditions))
    if location in COMPUTED_MATRIX_ROWS:
        keys.update(("os", "python", "lane"))
    rows = gate_rows(location, job)
    if rows is None:
        return None
    scenarios: list[dict[str, str]] = []
    for row in rows or [{}]:
        scenario = {key: str(row.get(key, "")) for key in sorted(keys)}
        if scenario not in scenarios:
            scenarios.append(scenario)
    return scenarios


def expected_outcome(step: dict[str, object], scenario: dict[str, str]) -> str:
    condition = str(step.get("if", ""))
    if "needs.change-scope.outputs.full == 'false'" in condition:
        return "skipped"
    if condition == "${{ always() && startsWith(matrix.lane, 'general-') }}":
        return "success" if scenario["lane"].startswith("general-") else "skipped"
    if LINUX_STORAGE_TESTS_CONDITION in condition:
        return (
            "skipped"
            if scenario.get("lane") == STATIC_CHECK_LANE
            and scenario.get("python") != "3.11.18"
            else "success"
        )
    for key, value in scenario.items():
        admitted = re.findall(rf"matrix\.{re.escape(key)} == '([^']*)'", condition)
        excluded = re.findall(rf"matrix\.{re.escape(key)} != '([^']*)'", condition)
        if (admitted and value not in admitted) or value in excluded:
            return "skipped"
    return "success"


def matrix_context(job: dict[str, object], scenario: dict[str, str]) -> dict[str, str]:
    context: dict[str, str] = {}
    for name, expression in table(job.get("env", {})).items():
        reference = MATRIX_VALUE.fullmatch(str(expression))
        if reference is not None and reference[1] in scenario:
            context[str(name)] = scenario[reference[1]]
        elif source := SCAFFOLD_IDENTITY_EXPRESSIONS.get(str(name)):
            if expression == "${{ " + source + " }}":
                context[str(name)] = SCAFFOLD_CONTEXT_VALUES[source]
    return context


def passing_values(
    job: dict[str, object], gate: dict[str, object], scenario: dict[str, str]
) -> dict[str, str]:
    steps = {str(step["id"]): step for step in step_list(job) if "id" in step}
    values: dict[str, str] = {}
    for name, expression in table(gate.get("env", {})).items():
        inner = str(expression).removeprefix("${{").removesuffix("}}").strip()
        outcome = STEP_OUTCOME.fullmatch(inner)
        values[str(name)] = (
            expected_outcome(steps[outcome[1]], scenario)
            if outcome is not None and outcome[1] in steps
            else passing_value(expression)
        )
    return values


def misbehaving_gate(
    location: str, job: dict[str, object], gate: dict[str, object], workspace: Path
) -> list[str]:
    outputs = table(job.get("outputs", {}))
    scenarios = matrix_scenarios(location, job)
    if scenarios is None:
        return [f"{location}: computed matrix without reviewed rows"]
    violations: list[str] = []
    for scenario in scenarios:
        label = "-".join([location, *scenario.values()])
        context = matrix_context(job, scenario)
        passing = passing_values(job, gate, scenario)
        complete = workspace / f"{label}-complete"
        result = run_gate(gate, {**context, **passing}, complete)
        proof = "verified=true\n" if "verified" in outputs else ""
        if "offline_build" in outputs and scenario.get("lane") == STATIC_CHECK_LANE:
            proof = f"offline_build={MACOS_OFFLINE_BUILD}\n"
        if "type_checks" in outputs and scenario.get("lane") == MACOS_TYPE_CHECK_LANE:
            proof = f"type_checks=pyright:{MACOS_OFFLINE_BUILD}\n"
        if result.returncode != 0 or recorded(complete) != proof:
            violations.append(f"{label}: refuses complete success")
        for name, value in passing.items():
            output = workspace / f"{label}-{name}"
            flipped = {**context, **passing, name: FLIPPED.get(value, "unexpected")}
            if run_gate(gate, flipped, output).returncode == 0 or recorded(output):
                violations.append(f"{label}: accepts a failed {name}")
    return violations


def ignored_inputs(
    location: str, job: dict[str, object], gate: dict[str, object]
) -> list[str]:
    declared = " ".join(str(value) for value in table(gate.get("env", {})).values())
    needs = needs_of(job) if "always()" in str(job.get("if", "")) else []
    references = [
        *(f"needs.{need}.result" for need in needs),
        *(
            f"steps.{step['id']}.outcome"
            for step in step_list(job)
            if "id" in step
            and step is not gate
            and f"{location}:{step['id']}" not in UNGATED_STEPS
        ),
    ]
    return [
        f"{location}: gate ignores {reference}"
        for reference in references
        if re.search(rf"(?<![\w.-]){re.escape(reference)}(?![\w-])", declared) is None
    ]


def unsound_gate(location: str, job: dict[str, object], workspace: Path) -> list[str]:
    gate = step_list(job)[-1]
    command = shlex.split(str(gate.get("run", "")).replace("\\\n", " "))
    violations = [
        *(
            [f"{location}: gate runs {gate.get('if')}"]
            if gate.get("if") != ALWAYS
            else []
        ),
        *(
            [f"{location}: gate runs {command[:3]}"]
            if command[:3] != ["bash", GATE_SCRIPT, GATE_JOBS[location]]
            else []
        ),
        *(
            [f"{location}: continues on error"]
            if "continue-on-error" in job
            or any("continue-on-error" in step for step in step_list(job))
            else []
        ),
        *ignored_inputs(location, job, gate),
    ]
    return [*violations, *misbehaving_gate(location, job, gate, workspace)]


def gate_inventory_violations(workflows: Workflows) -> list[str]:
    jobs = dict(jobs_of(workflows))
    required = required_status_jobs(workflows)
    undeclared = [
        f"{location}: proof or required status without a gate"
        for location, job in jobs.items()
        if location not in GATE_JOBS
        and location not in PROOF_ORIGINS
        and (
            "verified" in table(job.get("outputs", {}))
            or (location in required and "always()" in str(job.get("if", "")))
        )
    ]
    missing = [f"{location}: missing" for location in GATE_JOBS if location not in jobs]
    return [*undeclared, *missing]


def git_environment(home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Workflow Test",
        "GIT_AUTHOR_EMAIL": "workflow@example.invalid",
        "GIT_COMMITTER_NAME": "Workflow Test",
        "GIT_COMMITTER_EMAIL": "workflow@example.invalid",
    }


def git_executable() -> str:
    executable = shutil.which("git")
    assert executable is not None
    return executable


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        [git_executable(), "-C", str(repository), *arguments],
        env=git_environment(repository.parent),
        capture_output=True,
        check=True,
        timeout=10,
    )
    return result.stdout.decode().strip()


def commit_classifier(repository: Path, source: str) -> str:
    program = repository / "scripts/ci/editorial_scope.py"
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(source)
    git(repository, "add", "scripts/ci/editorial_scope.py")
    git(repository, "commit", "-q", "-m", "classifier")
    return git(repository, "rev-parse", "HEAD")


def classifier_repository(
    workspace: Path, base_program: str = CLASSIFIER_PROGRAM.format(origin="base")
) -> tuple[Path, dict[str, str]]:
    repository = workspace / "repository"
    repository.mkdir()
    git(repository, "init", "-q")
    base = commit_classifier(repository, base_program)
    head = commit_classifier(repository, CLASSIFIER_PROGRAM.format(origin="head"))
    return repository, {
        "github.event.pull_request.base.sha": base,
        "github.event.pull_request.head.sha": head,
        "github.event_name": "pull_request",
    }


def classifier_step(workflows: Workflows) -> dict[str, object]:
    job = job_of(workflows, "ci.yml", "change-scope")
    return next(step for step in step_list(job) if step.get("id") == "scope")


def classification(
    workflows: Workflows, directory: Path, context: dict[str, str]
) -> tuple[int, str]:
    workspace = directory.parent
    step = classifier_step(workflows)
    output = workspace / "classification"
    declared = {
        str(name): context.get(
            str(value).removeprefix("${{").removesuffix("}}").strip(), ""
        )
        for name, value in table(step.get("env", {})).items()
    }
    result = subprocess.run(
        ["/bin/bash", "-e", "-c", str(step.get("run", ""))],
        cwd=directory,
        env={
            **git_environment(workspace),
            **declared,
            "GIT_TRACE2_EVENT": str(workspace / "git-trace"),
            "GITHUB_OUTPUT": str(output),
            "TMPDIR": str(workspace),
        },
        capture_output=True,
        check=False,
        timeout=10,
    )
    return result.returncode, recorded(output)


def classifier_violations(workflows: Workflows, workspace: Path) -> list[str]:
    job = job_of(workflows, "ci.yml", "change-scope")
    repository, context = classifier_repository(workspace)
    output = classification(workflows, repository, context)
    return [
        *(
            [f"ci.yml:change-scope: outputs {job.get('outputs')}"]
            if job.get("outputs") != CLASSIFIER_OUTPUTS
            else []
        ),
        *(["ci.yml:change-scope: conditional job"] if "if" in job else []),
        *(
            ["ci.yml:change-scope: conditional classifier"]
            if "if" in classifier_step(workflows)
            else []
        ),
        *(
            [f"ci.yml:change-scope: classified {output!r}"]
            if output != (0, CLASSIFIED_FROM_BASE)
            else []
        ),
    ]


def rewrite_run(step: dict[str, object], old: str, new: str) -> None:
    run = str(step["run"])
    assert old in run
    step["run"] = run.replace(old, new)


def unpin_checkout_to_a_tag(workflows: Workflows) -> None:
    step_list(job_of(workflows, "ci.yml", "links"))[0]["uses"] = "actions/checkout@v7"


def pin_checkout_to_an_unreviewed_commit(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "ci.yml", "links"))[0]
    step["uses"] = f"actions/checkout@{UNREVIEWED_COMMIT}"


def add_an_unreviewed_action(workflows: Workflows) -> None:
    steps = cast(list[object], job_of(workflows, "gitleaks.yml", "scan")["steps"])
    steps.append({"uses": f"example/action@{UNREVIEWED_COMMIT}"})


def call_a_reusable_workflow_by_tag(workflows: Workflows) -> None:
    job = job_of(workflows, "osv-scanner.yml", "pull-request")
    job["uses"] = f"{action_name(job['uses'])}@v2"


@pytest.mark.parametrize(
    "mutation",
    [
        unpin_checkout_to_a_tag,
        pin_checkout_to_an_unreviewed_commit,
        add_an_unreviewed_action,
        call_a_reusable_workflow_by_tag,
    ],
)
def test_pin_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unpinned_actions(workflows)

    assert violations


def test_actions_are_pinned_to_reviewed_full_commits() -> None:
    workflows = repository_workflows()

    violations = unpinned_actions(workflows)

    assert action_references(workflows)
    assert violations == []


def cache_steps(job: dict[str, object]) -> list[dict[str, object]]:
    return [
        step
        for step in step_list(job)
        if "uses" in step and action_repository(str(step["uses"])) == "actions/cache"
    ]


def bound_cache(inputs: dict[str, object]) -> bool:
    key = inputs.get("key")
    return (
        {name: value for name, value in inputs.items() if name != "key"}
        == ACQUISITION_CACHE_INPUTS
        and isinstance(key, str)
        and ACQUISITION_CACHE_KEY.fullmatch(key) is not None
    )


def unbound_caches(workflows: Workflows) -> list[str]:
    return [
        f"{location}: {step.get('with')}"
        for location, job in jobs_of(workflows)
        for step in cache_steps(job)
        if not bound_cache(table(step.get("with", {})))
    ]


def links_cache_inputs(workflows: Workflows) -> dict[str, object]:
    return table(cache_steps(job_of(workflows, "ci.yml", "links"))[0]["with"])


def drop_the_manifest_digest_from_a_cache_key(workflows: Workflows) -> None:
    inputs = links_cache_inputs(workflows)
    inputs["key"] = "kora-acquisitions-${{ runner.os }}-${{ runner.arch }}-lychee"


def drop_the_manifest_digest_from_the_macos_lane_cache(workflows: Workflows) -> None:
    step = cache_steps(job_of(workflows, "ci.yml", "scaffold-tests-macos"))[0]
    table(step["with"])["key"] = (
        "kora-acquisitions-${{ runner.os }}-${{ runner.arch }}-node-uv-python-"
        "${{ matrix.python }}"
    )


def restore_a_prefix_matched_cache(workflows: Workflows) -> None:
    links_cache_inputs(workflows)["restore-keys"] = "kora-acquisitions-"


def cache_another_directory(workflows: Workflows) -> None:
    links_cache_inputs(workflows)["path"] = "~/.cache"


def share_a_cache_across_operating_systems(workflows: Workflows) -> None:
    links_cache_inputs(workflows)["enableCrossOsArchive"] = True


def restore_through_the_cache_subaction(workflows: Workflows) -> None:
    steps = cast(list[object], job_of(workflows, "ci.yml", "markdown")["steps"])
    commit = REVIEWED_ACTION_COMMITS["actions/cache"]
    steps.insert(
        1,
        {"uses": f"actions/cache/restore@{commit}", "with": {"path": "~", "key": "k"}},
    )


@pytest.mark.parametrize(
    "mutation",
    [
        drop_the_manifest_digest_from_a_cache_key,
        drop_the_manifest_digest_from_the_macos_lane_cache,
        restore_a_prefix_matched_cache,
        cache_another_directory,
        share_a_cache_across_operating_systems,
        restore_through_the_cache_subaction,
    ],
)
def test_cache_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unbound_caches(workflows)

    assert violations


def test_caches_restore_only_the_acquisition_store_under_its_pinned_digest() -> None:
    workflows = repository_workflows()

    violations = unbound_caches(workflows)

    assert any(cache_steps(job) for _, job in jobs_of(workflows))
    assert violations == []


def grant_write_all_to_a_workflow(workflows: Workflows) -> None:
    workflows["ci.yml"]["permissions"] = "write-all"


def drop_the_workflow_permissions(workflows: Workflows) -> None:
    del workflows["gitleaks.yml"]["permissions"]


def widen_the_workflow_permissions(workflows: Workflows) -> None:
    workflows["mutation.yml"]["permissions"] = {"contents": "write"}


def grant_write_all_to_a_job(workflows: Workflows) -> None:
    job_of(workflows, "codeql.yml", "analyze")["permissions"] = "write-all"


def grant_an_unlisted_write_scope(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "scaffold-tests")
    job["permissions"] = {"contents": "read", "pull-requests": "write"}


def move_an_allowed_write_scope(workflows: Workflows) -> None:
    job = job_of(workflows, "codeql.yml", "analyze")
    job["permissions"] = {**table(job["permissions"]), "contents": "write"}


def pass_secrets_to_a_reusable_workflow(workflows: Workflows) -> None:
    job_of(workflows, "osv-scanner.yml", "full-scan")["secrets"] = "inherit"


def persist_checkout_credentials(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "ci.yml", "markdown"))[0]
    table(step["with"])["persist-credentials"] = True


def checkout_with_default_credentials(workflows: Workflows) -> None:
    del step_list(job_of(workflows, "codeql.yml", "analyze"))[0]["with"]


def let_a_daily_lane_write_issues(workflows: Workflows) -> None:
    job = job_of(workflows, "daily-lanes.yml", "lifetime-tests")
    job["permissions"] = {"contents": "read", "issues": "write"}


def report_issues_from_any_branch(workflows: Workflows) -> None:
    job_of(workflows, "daily-lanes.yml", "report")["if"] = "${{ always() }}"


def report_issues_from_master_or_any_branch(workflows: Workflows) -> None:
    job = job_of(workflows, "daily-lanes.yml", "report")
    job["if"] = "${{ always() || github.ref == 'refs/heads/master' }}"


def report_issues_from_every_branch_but_master(workflows: Workflows) -> None:
    job = job_of(workflows, "daily-lanes.yml", "report")
    job["if"] = "${{ always() && !(github.ref == 'refs/heads/master') }}"


def report_master_lanes_from_pull_requests(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "report-master-lanes")
    job["if"] = "${{ always() && github.ref == 'refs/heads/master' }}"


def let_a_ci_lane_write_issues(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "scaffold-tests-macos-general")
    job["permissions"] = {"contents": "read", "issues": "write"}


def drop_the_master_lane_report(workflows: Workflows) -> None:
    del table(workflows["ci.yml"]["jobs"])["report-master-lanes"]


@pytest.mark.parametrize(
    "mutation",
    [
        grant_write_all_to_a_workflow,
        drop_the_workflow_permissions,
        widen_the_workflow_permissions,
        grant_write_all_to_a_job,
        grant_an_unlisted_write_scope,
        move_an_allowed_write_scope,
        pass_secrets_to_a_reusable_workflow,
        persist_checkout_credentials,
        checkout_with_default_credentials,
        let_a_daily_lane_write_issues,
        report_issues_from_any_branch,
        report_issues_from_master_or_any_branch,
        report_issues_from_every_branch_but_master,
        report_master_lanes_from_pull_requests,
        let_a_ci_lane_write_issues,
        drop_the_master_lane_report,
    ],
)
def test_permission_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = excess_token_access(workflows)

    assert violations


def test_workflow_and_job_permissions_are_minimal() -> None:
    workflows = repository_workflows()

    violations = excess_token_access(workflows)
    granted_writes = {
        f"{location}:{scope}"
        for location, job in jobs_of(workflows)
        for scope, access in table(job.get("permissions", {})).items()
        if access == "write"
    }

    assert violations == []
    assert granted_writes == ALLOWED_WRITE_SCOPES


@pytest.mark.parametrize(
    ("tag", "on_master", "accepted"),
    [
        ("v0.3.0", True, True),
        ("v0.3.0", False, False),
        ("v0.3.0-rc.1", True, False),
        ("v0.3.0\nartifact=injected", True, False),
    ],
)
def test_release_event_binds_the_build_to_the_selected_tag_and_master_history(
    tmp_path: Path, tag: str, on_master: bool, accepted: bool
) -> None:
    workflow = workflow_document("packages.yml")
    source = table(table(workflow["jobs"])["source"])
    step = step_list(source)[-1]
    for path in (
        "scripts/release/version.py",
        "pyproject.toml",
        "uv.lock",
        "web/package.json",
        "tests/fixtures/provider_tooling/project.toml",
    ):
        destination = tmp_path / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, destination)
    git(tmp_path, "init", "-q", "-b", "master")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "first")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "tagged")
    sha = git(tmp_path, "rev-parse", "HEAD")
    git(
        tmp_path,
        "update-ref",
        "refs/remotes/origin/master",
        "HEAD" if on_master else "HEAD^",
    )
    output = tmp_path / "output"

    result = subprocess.run(
        ["/bin/bash", "-e", "-c", str(step["run"])],
        cwd=tmp_path,
        env={
            **git_environment(tmp_path),
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_EVENT_NAME": "release",
            "GITHUB_REF": f"refs/tags/{tag}",
            "GITHUB_SHA": sha,
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_OUTPUT": str(output),
            "RELEASE_TAG": tag,
            "RELEASE_ID": "12345678",
        },
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert (result.returncode == 0) is accepted
    if accepted:
        assert (
            output.read_text() == f"tag={tag}\nartifact=kora-{sha}-2-12345678-{tag}\n"
        )
    else:
        assert not output.exists()


def test_only_owner_release_builds_can_request_publication_from_master() -> None:
    packages = workflow_document("packages.yml")
    workflow = workflow_document("publish.yml")
    master = (
        "github.repository == 'realkarych/kora' && github.ref == 'refs/heads/master'"
    )
    checkout = {
        "uses": "actions/checkout@" + REVIEWED_ACTION_COMMITS["actions/checkout"],
        "with": {"fetch-depth": 0, "persist-credentials": False},
    }

    source = table(table(packages["jobs"])["source"])
    jobs = table(workflow["jobs"])
    review = table(jobs["review"])
    publish = table(jobs["publish"])
    pypi = table(jobs["pypi"])

    assert table(packages["on"])["release"] == {"types": ["published"]}
    assert source["if"] == (
        "github.event_name != 'release' || (github.repository == 'realkarych/kora'"
        " && github.event.release.prerelease && (github.actor == 'realkarych'"
        " || github.actor == 'klukashka'))"
    )
    assert packages["name"] == "Release packages"
    assert workflow["on"] == PUBLISH_TRIGGER
    assert set(jobs) == {"review", "publish", "pypi"}
    assert review["if"] == (
        master + " && github.event.workflow_run.event == 'release'"
        " && github.event.workflow_run.conclusion == 'success'"
        " && github.event.workflow_run.head_repository.id == github.event.repository.id"
        " && (github.event.workflow_run.actor.login == 'realkarych'"
        " || github.event.workflow_run.actor.login == 'klukashka')"
    )
    assert review["permissions"] == {"actions": "read", "contents": "read"}
    assert "environment" not in review
    assert review["outputs"] == {
        "tag": "${{ steps.candidate.outputs.tag }}",
        "review": "${{ steps.candidate.outputs.review }}",
    }
    assert publish["if"] == master + " && needs.review.outputs.review != ''"
    assert publish["needs"] == "review"
    assert publish["environment"] == "kora-release"
    assert publish["permissions"] == {
        "actions": "write",
        "contents": "write",
        "pages": "read",
    }
    assert publish["concurrency"] == {
        "group": "kora-publication",
        "cancel-in-progress": False,
    }
    assert pypi["needs"] == ["review", "publish"]
    assert pypi["if"] == publish["if"]
    assert pypi["environment"] == "kora-release"
    assert pypi["concurrency"] == publish["concurrency"]
    assert pypi["permissions"] == {
        "actions": "read",
        "contents": "read",
        "id-token": "write",
    }
    for job in (review, publish, pypi):
        assert job["runs-on"] == "ubuntu-24.04"
        assert "continue-on-error" not in job
        assert "env" not in job
        assert step_list(job)[0] == checkout
        for step in step_list(job):
            assert "if" not in step
            assert "continue-on-error" not in step
    assert [step.get("run") for step in step_list(review)] == [
        None,
        "scripts/release/candidate.sh review",
    ]
    assert [step.get("run") for step in step_list(publish)] == [
        None,
        "scripts/release/candidate.sh download",
        "scripts/release/sign-candidate.sh",
        "scripts/release/publish.sh",
    ]
    assert step_list(publish)[1]["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "APPROVED": "${{ needs.review.outputs.review }}",
    }

    assert step_list(pypi) == [
        checkout,
        {
            "name": "Verify the approved candidate for the latest release",
            "id": "download",
            "env": step_list(publish)[1]["env"],
            "run": "scripts/release/candidate.sh pypi",
        },
        {
            "name": "Publish the approved SDK with OIDC",
            "run": (
                "archive=$(python3 -I scripts/ci/acquire.py fetch "
                '"$RUNNER_TEMP/kora-acquisitions" '
                "uv-0.13.15-x86_64-unknown-linux-gnu)\n"
                'tar -xzf "$archive" -C "$RUNNER_TEMP" uv-x86_64-unknown-linux-gnu/uv\n'
                '"$RUNNER_TEMP/uv-x86_64-unknown-linux-gnu/uv" publish --no-config '
                "--trusted-publishing always \\\n"
                "  --check-url https://pypi.org/simple "
                '"$RUNNER_TEMP/kora-release/candidate/sdk/"*\n'
            ),
        },
    ]


def test_pages_publishes_only_the_checked_master_build() -> None:
    workflows = repository_workflows()
    master = (
        "github.repository == 'realkarych/kora' && github.ref == 'refs/heads/master'"
        " && (github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
    )

    build = job_of(workflows, "pages.yml", "build")
    steps = step_list(build)
    deploy = job_of(workflows, "pages.yml", "deploy")

    assert "permissions" not in build
    assert "environment" not in build
    assert "continue-on-error" not in build
    assert all("continue-on-error" not in step for step in steps)
    assert "if" not in steps[-3]
    assert steps[-3]["run"] == (
        "uv sync --locked --no-build --no-dev --no-install-project\n"
        "PYTHONPATH=src uv run --no-sync python -m scripts.ci.check_docs\n"
    )
    assert steps[-2] == {
        "name": "Include the signed APT repository",
        "if": master,
        "run": "scripts/release/pages.sh docs/dist",
    }
    assert steps[-1] == {
        "uses": "actions/upload-pages-artifact@"
        + REVIEWED_ACTION_COMMITS["actions/upload-pages-artifact"],
        "if": master,
        "with": {"path": "docs/dist"},
    }
    assert deploy == {
        "if": master,
        "needs": "build",
        "runs-on": "ubuntu-24.04",
        "timeout-minutes": 10,
        "permissions": {"pages": "write", "id-token": "write"},
        "environment": {
            "name": "github-pages",
            "url": "${{ steps.deployment.outputs.page_url }}",
        },
        "steps": [
            {
                "name": "Publish to GitHub Pages",
                "id": "deployment",
                "uses": "actions/deploy-pages@"
                + REVIEWED_ACTION_COMMITS["actions/deploy-pages"],
            }
        ],
    }


@pytest.mark.parametrize(
    ("ref", "publish"),
    [
        ("", True),
        ("refs/heads/gh-pages", False),
        ("refs/tags/v1.2.3", False),
        (None, False),
    ],
)
def test_pages_requires_signed_metadata_after_the_first_release(
    tmp_path: Path, ref: str | None, publish: bool
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("Documentation")
    git(tmp_path, "init", "-q", "-b", "master")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "initial")
    if ref:
        git(tmp_path, "update-ref", ref, "HEAD")
    if ref is not None:
        git(tmp_path, "remote", "add", "origin", str(tmp_path))
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/sh\necho '302 https://github.com/realkarych/kora/releases/tag/v1.2.3'\n"
    )
    curl.chmod(0o700)

    result = subprocess.run(
        [str(ROOT / "scripts/release/pages.sh"), str(site)],
        cwd=tmp_path,
        env={
            **git_environment(tmp_path),
            "GIT_ALLOW_PROTOCOL": "file",
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        },
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert (result.returncode == 0) is publish
    assert (site / "index.html").read_text() == "Documentation"
    assert not (site / "apt").exists()


def subscribe_to_pull_request_target(workflows: Workflows) -> None:
    table(workflows["ci.yml"]["on"])["pull_request_target"] = {
        "types": ["opened", "synchronize", "reopened"]
    }


def trigger_only_on_pull_request_target(workflows: Workflows) -> None:
    workflows["gitleaks.yml"]["on"] = "pull_request_target"


def list_pull_request_target(workflows: Workflows) -> None:
    workflows["codeql.yml"]["on"] = ["push", "pull_request_target"]


def follow_another_workflow_run(workflows: Workflows) -> None:
    table(workflows["storage.yml"]["on"])["workflow_run"] = {
        "workflows": ["CI"],
        "types": ["completed"],
    }


def answer_issue_comments(workflows: Workflows) -> None:
    table(workflows["mutation.yml"]["on"])["issue_comment"] = {"types": ["created"]}


def accept_repository_dispatch(workflows: Workflows) -> None:
    table(workflows["conformance-lifetime.yml"]["on"])["repository_dispatch"] = None


@pytest.mark.parametrize(
    "mutation",
    [
        subscribe_to_pull_request_target,
        trigger_only_on_pull_request_target,
        list_pull_request_target,
        follow_another_workflow_run,
        answer_issue_comments,
        accept_repository_dispatch,
    ],
)
def test_trigger_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unreviewed_triggers(workflows)

    assert violations


def test_workflows_use_only_reviewed_triggers() -> None:
    workflows = repository_workflows()

    violations = unreviewed_triggers(workflows)

    assert violations == []


def add_pytest_options_to_a_step(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "ci.yml", "scaffold-tests"))[-1]
    table(step["env"])["PYTEST_ADDOPTS"] = "--deselect=tests"


def preload_a_library_for_a_job(workflows: Workflows) -> None:
    table(job_of(workflows, "ci.yml", "cel-producer")["env"])["LD_PRELOAD"] = "x.so"


def insert_a_library_for_a_workflow(workflows: Workflows) -> None:
    workflows["codeql.yml"]["env"] = {"DYLD_INSERT_LIBRARIES": "x.dylib"}


def source_a_shell_file_for_a_job(workflows: Workflows) -> None:
    job_of(workflows, "storage.yml", "storage-evidence")["env"] = {"BASH_ENV": "x"}


def compute_an_opaque_environment(workflows: Workflows) -> None:
    job_of(workflows, "ci.yml", "markdown")["env"] = "${{ fromJSON(vars.OVERRIDES) }}"


@pytest.mark.parametrize(
    "mutation",
    [
        add_pytest_options_to_a_step,
        preload_a_library_for_a_job,
        insert_a_library_for_a_workflow,
        source_a_shell_file_for_a_job,
        compute_an_opaque_environment,
    ],
)
def test_environment_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = environment_overrides(workflows)

    assert violations


def test_no_workflow_environment_overrides_tests_or_command_lookup() -> None:
    workflows = repository_workflows()

    violations = environment_overrides(workflows)

    assert violations == []


def echo_the_pull_request_title(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "ci.yml", "links"))[-1]
    step["run"] = f"{step['run']}\necho '${{{{ github.event.pull_request.title }}}}'"


def check_out_the_head_branch_by_name(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "ci.yml", "markdown"))[-1]
    step["run"] = f"git switch ${{{{ github.head_ref }}}}\n{step['run']}"


def interpolate_a_dispatch_input(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "mutation.yml", "audit"))[-1]
    step["run"] = f"{step['run']} ${{{{ inputs.report }}}}"


def print_the_token(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "gitleaks.yml", "scan"))[1]
    step["run"] = "echo ${{ github.token }}"


def pass_a_secret_through_the_environment(workflows: Workflows) -> None:
    job_of(workflows, "ci.yml", "markdown")["env"] = {
        "PUBLISH_TOKEN": "${{ secrets.PUBLISH_TOKEN }}"
    }


def hand_the_token_to_an_action(workflows: Workflows) -> None:
    step = step_list(job_of(workflows, "codeql.yml", "analyze"))[0]
    table(step["with"])[CHECKOUT_AUTHENTICATION_INPUT] = "${{ github.token }}"


@pytest.mark.parametrize(
    "mutation",
    [
        echo_the_pull_request_title,
        check_out_the_head_branch_by_name,
        interpolate_a_dispatch_input,
        print_the_token,
        pass_a_secret_through_the_environment,
        hand_the_token_to_an_action,
    ],
)
def test_interpolation_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unsafe_interpolations(workflows)

    assert violations


def test_scripts_interpolate_no_untrusted_or_secret_context() -> None:
    workflows = repository_workflows()

    violations = unsafe_interpolations(workflows)

    assert violations == []
    assert set(secret_sites(workflows)) == ALLOWED_SECRET_SITES


def rename_the_secret_scan(workflows: Workflows) -> None:
    job_of(workflows, "gitleaks.yml", "scan")["name"] = "Secrets"


def drop_a_scaffold_join_row(workflows: Workflows) -> None:
    matrix = table(table(job_of(workflows, "ci.yml", "scaffold")["strategy"])["matrix"])
    cast(list[object], matrix["include"]).pop()


def drop_the_pull_request_dependency_scan(workflows: Workflows) -> None:
    del table(workflows["osv-scanner.yml"]["jobs"])["pull-request"]


def duplicate_the_browser_status(workflows: Workflows) -> None:
    jobs = table(workflows["ci.yml"]["jobs"])
    jobs["browser-copy"] = {**job_of(workflows, "ci.yml", "browser"), "if": "false"}


def duplicate_a_scaffold_status_through_a_product_matrix(workflows: Workflows) -> None:
    jobs = table(workflows["ci.yml"]["jobs"])
    jobs["scaffold-copy"] = {
        "name": "Scaffold (${{ matrix.os }}, Python ${{ matrix.python }})",
        "runs-on": "ubuntu-24.04",
        "strategy": {"matrix": {"os": ["macos-15"], "python": ["3.11.17"]}},
        "steps": [{"run": "true"}],
    }


def skip_the_browser_status_after_a_failed_need(workflows: Workflows) -> None:
    del job_of(workflows, "ci.yml", "browser")["if"]


def condition_the_secret_scan(workflows: Workflows) -> None:
    job_of(workflows, "gitleaks.yml", "scan")["if"] = "github.event_name == 'push'"


def let_the_cel_status_continue_on_error(workflows: Workflows) -> None:
    job_of(workflows, "ci.yml", "cel-measurements")["continue-on-error"] = True


def let_a_secret_scan_step_continue_on_error(workflows: Workflows) -> None:
    step_list(job_of(workflows, "gitleaks.yml", "scan"))[2]["continue-on-error"] = True


def make_markdown_lint_wait_for_another_job(workflows: Workflows) -> None:
    job_of(workflows, "ci.yml", "markdown")["needs"] = ["change-scope"]


@pytest.mark.parametrize(
    "mutation",
    [
        rename_the_secret_scan,
        drop_a_scaffold_join_row,
        drop_the_pull_request_dependency_scan,
        duplicate_the_browser_status,
        duplicate_a_scaffold_status_through_a_product_matrix,
        skip_the_browser_status_after_a_failed_need,
        condition_the_secret_scan,
        let_the_cel_status_continue_on_error,
        let_a_secret_scan_step_continue_on_error,
        make_markdown_lint_wait_for_another_job,
    ],
)
def test_status_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = unguarded_required_statuses(workflows)

    assert violations


def test_protected_statuses_come_from_unconditional_gating_jobs() -> None:
    workflows = repository_workflows()

    violations = unguarded_required_statuses(workflows)

    assert violations == []


def replace_a_gate_with_success(job: dict[str, object]) -> None:
    step_list(job)[-1]["run"] = "exit 0"


def drop_the_scaffold_proof_requirement(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    rewrite_run(gate, " \\\n  EVIDENCE_VERIFIED=true", "")


def drop_a_producer_outcome_requirement(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    rewrite_run(gate, "  PRICING_UPLOAD_OUTCOME=success \\\n", "")


def disable_a_gate(job: dict[str, object]) -> None:
    step_list(job)[-1]["if"] = "false"


def let_a_measurement_continue_on_error(job: dict[str, object]) -> None:
    step = next(step for step in step_list(job) if step.get("id") == "measurement")
    step["continue-on-error"] = True


def add_an_ungated_step(job: dict[str, object]) -> None:
    steps = cast(list[object], job["steps"])
    steps.insert(len(steps) - 1, {"id": "extra_measurement", "run": "true"})


def ignore_a_needed_job(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    del table(gate["env"])["CEL_RESULT"]


def drop_the_static_check_outcome(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    del table(gate["env"])["STATIC_OUTCOME"]


def skip_the_static_checks(job: dict[str, object]) -> None:
    step = next(step for step in step_list(job) if step.get("id") == "static_checks")
    step["if"] = "false"


def use_unreviewed_matrix(job: dict[str, object]) -> None:
    strategy = table(job["strategy"])
    strategy["matrix"] = "${{ fromJSON(needs.plan.outputs.rows) }}"


def report_timings_in_place_of_verification(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    table(gate["env"])["VERIFICATION_OUTCOME"] = "${{ steps.timings.outcome }}"


def ignore_the_macos_lanes(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    del table(gate["env"])["MACOS_LANES_RESULT"]


def ignore_focused_checks(job: dict[str, object]) -> None:
    gate = step_list(job)[-1]
    del table(gate["env"])["FOCUSED_OUTCOME"]


def wait_for_a_lifetime_shard_without_its_result(job: dict[str, object]) -> None:
    job["needs"] = [*needs_of(job), "storage-probe"]


@pytest.mark.parametrize(
    ("location", "mutate", "reason"),
    [
        (
            SCAFFOLD_JOIN,
            replace_a_gate_with_success,
            "accepts a failed EVIDENCE_RESULT",
        ),
        (
            SCAFFOLD_JOIN,
            drop_the_scaffold_proof_requirement,
            "accepts a failed EVIDENCE_VERIFIED",
        ),
        (
            "daily-lanes.yml:pricing-measurements",
            drop_a_producer_outcome_requirement,
            "accepts a failed PRICING_UPLOAD_OUTCOME",
        ),
        ("storage.yml:storage-evidence", disable_a_gate, "gate runs false"),
        (
            "daily-lanes.yml:resource-measurements",
            let_a_measurement_continue_on_error,
            "continues on error",
        ),
        (
            "daily-lanes.yml:git-publication-measurements",
            add_an_ungated_step,
            "gate ignores steps.extra_measurement.outcome",
        ),
        (
            "ci.yml:cel-measurements",
            ignore_a_needed_job,
            "gate ignores needs.cel-producer.result",
        ),
        (LINUX_LANE_JOB, replace_a_gate_with_success, "accepts a failed TESTS_OUTCOME"),
        (
            LINUX_LANE_JOB,
            drop_the_static_check_outcome,
            "gate ignores steps.static_checks.outcome",
        ),
        (LINUX_LANE_JOB, skip_the_static_checks, "refuses complete success"),
        (
            MACOS_PLATFORM_JOB,
            replace_a_gate_with_success,
            "accepts a failed TESTS_OUTCOME",
        ),
        (
            "daily-lanes.yml:lifetime-tests",
            use_unreviewed_matrix,
            "computed matrix without reviewed rows",
        ),
        (
            "ci.yml:scaffold-evidence",
            ignore_the_macos_lanes,
            "gate ignores needs.scaffold-tests-macos.result",
        ),
        (
            "ci.yml:scaffold-evidence",
            report_timings_in_place_of_verification,
            "gate ignores steps.verification.outcome",
        ),
        (
            "ci.yml:scaffold-evidence",
            ignore_focused_checks,
            "gate ignores steps.focused.outcome",
        ),
        (
            "conformance-lifetime.yml:lifetime-evidence",
            wait_for_a_lifetime_shard_without_its_result,
            "gate ignores needs.storage-probe.result",
        ),
    ],
)
def test_gate_check_refuses_a_mutated_job(
    tmp_path: Path,
    location: str,
    mutate: Callable[[dict[str, object]], None],
    reason: str,
) -> None:
    job = dict(jobs_of(repository_workflows()))[location]
    mutate(job)

    violations = unsound_gate(location, job, tmp_path)

    assert any(message.endswith(f": {reason}") for message in violations), violations


def test_gate_inventory_refuses_an_ungated_proof() -> None:
    workflows = repository_workflows()
    job = job_of(workflows, "daily-lanes.yml", "ir-measurements")
    job["outputs"] = {"verified": "${{ steps.measurement.outcome == 'success' }}"}

    violations = gate_inventory_violations(workflows)

    assert violations == [
        "daily-lanes.yml:ir-measurements: proof or required status without a gate"
    ]


def test_gates_require_every_need_and_step_and_fail_on_each_input(
    tmp_path: Path,
) -> None:
    workflows = repository_workflows()
    jobs = dict(jobs_of(workflows))

    violations = gate_inventory_violations(workflows)
    for location in GATE_JOBS:
        if location in jobs:
            violations.extend(unsound_gate(location, jobs[location], tmp_path))

    assert violations == []


def compute_an_unreviewed_gate_matrix(workflows: Workflows) -> None:
    use_unreviewed_matrix(job_of(workflows, "daily-lanes.yml", "lifetime-tests"))


def choose_the_diagnostic_rows_by_another_expression(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "local-runtime-diagnostics")
    table(table(job["strategy"])["matrix"])["include"] = (
        "${{ fromJSON(needs.scaffold-plan.outputs.linux).include }}"
    )


def keep_macos_in_the_pull_request_diagnostic_rows(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "local-runtime-diagnostics")
    matrix = table(table(job["strategy"])["matrix"])
    complete, _ = str(matrix["include"]).rsplit(" || ", 1)
    matrix["include"] = f"{complete} || {complete.rpartition(' && ')[2]}) }}}}"


def list_the_mutation_tooling_runners_statically(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "mutation-tooling")
    table(table(job["strategy"])["matrix"])["os"] = ["ubuntu-24.04", MACOS]


def choose_another_matrix_key_by_event(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "mutation-tooling")
    matrix = table(table(job["strategy"])["matrix"])
    matrix["python"] = matrix["os"]


def compute_a_matrix_for_a_job_without_a_gate(workflows: Workflows) -> None:
    strategy = table(job_of(workflows, "ci.yml", "mutation-tooling")["strategy"])
    strategy["matrix"] = "${{ fromJSON(needs.scaffold-plan.outputs.linux) }}"


def point_the_linux_lanes_at_the_macos_plan(workflows: Workflows) -> None:
    strategy = table(job_of(workflows, "ci.yml", "scaffold-tests")["strategy"])
    strategy["matrix"] = "${{ fromJSON(needs.scaffold-plan.outputs.macos) }}"


def list_the_linux_lanes_statically(workflows: Workflows) -> None:
    strategy = table(job_of(workflows, "ci.yml", "scaffold-tests")["strategy"])
    strategy["matrix"] = {"include": matrix_rows(SAMPLE_LANE_COUNTS)["linux"]}


@pytest.mark.parametrize(
    "mutation",
    [
        compute_a_matrix_for_a_job_without_a_gate,
        choose_the_diagnostic_rows_by_another_expression,
        keep_macos_in_the_pull_request_diagnostic_rows,
        list_the_mutation_tooling_runners_statically,
        choose_another_matrix_key_by_event,
        point_the_linux_lanes_at_the_macos_plan,
        compute_an_unreviewed_gate_matrix,
        list_the_linux_lanes_statically,
    ],
)
def test_computed_matrix_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = computed_matrix_violations(workflows)

    assert violations


def test_computed_matrices_come_only_from_their_lane_plan_output() -> None:
    workflows = repository_workflows()

    violations = computed_matrix_violations(workflows)

    assert violations == []


def ci_jobs(workflows: Workflows) -> dict[str, dict[str, object]]:
    return dict(jobs_of({"ci.yml": workflows["ci.yml"]}))


def sample_plan() -> Plan:
    return matrix_rows(SAMPLE_LANE_COUNTS)


def bounded_plan(count: int) -> Plan:
    return matrix_rows(
        {key: min(count, general_lane_limit(key)) for key in SAMPLE_LANE_COUNTS}
    )


def excluded_from_pull_requests(location: str, job: dict[str, object]) -> bool:
    return (
        location in NON_PULL_REQUEST_CONDITIONS
        and job.get("if") == NON_PULL_REQUEST_CONDITIONS[location]
    )


def required_jobs(jobs: dict[str, dict[str, object]], location: str) -> set[str]:
    workflow = location.partition(":")[0]
    required: set[str] = set()
    pending = [location]
    while pending:
        current = pending.pop()
        job = jobs.get(current, {})
        if excluded_from_pull_requests(current, job):
            continue
        for need in needs_of(job):
            needed = f"{workflow}:{need}"
            if needed not in required:
                required.add(needed)
                pending.append(needed)
    return required


def runs_static_checks(step: dict[str, object]) -> bool:
    run = str(step.get("run", ""))
    return any(marker in run for marker in STATIC_CHECK_MARKERS)


def focused_step(
    location: str, job: dict[str, object], step: dict[str, object]
) -> bool:
    return (
        location == "ci.yml:scaffold-evidence"
        and job.get("runs-on") == "ubuntu-24.04"
        and step.get("id") == "focused"
        and step.get("if") == "${{ needs.change-scope.outputs.full == 'false' }}"
        and table(step.get("env", {})).get("COMPONENT")
        == "${{ needs.change-scope.outputs.component }}"
    )


def misplaced_static_checks(jobs: dict[str, dict[str, object]]) -> list[str]:
    return [
        f"{location}: static checks in step {item_name(step, index)}"
        for location, job in jobs.items()
        for index, step in enumerate(step_list(job))
        if runs_static_checks(step)
        and not focused_step(location, job, step)
        and not (location == LINUX_LANE_JOB and step.get("id") == "source_checks")
        and not (location == MACOS_PLATFORM_JOB and step.get("id") == "type_checks")
        and (
            location not in (LINUX_LANE_JOB, MACOS_PLATFORM_JOB)
            or step.get("id") != STATIC_CHECK_STEP
        )
    ]


def lane_job_static_violations(location: str, job: dict[str, object]) -> list[str]:
    steps = {str(step["id"]): step for step in step_list(job) if "id" in step}
    if location == MACOS_GENERAL_JOB:
        required = {
            "dependencies",
            "frontend_dependencies",
            "tests",
            "cohort_evidence",
            "evidence_upload",
            "final_sync",
            "workflow_cancellation",
        }
        if (
            set(steps) != required
            or "if" in steps["tests"]
            or steps["tests"].get("run") != "bash scripts/ci/scaffold_lane.sh tests"
            or steps["cohort_evidence"].get("run")
            != "bash scripts/ci/scaffold_lane.sh preserve"
            or steps["cohort_evidence"].get("if")
            != "${{ always() && startsWith(matrix.lane, 'general-') }}"
            or steps["evidence_upload"].get("if") != ALWAYS
            or job.get("defaults") != LANE_JOB_DEFAULTS
        ):
            return [f"{location}: unexpected general test steps"]
        return []
    static = steps.get(STATIC_CHECK_STEP, {})
    commands = tuple(str(static.get("run", "")).splitlines())
    expected = SOURCE_CHECK_COMMANDS + STATIC_CHECK_COMMANDS[1:]
    conditions = dict(STATIC_CHECK_CONDITIONS)
    if location == LINUX_LANE_JOB:
        conditions["tests"] = f"${{{{ {LINUX_STORAGE_TESTS_CONDITION} }}}}"
        conditions["source_checks"] = conditions[STATIC_CHECK_STEP]
        source = steps.get("source_checks", {})
        order = (
            "dependencies",
            "source_checks",
            "frontend_dependencies",
            "distributions",
        )
        if (
            frozenset(source) != STATIC_CHECK_STEP_KEYS
            or tuple(str(source.get("run", "")).splitlines()) != SOURCE_CHECK_COMMANDS
            or tuple(name for name in steps if name in order) != order
        ):
            return [f"{location}: misplaced or incomplete early source checks"]
        expected = STATIC_CHECK_COMMANDS
    elif location == MACOS_PLATFORM_JOB:
        types = steps.get("type_checks", {})
        if frozenset(types) != STATIC_CHECK_STEP_KEYS or str(
            types.get("run", "")
        ).splitlines() != [
            'test "$(git rev-parse HEAD)" = "$KORA_WORKFLOW_REVISION"',
            PYRIGHT_COMMAND,
        ]:
            return [f"{location}: incomplete or modified type checks"]
        conditions["type_checks"] = "${{ matrix.lane == 'type-checks' }}"
    return [
        *(
            [f"{location}: static check commands {commands}"]
            if commands != expected
            else []
        ),
        *(
            [f"{location}: static check step keys {sorted(static)}"]
            if frozenset(static) != STATIC_CHECK_STEP_KEYS
            else []
        ),
        *(
            [f"{location}: defaults {job.get('defaults')}"]
            if job.get("defaults") != LANE_JOB_DEFAULTS
            else []
        ),
        *(
            f"{location}: {identity} runs {steps.get(identity, {}).get('if')}"
            for identity, condition in conditions.items()
            if identity not in steps or steps[identity].get("if") != condition
        ),
    ]


def test_pi_sdk_stage_precedes_tests_in_both_launcher_matrices() -> None:
    workflows = repository_workflows()
    jobs = dict(jobs_of(workflows))
    launcher_jobs = {"ci.yml:scaffold-tests", "ci.yml:scaffold-tests-macos"}
    stage_command = "bash scripts/ci/setup_pi_sdk_witness.sh"

    staged_steps = [
        (location, index, step)
        for location, job in jobs.items()
        for index, step in enumerate(step_list(job))
        if step.get("id") == "pi_sdk_stage" or step.get("run") == stage_command
    ]

    assert {location for location, _, _ in staged_steps} == launcher_jobs
    assert len(staged_steps) == 2
    for location, index, step in staged_steps:
        test_index = next(
            index
            for index, step in enumerate(step_list(jobs[location]))
            if step.get("id") == "tests"
        )
        assert index < test_index
        assert step == {
            "name": "Stage the locked Pi SDK witness",
            "id": "pi_sdk_stage",
            "if": (
                "${{ matrix.lane == 'local-runtime-launch-1' "
                "|| matrix.lane == 'local-runtime-launch-2'"
                + (
                    " || matrix.lane == 'local-runtime-launch-3'"
                    " || matrix.lane == 'local-runtime-launch-4'"
                    " || matrix.lane == 'local-runtime-launch-5'"
                    " || matrix.lane == 'local-runtime-launch-6'"
                    " || matrix.lane == 'local-runtime-launch-7'"
                    if location == "ci.yml:scaffold-tests-macos"
                    else ""
                )
                + " }}"
            ),
            "run": stage_command,
        }


def unrequired_static_check_jobs(
    jobs: dict[str, dict[str, object]], plan: Plan
) -> list[str]:
    required = required_jobs(jobs, SCAFFOLD_JOIN)
    runners = {
        platform: location for location, platform in COMPUTED_MATRIX_ROWS.items()
    }
    violations: list[str] = []
    types = [
        (platform, row["os"], row["python"])
        for platform, rows in plan.items()
        for row in rows
        if row["lane"] == MACOS_TYPE_CHECK_LANE
    ]
    if types != [("macos", MACOS, "3.11.18")] or MACOS_PLATFORM_JOB not in required:
        violations.append("macOS requires one full type check")
    for system, python, _ in ENVIRONMENTS:
        status = f"Scaffold ({system}, Python {python})"
        planned = [
            platform
            for platform, rows in plan.items()
            for row in rows
            if (row["lane"], row["os"], row["python"])
            == (STATIC_CHECK_LANE, system, python)
        ]
        if len(planned) != 1:
            violations.append(f"{status}: {len(planned)} static-check jobs")
        violations.extend(
            f"{status}: does not require {runners[platform]}"
            for platform in planned
            if runners[platform] not in required
        )
    return violations


def static_check_violations(workflows: Workflows, plan: Plan) -> list[str]:
    jobs = ci_jobs(workflows)
    return [
        *misplaced_static_checks(jobs),
        *(
            violation
            for location in COMPUTED_MATRIX_ROWS
            for violation in lane_job_static_violations(location, jobs[location])
        ),
        *unrequired_static_check_jobs(jobs, plan),
    ]


def admitted_macos_parallelism(job: dict[str, object]) -> bool:
    limit = table(job.get("strategy", {})).get("max-parallel")
    return type(limit) is int and 1 <= limit <= MACOS_PARALLEL_LIMIT


def runs_scaffold_work(location: str, job: dict[str, object]) -> bool:
    return any(
        (runs_static_checks(step) and not focused_step(location, job, step))
        or LANE_TEST_COMMAND in str(step.get("run", ""))
        for step in step_list(job)
    )


def pull_request_runners(job: dict[str, object]) -> list[object]:
    matrix = matrix_document(job)
    if isinstance(matrix, str):
        return [MACOS] if matrix == PLANNED_MATRIX.format(platform="macos") else []
    runners: list[object] = []
    for key, value in table(matrix).items():
        by_event = event_matrix_rows(value)
        rows = cast(list[object], value) if by_event is None else by_event[1]
        runners.extend(
            table(row).get("os") if key == "include" else row
            for row in rows
            if key in ("include", "os")
        )
    return runners


def may_request_macos_for_a_pull_request(location: str, job: dict[str, object]) -> bool:
    runner = str(job.get("runs-on", ""))
    if excluded_from_pull_requests(location, job):
        return False
    if runner != "${{ matrix.os }}":
        return MACOS in runner
    return MACOS in pull_request_runners(job)


def pull_request_macos_jobs(jobs: dict[str, dict[str, object]]) -> set[str]:
    return {
        location
        for location, job in jobs.items()
        if may_request_macos_for_a_pull_request(location, job)
    }


def macos_admission_violations(workflows: Workflows, plan: Plan) -> list[str]:
    jobs = ci_jobs(workflows)
    preparer = jobs.get(f"ci.yml:{MACOS_STORAGE_PREPARER}", {})
    return [
        *(
            f"{platform} plan: {row['os']} {row['lane']}"
            for platform, rows in plan.items()
            for row in rows
            if (row["os"] == MACOS) != (platform in MACOS_PLATFORMS)
        ),
        *(
            f"{platform} plan: lane {row['lane']}"
            for platform in MACOS_PLATFORMS
            for row in plan[platform]
            if (
                str(row["lane"]).startswith("general-")
                or row["lane"] == "worker-graphs"
            )
            != (platform == "macos_general")
        ),
        *(
            f"{location}: scaffold work outside the planned lane matrices"
            for location, job in jobs.items()
            if location not in COMPUTED_MATRIX_ROWS
            and runs_scaffold_work(location, job)
        ),
        *(
            f"{location}: strategy {job.get('strategy')}"
            for location, job in jobs.items()
            if COMPUTED_MATRIX_ROWS.get(location) in MACOS_PLATFORMS
            and not admitted_macos_parallelism(job)
        ),
        *(
            [f"{MACOS_STORAGE_PREPARER}: unsequenced preparation"]
            if needs_of(preparer) != ["change-scope"]
            or preparer.get("runs-on") != MACOS
            or preparer.get("timeout-minutes") != 10
            or "strategy" in preparer
            or MACOS_STORAGE_PREPARER not in needs_of(jobs.get(MACOS_PLATFORM_JOB, {}))
            else []
        ),
        *(
            [f"{MACOS_GENERAL_JOB}: runs beside the platform lanes"]
            if "scaffold-tests-macos" not in needs_of(jobs.get(MACOS_GENERAL_JOB, {}))
            else []
        ),
        *(
            [f"{MACOS_GENERAL_JOB}: runs under {general_condition}"]
            if (general_condition := jobs.get(MACOS_GENERAL_JOB, {}).get("if"))
            != MACOS_GENERAL_CONDITION
            else []
        ),
        *(
            f"{location}: requests macOS for a pull request"
            for location in sorted(pull_request_macos_jobs(jobs))
            if location not in PULL_REQUEST_MACOS_JOBS
        ),
        *(
            f"{location}: job concurrency {job['concurrency']}"
            for location, job in jobs.items()
            if location in COMPUTED_MATRIX_ROWS and "concurrency" in job
        ),
    ]


def lane_job_step(workflows: Workflows, job: str, identity: str) -> dict[str, object]:
    steps = step_list(job_of(workflows, "ci.yml", job))
    return next(step for step in steps if step.get("id") == identity)


def test_scaffold_artifact_names_and_download_use_the_same_attempt() -> None:
    workflows = repository_workflows()
    producer_lanes = {
        "scaffold-tests": LINUX_RECEIPT_LANE_EXPRESSION,
        "scaffold-tests-macos": "${{ matrix.lane }}",
        "scaffold-tests-macos-general": "${{ matrix.lane }}",
    }
    attempt_prefix = "scaffold-tests-attempt-${{ github.run_attempt }}-"

    download = lane_job_step(workflows, "scaffold-evidence", "evidence_download")
    uploads = {
        job: lane_job_step(workflows, job, "evidence_upload") for job in producer_lanes
    }

    for job, lane in producer_lanes.items():
        upload = uploads[job]
        assert action_name(upload["uses"]) == "actions/upload-artifact"
        assert table(upload["with"])["name"] == (
            attempt_prefix + "${{ matrix.os }}-${{ matrix.python }}-" + lane
        )
    assert action_name(download["uses"]) == "actions/download-artifact"
    assert table(download["with"])["pattern"] == attempt_prefix + "*"


def test_lane_duration_candidate_follows_complete_master_verification() -> None:
    workflows = repository_workflows()
    job = "scaffold-evidence"
    steps = step_list(job_of(workflows, "ci.yml", job))
    condition = (
        "${{ success() && steps.verification.outcome == 'success' && "
        "github.ref == 'refs/heads/master' && (github.event_name == 'schedule' || "
        "github.event_name == 'workflow_dispatch') }}"
    )

    verification = steps.index(lane_job_step(workflows, job, "verification"))
    generate, upload = steps[verification + 1 : verification + 3]

    assert generate["if"] == upload["if"] == condition
    assert generate["run"] == (
        "uv run --no-sync python -m tests.scaffold_evidence durations scaffold-evidence"
    )
    assert action_name(upload["uses"]) == "actions/upload-artifact"
    assert upload["with"] == {
        "name": "scaffold-durations-attempt-${{ github.run_attempt }}",
        "path": "scripts/ci/lane_durations.json",
        "if-no-files-found": "error",
        "retention-days": 14,
    }


@pytest.mark.parametrize("job", ["scaffold-tests", "scaffold-tests-macos"])
def test_native_launch_has_no_host_fixtures_or_offline_distribution_job(
    job: str,
) -> None:
    workflows = repository_workflows()
    steps = step_list(job_of(workflows, "ci.yml", job))
    local = "(matrix.lane == 'local-runtime' || matrix.lane == 'local-runtime-2')"
    expected = {
        "preparation": "${{ " + local + " }}",
        "teardown": "${{ always() && " + local + " }}",
        "distributions": STATIC_CHECK_CONDITIONS[STATIC_CHECK_STEP],
    }
    if job == "scaffold-tests":
        expected["unit_collisions"] = "${{ " + local + " && runner.os == 'Linux' }}"

    conditions = {
        step.get("id"): step.get("if")
        for step in steps
        if step.get("id")
        in {"unit_collisions", "preparation", "teardown", "distributions"}
    }

    assert conditions == expected


def test_macos_selects_xcode_for_static_checks_source_storage_and_local_runtime() -> (
    None
):
    workflows = repository_workflows()
    job = "scaffold-tests-macos"
    steps = step_list(job_of(workflows, "ci.yml", job))

    xcode = next(step for step in steps if "xcode-select" in str(step.get("run")))

    assert xcode["if"] == (
        "${{ matrix.lane == 'static-checks' || matrix.lane == 'storage-source' "
        "|| matrix.lane == 'local-runtime' "
        "|| matrix.lane == 'local-runtime-2' "
        "|| matrix.lane == 'local-runtime-launch-1' "
        "|| matrix.lane == 'local-runtime-launch-2' "
        "|| matrix.lane == 'local-runtime-launch-3' "
        "|| matrix.lane == 'local-runtime-launch-4' "
        "|| matrix.lane == 'local-runtime-launch-5' "
        "|| matrix.lane == 'local-runtime-launch-6' "
        "|| matrix.lane == 'local-runtime-launch-7' }}"
    )
    assert str(xcode["run"]).splitlines() == [
        "sudo xcode-select --switch /Applications/Xcode_26.3.app",
        "/usr/bin/git --version",
    ]
    assert all(
        steps.index(xcode) < steps.index(lane_job_step(workflows, job, identity))
        for identity in ("distributions", "pi_sdk_stage", "tests")
    )


def test_scaffold_join_binds_the_static_build_and_tests_to_the_same_identity() -> None:
    workflows = repository_workflows()
    macos = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    evidence = job_of(workflows, "ci.yml", "scaffold-evidence")
    producer = step_list(macos)[-1]
    consumer = step_list(evidence)[-1]
    expected = {
        name: "${{ " + source + " }}"
        for name, source in SCAFFOLD_IDENTITY_EXPRESSIONS.items()
    }

    assert producer["id"] == "completion"
    assert table(macos["outputs"]) == {
        "offline_build": "${{ steps.completion.outputs.offline_build }}",
        "type_checks": "${{ steps.completion.outputs.type_checks }}",
    }
    assert table(consumer["env"])["MACOS_TYPE_CHECKS"] == (
        "${{ " + MACOS_TYPE_OUTPUT + " }}"
    )
    assert table(consumer["env"])["MACOS_OFFLINE_BUILD"] == (
        "${{ " + MACOS_OFFLINE_BUILD_OUTPUT + " }}"
    )
    assert {name: table(macos["env"])[name] for name in expected} == expected
    assert {name: table(evidence["env"])[name] for name in expected} == expected


def stop_requiring_lanes(workflows: Workflows, job: str, result: str) -> None:
    evidence = job_of(workflows, "ci.yml", "scaffold-evidence")
    evidence["needs"] = [need for need in needs_of(evidence) if need != job]
    del table(step_list(evidence)[-1]["env"])[result]


def stop_requiring_the_macos_lanes(workflows: Workflows, plan: Plan) -> None:
    stop_requiring_lanes(workflows, "scaffold-tests-macos", "MACOS_LANES_RESULT")


def stop_requiring_the_linux_lanes(workflows: Workflows, plan: Plan) -> None:
    stop_requiring_lanes(workflows, "scaffold-tests", "LANES_RESULT")


def drop_the_macos_static_check_row(workflows: Workflows, plan: Plan) -> None:
    plan["macos"] = [row for row in plan["macos"] if row["lane"] != STATIC_CHECK_LANE]


def drop_the_macos_type_check_row(workflows: Workflows, plan: Plan) -> None:
    plan["macos"] = [
        row for row in plan["macos"] if row["lane"] != MACOS_TYPE_CHECK_LANE
    ]


def duplicate_the_macos_type_check_row(workflows: Workflows, plan: Plan) -> None:
    plan["macos"].append(
        next(row for row in plan["macos"] if row["lane"] == MACOS_TYPE_CHECK_LANE)
    )


def run_types_with_the_build(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests-macos", "type_checks")
    step["if"] = STATIC_CHECK_CONDITIONS[STATIC_CHECK_STEP]


def drop_the_newest_python_static_check_row(workflows: Workflows, plan: Plan) -> None:
    plan["linux"] = [
        row
        for row in plan["linux"]
        if (row["lane"], row["python"]) != (STATIC_CHECK_LANE, "3.15.3")
    ]


def run_the_static_checks_in_the_local_runtime_lane(
    workflows: Workflows, plan: Plan
) -> None:
    step = lane_job_step(workflows, "scaffold-tests-macos", STATIC_CHECK_STEP)
    step["if"] = "${{ matrix.lane == 'local-runtime' }}"


def add_the_static_checks_to_the_test_step(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests", "tests")
    step["run"] = f"uv run --no-sync pyright\n{step['run']}"


def narrow_a_static_check_command(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests-macos", "type_checks")
    rewrite_run(step, "uv run --no-sync pyright", "uv run --no-sync pyright src")


def narrow_early_formatting(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests", "source_checks")
    rewrite_run(step, "ruff format --check .", "ruff format --check src")


def move_early_checks_after_the_build(workflows: Workflows, plan: Plan) -> None:
    steps = cast(list[object], job_of(workflows, "ci.yml", "scaffold-tests")["steps"])
    source = lane_job_step(workflows, "scaffold-tests", "source_checks")
    steps.remove(source)
    steps.insert(-1, source)


def run_tests_in_the_static_check_rows(workflows: Workflows, plan: Plan) -> None:
    del lane_job_step(workflows, "scaffold-tests", "tests")["if"]


def run_tests_in_the_macos_static_check_row(workflows: Workflows, plan: Plan) -> None:
    del lane_job_step(workflows, "scaffold-tests-macos", "tests")["if"]


def let_only_the_last_static_check_decide(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests-macos", STATIC_CHECK_STEP)
    step["shell"] = "bash {0}"


def run_the_static_checks_in_another_directory(
    workflows: Workflows, plan: Plan
) -> None:
    step = lane_job_step(workflows, "scaffold-tests", STATIC_CHECK_STEP)
    step["working-directory"] = "web"


def override_the_static_check_environment(workflows: Workflows, plan: Plan) -> None:
    step = lane_job_step(workflows, "scaffold-tests-macos", STATIC_CHECK_STEP)
    step["env"] = {"KORA_STATIC_CHECKS": "partial"}


def run_the_lane_jobs_under_another_shell(workflows: Workflows, plan: Plan) -> None:
    job_of(workflows, "ci.yml", "scaffold-tests")["defaults"] = {
        "run": {"shell": "bash {0}"}
    }


@pytest.mark.parametrize(
    "mutation",
    [
        stop_requiring_the_macos_lanes,
        stop_requiring_the_linux_lanes,
        drop_the_macos_static_check_row,
        drop_the_macos_type_check_row,
        duplicate_the_macos_type_check_row,
        run_types_with_the_build,
        drop_the_newest_python_static_check_row,
        run_the_static_checks_in_the_local_runtime_lane,
        add_the_static_checks_to_the_test_step,
        narrow_a_static_check_command,
        narrow_early_formatting,
        move_early_checks_after_the_build,
        run_tests_in_the_static_check_rows,
        run_tests_in_the_macos_static_check_row,
        let_only_the_last_static_check_decide,
        run_the_static_checks_in_another_directory,
        override_the_static_check_environment,
        run_the_lane_jobs_under_another_shell,
    ],
)
def test_static_check_placement_refuses_a_mutated_workflow(
    mutation: PlanMutation,
) -> None:
    workflows, plan = repository_workflows(), sample_plan()
    mutation(workflows, plan)

    violations = static_check_violations(workflows, plan)

    assert violations


@pytest.mark.parametrize("count", PLANNED_LANE_COUNTS)
def test_each_protected_scaffold_join_requires_its_static_check_job(
    count: int,
) -> None:
    workflows, plan = repository_workflows(), bounded_plan(count)

    violations = static_check_violations(workflows, plan)

    assert violations == []


def raise_the_macos_parallel_limit(workflows: Workflows, plan: Plan) -> None:
    job = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    table(job["strategy"])["max-parallel"] = MACOS_PARALLEL_LIMIT + 1


def drop_the_macos_parallel_limit(workflows: Workflows, plan: Plan) -> None:
    job = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    del table(job["strategy"])["max-parallel"]


def run_the_macos_static_checks_in_their_own_job(
    workflows: Workflows, plan: Plan
) -> None:
    step = dict(lane_job_step(workflows, "scaffold-tests-macos", STATIC_CHECK_STEP))
    del step["if"]
    table(workflows["ci.yml"]["jobs"])["static-checks-macos"] = {
        "name": "Static checks (macos-15, Python 3.11.18)",
        "runs-on": MACOS,
        "steps": [step],
    }


def run_a_macos_lane_in_its_own_job(workflows: Workflows, plan: Plan) -> None:
    table(workflows["ci.yml"]["jobs"])["storage-macos"] = {
        "runs-on": MACOS,
        "steps": [{"run": f"bash scripts/ci/{LANE_TEST_COMMAND}"}],
    }


def plan_the_macos_static_checks_into_the_linux_matrix(
    workflows: Workflows, plan: Plan
) -> None:
    moved = [row for row in plan["macos"] if row["lane"] == STATIC_CHECK_LANE]
    plan["macos"] = [row for row in plan["macos"] if row not in moved]
    plan["linux"] = [*moved, *plan["linux"]]


def queue_the_macos_lanes_in_a_concurrency_group(
    workflows: Workflows, plan: Plan
) -> None:
    job_of(workflows, "ci.yml", "scaffold-tests-macos")["concurrency"] = {
        "group": "macos-scaffold"
    }


def general_macos_job(workflows: Workflows) -> dict[str, object]:
    return job_of(workflows, "ci.yml", "scaffold-tests-macos-general")


def raise_the_general_macos_parallel_limit(workflows: Workflows, plan: Plan) -> None:
    strategy = table(general_macos_job(workflows)["strategy"])
    strategy["max-parallel"] = MACOS_PARALLEL_LIMIT + 1


def run_the_general_macos_lanes_beside_the_platform_lanes(
    workflows: Workflows, plan: Plan
) -> None:
    general_macos_job(workflows)["needs"] = ["change-scope", "scaffold-plan"]


def run_storage_preparation_beside_the_macos_matrix(
    workflows: Workflows, plan: Plan
) -> None:
    matrix = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    matrix["needs"] = ["change-scope", "scaffold-plan"]


def run_the_general_macos_lanes_in_pull_requests(
    workflows: Workflows, plan: Plan
) -> None:
    general_macos_job(workflows)["if"] = (
        "${{ needs.change-scope.outputs.full != 'false' }}"
    )


def plan_a_general_macos_lane_into_the_platform_matrix(
    workflows: Workflows, plan: Plan
) -> None:
    plan["macos"].append(plan["macos_general"].pop())


def plan_worker_graphs_in_the_macos_platform_matrix(
    workflows: Workflows, plan: Plan
) -> None:
    scheduled = plan["macos_general"]
    worker = next(row for row in scheduled if row["lane"] == "worker-graphs")
    scheduled.remove(worker)
    plan["macos"].append(worker)


def run_the_macos_mutation_tooling_in_pull_requests(
    workflows: Workflows, plan: Plan
) -> None:
    job = job_of(workflows, "ci.yml", "mutation-tooling")
    table(table(job["strategy"])["matrix"])["os"] = ["ubuntu-24.04", MACOS]


def add_a_macos_job_to_pull_requests(workflows: Workflows, plan: Plan) -> None:
    jobs = table(workflows["ci.yml"]["jobs"])
    jobs["macos-smoke"] = {"runs-on": MACOS, "steps": [{"run": "true"}]}


def add_a_macos_job_that_only_mentions_pushes(workflows: Workflows, plan: Plan) -> None:
    jobs = table(workflows["ci.yml"]["jobs"])
    jobs["macos-smoke"] = {
        "runs-on": MACOS,
        "if": "${{ github.event_name == 'push' || always() }}",
        "steps": [{"run": "true"}],
    }


@pytest.mark.parametrize(
    "mutation",
    [
        raise_the_macos_parallel_limit,
        drop_the_macos_parallel_limit,
        raise_the_general_macos_parallel_limit,
        run_the_general_macos_lanes_beside_the_platform_lanes,
        run_storage_preparation_beside_the_macos_matrix,
        run_the_general_macos_lanes_in_pull_requests,
        plan_a_general_macos_lane_into_the_platform_matrix,
        plan_worker_graphs_in_the_macos_platform_matrix,
        run_the_macos_mutation_tooling_in_pull_requests,
        add_a_macos_job_to_pull_requests,
        add_a_macos_job_that_only_mentions_pushes,
        run_the_macos_static_checks_in_their_own_job,
        run_a_macos_lane_in_its_own_job,
        plan_the_macos_static_checks_into_the_linux_matrix,
        queue_the_macos_lanes_in_a_concurrency_group,
    ],
)
def test_macos_admission_check_refuses_a_mutated_workflow(
    mutation: PlanMutation,
) -> None:
    workflows, plan = repository_workflows(), sample_plan()
    mutation(workflows, plan)

    violations = macos_admission_violations(workflows, plan)

    assert violations


@pytest.mark.parametrize("count", PLANNED_LANE_COUNTS)
def test_macos_scaffold_jobs_and_static_checks_run_at_most_two_at_a_time(
    count: int,
) -> None:
    workflows, plan = repository_workflows(), bounded_plan(count)

    violations = macos_admission_violations(workflows, plan)

    assert violations == []


def point_the_classifier_at_the_head(workflows: Workflows) -> None:
    step = classifier_step(workflows)
    table(step["env"])["KORA_BASE_REVISION"] = (
        "${{ github.event.pull_request.head.sha }}"
    )


def run_the_classifier_from_the_checkout(workflows: Workflows) -> None:
    rewrite_run(
        classifier_step(workflows),
        'git show "$KORA_BASE_REVISION:scripts/ci/editorial_scope.py"',
        "cat scripts/ci/editorial_scope.py",
    )


def publish_a_literal_editorial_scope(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "change-scope")
    table(job["outputs"])["full"] = "false"


def condition_the_classifier(workflows: Workflows) -> None:
    classifier_step(workflows)["if"] = "github.event_name == 'pull_request'"


def condition_the_scope_job(workflows: Workflows) -> None:
    job_of(workflows, "ci.yml", "change-scope")["if"] = "github.actor != 'renovate'"


@pytest.mark.parametrize(
    "mutation",
    [
        point_the_classifier_at_the_head,
        run_the_classifier_from_the_checkout,
        publish_a_literal_editorial_scope,
        condition_the_classifier,
        condition_the_scope_job,
    ],
)
def test_classifier_check_refuses_a_mutated_workflow(
    tmp_path: Path, mutation: Mutation
) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = classifier_violations(workflows, tmp_path)

    assert violations


def test_browser_checks_build_and_verify_one_set_of_production_assets() -> None:
    workflows = repository_workflows()
    steps = step_list(job_of(workflows, "ci.yml", "browser"))
    checks = next(step for step in steps if step.get("name") == "Check browser sources")
    verify = lane_job_step(workflows, "browser", "verification")
    runner = (ROOT / "web/tests/browser/run.ts").read_text()

    commands = [
        line for step in steps for line in str(step.get("run", "")).splitlines()
    ]
    build = runner.index("if (!cancelProbe) await checkPhase('build', () => build(")
    before = runner.index("const headAssets = await assetHashes(webRoot)")
    exercised = runner.index("await checkPhase('production-smoke'")
    after = runner.index("assert.deepEqual(await assetHashes(webRoot), headAssets")

    assert job_of(workflows, "ci.yml", "browser")["timeout-minutes"] == 20
    assert steps.index(checks) < steps.index(verify)
    assert checks["if"] == verify["if"]
    assert str(checks["run"]).splitlines() == [
        "pnpm --dir web run typecheck",
        "pnpm --dir web run lint",
    ]
    assert commands.count("pnpm --dir web run test:browser") == 1
    assert not any(
        "vite build" in command or "run build" in command for command in commands
    )
    assert "test_installed_console_browser" in str(verify["run"])
    assert runner.count("build({") == 1
    assert build < before < exercised < after


def test_focused_pr_keeps_static_and_component_checks() -> None:
    workflows = repository_workflows()
    job = job_of(workflows, "ci.yml", "scaffold-evidence")
    step = lane_job_step(workflows, "scaffold-evidence", "focused")
    browser = lane_job_step(workflows, "browser", "verification")

    commands = str(step["run"]).splitlines()
    checks = str(step["run"]).split('case "$COMPONENT" in')[-1]
    command_checks, console_checks = checks.split("console)")
    selected = {
        line.strip()
        for line in command_checks.splitlines()
        if line.strip().startswith("tests/")
    }

    assert focused_step("ci.yml:scaffold-evidence", job, step)
    assert set(SOURCE_CHECK_COMMANDS + STATIC_CHECK_COMMANDS[:-1]) <= set(commands)
    assert commands.count("pnpm --dir web run typecheck") == 1
    assert "pnpm --dir web exec vite build" in console_checks
    assert "pnpm --dir web run build" not in console_checks
    assert table(step["env"])["KORA_TEST_DATABASES"] == "sqlite,postgresql"
    assert "tests/architecture/test_no_suppression.py" in str(step["run"])
    assert "tests/architecture/test_import_layers.py" in str(step["run"])
    assert "*) exit 1" in checks
    assert "needs.change-scope.outputs.browser != 'false'" in str(browser["if"])
    assert "test_console_tls_profile_serves_packaged_run_history" in console_checks
    assert "tests/cli/test_open_console.py" in console_checks
    assert "uv run --no-sync pytest -q -m '' \"$target\"" in checks
    assert checks.split("  done\n}\n")[-1].splitlines() == [
        "check_targets",
        "if [[ $COMPONENT == commands ]]; then",
        "  bash scripts/ci/setup_uv_cache.sh 3.15.3",
        '  project="$(mktemp -d "$RUNNER_TEMP/kora-commands.XXXXXXXX")"',
        '  git archive "$KORA_WORKFLOW_REVISION" | tar -x -C "$project"',
        '  cd "$project"',
        '  export PYTHONPATH="$PWD/src" UV_PYTHON=3.15.3',
        "  bash scripts/ci/scaffold_lane.sh dependencies",
        '  test "$(uv run --no-sync python --version)" = "Python $UV_PYTHON"',
        "  check_targets",
        "fi",
    ]
    assert COMMAND_FILES == {
        "tests/api/test_trigger_parameters.py",
        "tests/cli/test_open_console.py",
        "tests/cli/test_trigger_command.py",
        "tests/cli/test_trigger_parameters.py",
        "tests/mcp/test_stdio_trigger.py",
    }
    assert selected == COMMAND_FILES | {"tests/api/test_parity.py"}
    assert all((ROOT / path).is_file() for path in selected)


def test_change_scope_checks_out_full_history_only_for_pull_requests() -> None:
    workflows = repository_workflows()
    job = job_of(workflows, "ci.yml", "change-scope")

    steps = step_list(job)

    assert steps == [
        {
            "uses": f"actions/checkout@{REVIEWED_ACTION_COMMITS['actions/checkout']}",
            "if": "${{ github.event_name == 'pull_request' }}",
            "with": {"persist-credentials": False, "fetch-depth": 0},
        },
        classifier_step(workflows),
    ]


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_change_scope_verifies_full_ci_without_git(tmp_path: Path, event: str) -> None:
    workflows = repository_workflows()
    directory = tmp_path / "empty"
    directory.mkdir()

    result = classification(workflows, directory, {"github.event_name": event})

    assert result == (0, "full=true\nverified=true\n")
    assert not (tmp_path / "git-trace").exists()


def test_change_scope_runs_the_classifier_of_the_base_revision(tmp_path: Path) -> None:
    workflows = repository_workflows()

    violations = classifier_violations(workflows, tmp_path)

    assert violations == []


def test_change_scope_requires_full_ci_when_the_base_is_missing(tmp_path: Path) -> None:
    workflows = repository_workflows()
    repository, context = classifier_repository(tmp_path)
    context["github.event.pull_request.base.sha"] = "f" * 40

    result = classification(workflows, repository, context)

    assert result == (0, "full=true\nverified=true\n")


def test_change_scope_does_not_verify_a_failed_classifier(tmp_path: Path) -> None:
    workflows = repository_workflows()
    repository, context = classifier_repository(tmp_path, "raise SystemExit(42)\n")

    result = classification(workflows, repository, context)

    assert result == (42, "")


def recovery_violations(workflows: Workflows) -> list[str]:
    document = workflows.get(RECOVERY_WORKFLOW)
    if document is None:
        return [f"{RECOVERY_WORKFLOW}: missing"]
    expected = {
        "name": "CI recovery",
        "on": RECOVERY_TRIGGER,
        "permissions": READ_ONLY_WORKFLOW_PERMISSIONS,
        "concurrency": RECOVERY_CONCURRENCY,
        "jobs": {"recover": RECOVERY_JOB},
    }
    return [
        f"{RECOVERY_WORKFLOW}: {key}"
        for key in sorted(document.keys() | expected.keys())
        if document.get(key) != expected.get(key)
    ]


def recover_job(workflows: Workflows) -> dict[str, object]:
    return job_of(workflows, RECOVERY_WORKFLOW, "recover")


def drop_the_recovery_workflow(workflows: Workflows) -> None:
    del workflows[RECOVERY_WORKFLOW]


def check_out_the_run_head(workflows: Workflows) -> None:
    step = step_list(recover_job(workflows))[0]
    table(step["with"])["ref"] = "${{ github.event.workflow_run.head_sha }}"


@pytest.mark.parametrize(
    "mutation", [drop_the_recovery_workflow, check_out_the_run_head]
)
def test_recovery_check_refuses_a_mutated_workflow(mutation: Mutation) -> None:
    workflows = repository_workflows()
    mutation(workflows)

    violations = recovery_violations(workflows)

    assert violations


def test_ci_recovery_workflow_is_pinned() -> None:
    workflows = repository_workflows()

    violations = recovery_violations(workflows)

    assert violations == []


def follow_ci_from_a_workflow_with_extra_triggers(workflows: Workflows) -> None:
    table(workflows[RECOVERY_WORKFLOW]["on"])["push"] = None


def grant_the_recovery_write_scope_elsewhere(workflows: Workflows) -> None:
    job = job_of(workflows, "ci.yml", "markdown")
    job["permissions"] = {"actions": "write", "contents": "read"}


def test_recovery_allowances_do_not_extend_to_other_shapes() -> None:
    triggered = repository_workflows()
    follow_ci_from_a_workflow_with_extra_triggers(triggered)
    permitted = repository_workflows()
    grant_the_recovery_write_scope_elsewhere(permitted)

    trigger_violations = unreviewed_triggers(triggered)
    permission_violations = excess_token_access(permitted)

    assert trigger_violations == [f"{RECOVERY_WORKFLOW}: workflow_run"]
    assert permission_violations == ["ci.yml:markdown: actions write"]


def expanded_name(template: str, row: dict[str, object]) -> str:
    return MATRIX_VALUE.sub(
        lambda match: str(row.get(match.group(1), match.group(0))), template
    )


def expanded_names(job: dict[str, object]) -> frozenset[str]:
    rows = static_rows(job) or [{}]
    return frozenset(expanded_name(str(job["name"]), row) for row in rows)


def recovery_ci_jobs() -> dict[str, dict[str, object]]:
    return {
        identity: table(job)
        for identity, job in table(workflow_document()["jobs"]).items()
    }


def recovery_group(identity: str) -> str:
    return "scaffold-lanes" if identity.startswith("scaffold-tests") else identity


def step_names(job: dict[str, object]) -> frozenset[str]:
    return frozenset(
        str(step.get("name", f"Run {step.get('uses')}")) for step in step_list(job)
    )


def planned_lane_names() -> frozenset[str]:
    return frozenset(
        f"Scaffold tests ({row['os']}, Python {row['python']}, {row['lane']})"
        for rows in matrix_rows(SAMPLE_LANE_COUNTS).values()
        for row in rows
    )


def test_recovery_tables_match_the_ci_workflow() -> None:
    jobs = recovery_ci_jobs()
    names = {identity: expanded_names(job) for identity, job in jobs.items()}
    storage = frozenset(
        {
            "Scaffold tests (macos-15, Python 3.11.18, storage)",
            "Scaffold tests (macos-15, Python 3.11.18, storage-installed-2)",
        }
    )
    joins = {
        join.names: (
            frozenset(join.needs),
            join.checks,
        )
        for join in ci_recovery.JOINS
        if join.names != storage
    }
    workflow_joins = {
        names[identity]: (
            frozenset(recovery_group(need) for need in needs_of(job)),
            frozenset(join.checks) & step_names(job),
        )
        for identity, job in jobs.items()
        for join in ci_recovery.JOINS
        if names[identity] == join.names
    }
    groups = {
        identity: next(iter(names[identity]))
        for identity in ci_recovery.GROUPS
        if identity in jobs
    }
    evidence_source = (ROOT / "tests" / "scaffold_evidence.py").read_text()
    runner_labels = {
        str(job["runs-on"]) for job in jobs.values() if "${{" not in str(job["runs-on"])
    } | {system for system, _, _ in ENVIRONMENTS}

    assert ci_recovery.ROOT_JOBS == {
        name
        for identity, job in jobs.items()
        if not needs_of(job)
        for name in names[identity]
    }
    assert ci_recovery.CONTINUE_ON_ERROR == {
        name
        for identity, job in jobs.items()
        if job.get("continue-on-error") is True
        for name in names[identity]
    }
    assert workflow_joins == joins
    assert set(groups) == set(ci_recovery.GROUPS) - {"scaffold-lanes"}
    assert all(ci_recovery.GROUPS[identity](name) for identity, name in groups.items())
    assert all(
        ci_recovery.GROUPS["scaffold-lanes"](name) for name in planned_lane_names()
    )
    assert ci_recovery.EVIDENCE_LINES.keys() <= step_names(jobs["scaffold-evidence"])
    assert all(line in evidence_source for line in ci_recovery.EVIDENCE_LINES.values())
    assert ci_recovery.CEL_PRODUCER_STEPS <= step_names(jobs["cel-measurements"])
    assert ci_recovery.HOSTED_LABELS == runner_labels
    assert "scripts/ci/mermaid_inputs.py" in ci_recovery.GATE_INPUTS
    assert all((ROOT / path).is_file() for path in ci_recovery.GATE_INPUTS)


def test_macos_storage_checks_and_consumes_only_its_same_attempt_preparation() -> None:
    workflows = repository_workflows()
    producer = job_of(workflows, "ci.yml", MACOS_STORAGE_PREPARER)
    matrix = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    evidence = job_of(workflows, "ci.yml", "scaffold-evidence")
    route = "${{ matrix.lane == 'storage' || matrix.lane == 'storage-installed-2' }}"
    gate = lane_job_step(workflows, "scaffold-tests-macos", "frontend_prepared")
    upload = lane_job_step(workflows, MACOS_STORAGE_PREPARER, "upload")
    download = next(
        step
        for step in step_list(matrix)
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    )
    check_id = next(
        step
        for step in step_list(matrix)
        if step.get("name") == "Validate macOS storage artifact ID"
    )
    store = lane_job_step(workflows, "scaffold-tests-macos", "frontend_dependencies")
    recovery = next(
        join
        for join in ci_recovery.JOINS
        if "Scaffold tests (macos-15, Python 3.11.18, storage)" in join.names
    )

    assert producer["if"] == "${{ needs.change-scope.outputs.full != 'false' }}"
    assert str(table(cache_steps(producer)[0]["with"])["key"]) == (
        "kora-acquisitions-${{ runner.os }}-${{ runner.arch }}"
        "-node-${{ hashFiles('scripts/ci/acquire.py') }}"
    )
    assert matrix["if"] == (
        "${{ !cancelled() && needs.change-scope.outputs.full != 'false' "
        "&& needs.scaffold-plan.result == 'success' }}"
    )
    assert gate["if"] == route
    assert table(gate["env"]) == {
        "PREPARATION_RESULT": "${{ needs.scaffold-macos-storage-prepare.result }}",
    }
    assert gate["run"] == 'test "$PREPARATION_RESULT" = success'
    assert recovery.needs == (MACOS_STORAGE_PREPARER,)
    assert recovery.required_failure == gate["name"]
    assert recovery.checks == {str(gate["name"]), str(step_list(matrix)[-1]["name"])}
    assert table(upload["with"])["name"] == (
        "macos-storage-frontend-attempt-${{ github.run_attempt }}"
    )
    assert table(producer["outputs"]) == {
        "artifact_id": "${{ steps.upload.outputs.artifact-id }}",
        "payload_sha256": "${{ steps.prepare.outputs.payload_sha256 }}",
    }
    assert download["if"] == route
    assert check_id["if"] == route
    assert check_id["run"] == '[[ "$FRONTEND_ARTIFACT_ID" =~ ^[1-9][0-9]*$ ]]'
    assert (
        table(check_id["env"])["FRONTEND_ARTIFACT_ID"]
        == (table(download["with"])["artifact-ids"])
    )
    assert step_list(matrix).index(check_id) < step_list(matrix).index(download)
    assert table(download["with"]) == {
        "artifact-ids": (
            "${{ needs.scaffold-macos-storage-prepare.outputs.artifact_id }}"
        ),
        "path": "${{ runner.temp }}/kora-macos-storage-download",
    }
    assert store["run"] == (
        "if [[ $KORA_SCAFFOLD_LANE == storage || "
        "$KORA_SCAFFOLD_LANE == storage-installed-2 ]]; then\n"
        "  bash scripts/ci/macos_storage_frontend.sh consume\n"
        "else\n"
        "  pnpm --dir web install --frozen-lockfile\n"
        "fi\n"
    )
    assert table(store["env"]) == {
        "KORA_FRONTEND_PAYLOAD_SHA256": (
            "${{ needs.scaffold-macos-storage-prepare.outputs.payload_sha256 }}"
        ),
    }
    assert MACOS_STORAGE_PREPARER in needs_of(evidence)
    assert table(step_list(evidence)[-1]["env"])[
        "MACOS_STORAGE_PREPARATION_RESULT"
    ] == ("${{ needs.scaffold-macos-storage-prepare.result }}")


def test_macos_test_rows_alone_publish_evidence_under_their_own_lane() -> None:
    workflows = repository_workflows()
    linux = job_of(workflows, "ci.yml", "scaffold-tests")
    macos = job_of(workflows, "ci.yml", "scaffold-tests-macos")
    evidence = job_of(workflows, "ci.yml", "scaffold-evidence")
    general = general_macos_job(workflows)
    ordered_ids = (
        "distributions",
        "type_checks",
        "static_checks",
        "tests",
        "evidence_upload",
        "final_sync",
        "completion",
    )

    steps = step_list(macos)
    tests = lane_job_step(workflows, "scaffold-tests-macos", "tests")
    upload = lane_job_step(workflows, "scaffold-tests-macos", "evidence_upload")
    completion = lane_job_step(workflows, "scaffold-tests-macos", "completion")

    assert all(
        job["timeout-minutes"] == 20 for job in (linux, macos, general, evidence)
    )
    assert table(macos["strategy"])["max-parallel"] == MACOS_PARALLEL_LIMIT
    assert table(general["strategy"])["max-parallel"] == MACOS_PARALLEL_LIMIT
    assert table(macos["env"])["KORA_SCAFFOLD_LANE"] == "${{ matrix.lane }}"
    assert (
        table(macos["env"])["KORA_PYTEST_ARGUMENTS"] == "${{ matrix.pytest-arguments }}"
    )
    assert table(macos["env"])["KORA_SCAFFOLD_DIRECTORY"] == (
        "${{ github.workspace }}/scaffold-evidence/scaffold-tests-"
        "${{ matrix.os }}-${{ matrix.python }}-${{ matrix.lane }}"
    )
    assert tests["if"] == STATIC_CHECK_CONDITIONS["tests"]
    assert "env" not in tests
    assert tests["run"] == "bash scripts/ci/scaffold_lane.sh tests"
    assert [
        step
        for step in steps
        if action_name(step.get("uses", "")) == "actions/upload-artifact"
    ] == [upload]
    assert table(upload["with"])["name"] == (
        "scaffold-tests-attempt-${{ github.run_attempt }}-"
        "${{ matrix.os }}-${{ matrix.python }}-${{ matrix.lane }}"
    )
    assert table(upload["with"])["path"] == "${{ env.KORA_SCAFFOLD_DIRECTORY }}"
    assert table(upload["with"])["if-no-files-found"] == "error"
    assert upload["if"] == (
        "${{ always() && matrix.lane != 'static-checks' "
        "&& matrix.lane != 'type-checks' && "
        "steps.frontend_prepared.outcome != 'failure' }}"
    )
    assert all(
        steps.index(lane_job_step(workflows, "scaffold-tests-macos", earlier))
        < steps.index(lane_job_step(workflows, "scaffold-tests-macos", later))
        for earlier, later in zip(ordered_ids[:-1], ordered_ids[1:], strict=True)
    )
    assert table(completion["env"])["TESTS_OUTCOME"] == "${{ steps.tests.outcome }}"
    assert (
        table(completion["env"])["UPLOAD_OUTCOME"]
        == "${{ steps.evidence_upload.outcome }}"
    )
    assert table(step_list(evidence)[-1]["env"])["MACOS_LANES_RESULT"] == (
        "${{ needs.scaffold-tests-macos.result }}"
    )


def test_linux_floor_static_checks_own_source_storage_evidence() -> None:
    workflows = repository_workflows()
    job = "scaffold-tests"
    linux = job_of(workflows, "ci.yml", job)
    route = LINUX_RECEIPT_LANE_EXPRESSION
    steps = step_list(linux)
    tests = lane_job_step(workflows, job, "tests")
    upload = lane_job_step(workflows, job, "evidence_upload")
    static = lane_job_step(workflows, job, "static_checks")
    final_sync = lane_job_step(workflows, job, "final_sync")
    completion = steps[-1]

    assert table(linux["env"])["KORA_SCAFFOLD_LANE"] == "${{ matrix.lane }}"
    assert str(table(linux["env"])["KORA_SCAFFOLD_DIRECTORY"]).endswith(f"-{route}")
    assert tests["if"] == f"${{{{ {LINUX_STORAGE_TESTS_CONDITION} }}}}"
    assert table(tests["env"]) == {"KORA_SCAFFOLD_LANE": route}
    assert upload["if"] == f"${{{{ always() && ({LINUX_STORAGE_TESTS_CONDITION}) }}}}"
    assert str(table(upload["with"])["name"]).endswith(f"-{route}")
    assert steps.index(static) < steps.index(tests) < steps.index(upload)
    assert steps.index(upload) < steps.index(final_sync) < steps.index(completion)
    assert table(completion["env"])["TESTS_OUTCOME"] == "${{ steps.tests.outcome }}"
    assert (
        table(completion["env"])["UPLOAD_OUTCOME"]
        == "${{ steps.evidence_upload.outcome }}"
    )
