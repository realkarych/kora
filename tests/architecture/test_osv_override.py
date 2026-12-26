import hashlib
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from tests.support.workflows import action_name, workflow_document

ROOT = Path(__file__).resolve().parents[2]
COPY_DIRECTORY = ROOT / ".github" / "osv" / "common-expression-language"
CRATE_LOCK = COPY_DIRECTORY / "Cargo.lock"
OVERRIDE = COPY_DIRECTORY / "osv-scanner.toml"
CRATE_LOCK_SHA256 = "7115bab240a98243c913e2c97c1ba79ba94b501c8f1370f10820ad155ca107cd"
OVERRIDE_KEYS = frozenset({"name", "version", "ecosystem", "ignore", "reason"})
COMMON_LOCKS = (
    "--lockfile=uv.lock",
    "--lockfile=web/pnpm-lock.yaml",
    "--lockfile=.github/osv/common-expression-language/Cargo.lock",
)
SCAN_ARGUMENTS = {
    "pull-request": (
        *COMMON_LOCKS,
        "--recursive",
        ".",
    ),
    "full-scan": (
        *COMMON_LOCKS,
        "--lockfile=src/kora/plugins/harness/pi/bridge/pnpm-lock.yaml",
        "--lockfile=.github/mermaid/package-lock.json",
        "--lockfile=docs/pnpm-lock.yaml",
    ),
}
SCANNER_WORKFLOWS = "google/osv-scanner-action/.github/workflows"
SCANNING_JOBS = {
    "pull-request": (
        "github.event_name == 'pull_request'",
        f"{SCANNER_WORKFLOWS}/osv-scanner-reusable-pr.yml",
    ),
    "full-scan": (
        "github.event_name != 'pull_request'",
        f"{SCANNER_WORKFLOWS}/osv-scanner-reusable.yml",
    ),
}
EXPECTED_SCANS: dict[str, tuple[object, ...]] = {
    identity: (
        condition,
        workflow,
        frozenset({"scan-args", "fail-on-vuln"}),
        SCAN_ARGUMENTS[identity],
        True,
    )
    for identity, (condition, workflow) in SCANNING_JOBS.items()
}
UNSCANNED_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        ".github/mermaid/node_modules",
        "web/node_modules",
        "docs/node_modules",
    }
)


@dataclass(frozen=True)
class LockedPackage:
    name: str
    version: str
    has_source: bool


