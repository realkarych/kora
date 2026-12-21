import json
from pathlib import Path
from typing import cast

from kora.cli.app import PROGRAM_NAME, UNINSTALLED_VERSION
from tests.cel_eval.children import isolated_path, isolated_site, run_child

CHECK_VERSION_FLAG: str = """
from kora.__main__ import main

result = main(["--version"], {})

assert not {"pydantic", "kora.db", "kora.cli.admin", "kora.cli.conformance",
            "kora.cli.plugins", "kora.cli.doctor", "kora.protocols.loading",
            "kora.protocols.metadata"}.intersection(sys.modules)
raise SystemExit(result)
"""

CHECK_DOCTOR_VERSION: str = """
import pathlib

from kora.__main__ import DoctorSettings, main

raise SystemExit(
    main(
        ["doctor", "--json"],
        {},
        doctor_settings=DoctorSettings(home=lambda: pathlib.Path(sys.argv[2])),
    )
)
"""


def is_kora_entry(name: str) -> bool:
    lower = name.lower()
    if lower == PROGRAM_NAME:
        return True
    if PROGRAM_NAME not in lower:
        return False
    return lower.endswith((".dist-info", ".egg-info", ".pth")) or lower.startswith(
        ("_editable", "__editable")
    )


def uninstalled_path(tmp_path: Path) -> list[str]:
    site = isolated_site(tmp_path / "site", excluded=is_kora_entry)
    return isolated_path(site)


def test_version_flag_succeeds_without_package_metadata(tmp_path: Path) -> None:
    path = uninstalled_path(tmp_path)

    result = run_child(CHECK_VERSION_FLAG, path)

    assert result.code == 0
    assert result.stdout == f"{PROGRAM_NAME} {UNINSTALLED_VERSION}\n"
    assert result.stderr == ""


def test_version_flag_reports_installed_distribution_metadata(tmp_path: Path) -> None:
    site = isolated_site(tmp_path / "site", excluded=is_kora_entry)
    metadata = site / "kora-9.9.9.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text(
        "Metadata-Version: 2.1\nName: kora\nVersion: 9.9.9\n", encoding="utf-8"
    )

    result = run_child(CHECK_VERSION_FLAG, isolated_path(site))

    assert result.code == 0
    assert result.stdout == f"{PROGRAM_NAME} 9.9.9\n"
    assert result.stderr == ""


def test_doctor_reports_uninstalled_version_instead_of_crashing(tmp_path: Path) -> None:
    path = uninstalled_path(tmp_path)
    home = tmp_path / "home"
    home.mkdir()

    result = run_child(CHECK_DOCTOR_VERSION, path, str(home))

    report = cast(dict[str, object], json.loads(result.stdout))
    checks = cast(list[dict[str, object]], report["checks"])
    version_check = next(check for check in checks if check["check"] == "version")
    assert result.code == 1
    assert version_check == {
        "check": "version",
        "detail": None,
        "reason": UNINSTALLED_VERSION,
        "status": "failed",
    }


def test_doctor_reports_installed_distribution_metadata(tmp_path: Path) -> None:
    site = isolated_site(tmp_path / "site", excluded=is_kora_entry)
    metadata = site / "kora-9.9.9.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text(
        "Metadata-Version: 2.1\nName: kora\nVersion: 9.9.9\n", encoding="utf-8"
    )
    home = tmp_path / "home"
    home.mkdir()

    result = run_child(CHECK_DOCTOR_VERSION, isolated_path(site), str(home))

    report = cast(dict[str, object], json.loads(result.stdout))
    checks = cast(list[dict[str, object]], report["checks"])
    version_check = next(check for check in checks if check["check"] == "version")
    assert result.code == 1
    assert version_check == {
        "check": "version",
        "detail": "9.9.9",
        "reason": None,
        "status": "passed",
    }