def as_table(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def as_tables(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return [as_table(item) for item in cast(list[object], value)]


def as_text(value: object) -> str:
    assert isinstance(value, str)
    return value


def read_toml(path: Path) -> dict[str, object]:
    with path.open("rb") as stream:
        return as_table(tomllib.load(stream))


def locked_packages(path: Path) -> list[LockedPackage]:
    return [
        LockedPackage(
            as_text(entry["name"]), as_text(entry["version"]), "source" in entry
        )
        for entry in as_tables(read_toml(path)["package"])
    ]


def is_unscanned(root: Path, directory: Path) -> bool:
    return directory.relative_to(root).as_posix() in UNSCANNED_DIRECTORIES


def scanner_configurations(root: Path) -> Iterator[Path]:
    pending = [root]
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            if entry.name == OVERRIDE.name:
                yield entry
            elif entry.is_dir() and not entry.is_symlink():
                if not is_unscanned(root, entry):
                    pending.append(entry)


def scan_configuration(value: object) -> tuple[object, ...]:
    job = as_table(value)
    inputs = as_table(job["with"])
    return (
        job["if"],
        action_name(job["uses"]),
        frozenset(inputs),
        tuple(as_text(inputs["scan-args"]).split()),
        inputs["fail-on-vuln"] is True,
    )


def scan_configurations(document: dict[str, object]) -> dict[str, tuple[object, ...]]:
    jobs = as_table(document["jobs"])
    return {identity: scan_configuration(job) for identity, job in jobs.items()}


def scan_inputs(document: dict[str, object], identity: str) -> dict[str, object]:
    return as_table(as_table(as_table(document["jobs"])[identity])["with"])


def pass_a_configuration_file(document: dict[str, object]) -> None:
    inputs = scan_inputs(document, "pull-request")
    inputs["scan-args"] = f"{inputs['scan-args']}\n--config=osv-scanner.toml"


def stop_failing_on_findings(document: dict[str, object]) -> None:
    scan_inputs(document, "full-scan")["fail-on-vuln"] = False


def drop_the_crate_lock(document: dict[str, object]) -> None:
    inputs = scan_inputs(document, "full-scan")
    inputs["scan-args"] = "\n".join(
        argument
        for argument in SCAN_ARGUMENTS["full-scan"]
        if not argument.endswith("Cargo.lock")
    )


def drop_recursive_discovery(document: dict[str, object]) -> None:
    inputs = scan_inputs(document, "pull-request")
    inputs["scan-args"] = "\n".join(
        argument for argument in SCAN_ARGUMENTS["pull-request"] if argument != "."
    )


def require_the_new_locks_in_the_old_base(document: dict[str, object]) -> None:
    scan_inputs(document, "pull-request")["scan-args"] = "\n".join(
        SCAN_ARGUMENTS["full-scan"]
    )


@pytest.mark.parametrize(
    "mutation",
    [
        pass_a_configuration_file,
        stop_failing_on_findings,
        drop_the_crate_lock,
        drop_recursive_discovery,
        require_the_new_locks_in_the_old_base,
    ],
)
def test_osv_scan_check_refuses_a_mutated_workflow(
    mutation: Callable[[dict[str, object]], None],
) -> None:
    document = workflow_document("osv-scanner.yml")
    mutation(document)

    scans = scan_configurations(document)

    assert scans != EXPECTED_SCANS


def test_osv_scans_discover_new_locks_and_fail_on_findings() -> None:
    document = workflow_document("osv-scanner.yml")

    scans = scan_configurations(document)

    assert scans == EXPECTED_SCANS


def test_osv_override_is_scoped_to_the_binding_root_crate() -> None:
    document = read_toml(OVERRIDE)
    packages = locked_packages(CRATE_LOCK)

    overrides = as_tables(document["PackageOverrides"])
    entry = overrides[0]
    matching = [
        package
        for package in packages
        if package.name == entry.get("name") and package.version == entry.get("version")
    ]
    digest = hashlib.sha256(CRATE_LOCK.read_bytes()).hexdigest()
    configurations = list(scanner_configurations(ROOT))
    copy_files = sorted(entry.name for entry in COPY_DIRECTORY.iterdir())

    assert set(document) == {"PackageOverrides", "IgnoredVulns"}
    assert len(overrides) == 1
    assert set(entry) == OVERRIDE_KEYS
    assert entry["name"] == "cel"
    assert entry["version"] == "0.10.0"
    assert entry["ecosystem"] == "crates.io"
    assert entry["ignore"] is True
    assert as_text(entry["reason"]).strip()
    assert matching == [LockedPackage("cel", "0.10.0", has_source=False)]
    assert digest == CRATE_LOCK_SHA256
    assert configurations == [OVERRIDE]
    assert not OVERRIDE.is_symlink()
    assert not CRATE_LOCK.is_symlink()
    assert copy_files == [CRATE_LOCK.name, OVERRIDE.name]


def test_scanner_configuration_search_skips_installed_mermaid(tmp_path: Path) -> None:
    dependency_override = tmp_path / ".github/mermaid/node_modules" / OVERRIDE.name
    dependency_override.parent.mkdir(parents=True)
    dependency_override.touch()

    configurations = list(scanner_configurations(tmp_path))

    assert configurations == []


def test_osv_ignores_only_the_expiring_chrono_and_serde_json_advisories() -> None:
    document = read_toml(OVERRIDE)
    packages = locked_packages(CRATE_LOCK)

    advisories = as_tables(document["IgnoredVulns"])
    expiries = {as_text(entry["id"]): entry["effectiveUntil"] for entry in advisories}
    chrono = [package for package in packages if package.name == "chrono"]
    serde_json = [package for package in packages if package.name == "serde_json"]

    assert len(advisories) == len(expiries)
    assert expiries == {
        "RUSTSEC-2026-0543": date(2027, 1, 31),
        "RUSTSEC-2026-0649": date(2027, 1, 19),
        "RUSTSEC-2026-0650": date(2027, 1, 19),
        "RUSTSEC-2026-0659": date(2027, 1, 19),
    }
    for advisory in advisories:
        assert set(advisory) == {"id", "effectiveUntil", "reason"}
        assert as_text(advisory["reason"]).strip()
    assert chrono == [LockedPackage("chrono", "0.4.45", has_source=True)]
    assert serde_json == [LockedPackage("serde_json", "1.0.151", has_source=True)]
