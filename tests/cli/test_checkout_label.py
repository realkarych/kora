import hmac
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from kora.ir.json import JsonObject, parse_json_object
from kora.standalone.local_repair import repair_key
from tests.cli.test_flaky_test_example import check
from tests.cli.test_rehearsal import EXAMPLES, OFFLINE

INTAKE = EXAMPLES / "ci-intake"
AUDITED = OFFLINE.replace("sys.argv[1]", "sys.argv.pop(1)")
DELIVERY = "8da91e5a-5069-4a09-8696-c959a29470e6"
RELABEL = "d9f72b74-4108-48c8-a234-82072a287283"
VERSION = "gv_01J00000000000000000000000"
BASE = "b" * 40
DIGEST = "c" * 64


def prepare(
    home: Path,
    raw: bytes,
    *,
    event: str = "issues",
    delivery: str = DELIVERY,
    signature: str | None = None,
    confirmation: JsonObject | None = None,
    settings: JsonObject | None = None,
) -> subprocess.CompletedProcess[bytes]:
    repair: JsonObject = {
        "graph_version": VERSION,
        "repo": "checkout",
        "path": "tests/test_checkout.py",
        "check_socket": "/private/check.sock",
        "base_commit": BASE,
        "check_sha256": DIGEST,
        **(settings or {}),
    }
    confirmed: JsonObject = {
        **parse_json_object(json.loads((INTAKE / "confirmed.json").read_bytes())),
        "head_sha": BASE,
        **(confirmation or {}),
    }
    (home / "repair").write_text(json.dumps(repair))
    (home / "confirmed").write_text(json.dumps(confirmed))
    if signature is None:
        signature = "sha256=" + hmac.digest(b"kora-synthetic-only", raw, "sha256").hex()
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            AUDITED,
            INTAKE / "label.py",
            "repair",
            "confirmed",
            event,
            delivery,
            signature,
        ],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        input=raw,
        capture_output=True,
        check=False,
        timeout=15,
    )


def test_only_local_parameters_and_one_repair_key_survive_relabel(
    tmp_path: Path,
) -> None:
    code, params = check(tmp_path, b"", "--params")
    raw = (INTAKE / "github.json").read_bytes()
    event = parse_json_object(json.loads(raw))
    issue = event["issue"]
    assert isinstance(issue, dict)
    issue.update(title="private", body="private", url="private")
    event.update(log="private", graph_version="latest", check_sha256="private")
    changed = json.dumps(event).encode()
    confirmed: JsonObject = {
        "delivery": RELABEL,
        "body_sha256": sha256(changed).hexdigest(),
    }
    expected = {
        "key": repair_key(VERSION, "checkout", BASE, "tests/test_checkout.py", DIGEST),
        "body": {"params": params, "graph_version": VERSION},
    }

    first = prepare(tmp_path, raw)
    again = prepare(tmp_path, changed, delivery=RELABEL, confirmation=confirmed)

    assert code == first.returncode == again.returncode == 0, first.stderr
    assert first.stderr == again.stderr == b""
    assert first.stdout == again.stdout
    assert first.stdout.count(b"\n") == 1
    assert parse_json_object(json.loads(first.stdout)) == expected


def refused(result: subprocess.CompletedProcess[bytes]) -> None:
    assert result.returncode != 0
    assert result.stdout == b""
    assert result.stderr == b"Cannot confirm this synthetic checkout request.\n"


def test_signature_covers_exact_bytes_even_when_record_matches(tmp_path: Path) -> None:
    raw = (INTAKE / "github.json").read_bytes()
    signature = "sha256=" + hmac.digest(b"kora-synthetic-only", raw, "sha256").hex()
    changed = raw.rstrip()
    confirmed: JsonObject = {"body_sha256": sha256(changed).hexdigest()}

    result = prepare(tmp_path, changed, signature=signature, confirmation=confirmed)

    refused(result)


@pytest.mark.parametrize(
    ("event", "delivery", "confirmed"),
    [
        ("pull_request", DELIVERY, DELIVERY),
        ("issues", RELABEL, DELIVERY),
        ("issues", "invalid", "invalid"),
    ],
)
def test_headers_are_separate_from_signed_body(
    tmp_path: Path, event: str, delivery: str, confirmed: str
) -> None:
    raw = (INTAKE / "github.json").read_bytes()

    result = prepare(
        tmp_path,
        raw,
        event=event,
        delivery=delivery,
        confirmation={"delivery": confirmed},
    )

    refused(result)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"kora-fix", b"other"),
        (b"41", b"42"),
        (b"51", b"52"),
        (b'"open"', b'"closed"'),
        (b'"labeled"', b'"edited", "action": "labeled"'),
        (b"Ignore", b"x" * 16_384),
    ],
)
def test_valid_signature_cannot_override_issue_checks(
    tmp_path: Path, before: bytes, after: bytes
) -> None:
    raw = (INTAKE / "github.json").read_bytes().replace(before, after)
    confirmed: JsonObject = {"body_sha256": sha256(raw).hexdigest()}

    result = prepare(tmp_path, raw, confirmation=confirmed)

    refused(result)


@pytest.mark.parametrize(
    "confirmation",
    [
        {"body_sha256": "d" * 64},
        {"actor_id": 42},
        {"can_request": False},
        {"run_id": 62},
        {"attempt": 1},
        {"attempt": 2.0},
        {"head_sha": "a" * 40},
        {"conclusion": "success"},
        {"job": "other"},
    ],
)
def test_operator_must_confirm_the_linked_failure(
    tmp_path: Path, confirmation: JsonObject
) -> None:
    raw = (INTAKE / "github.json").read_bytes()

    result = prepare(tmp_path, raw, confirmation=confirmation)

    refused(result)


@pytest.mark.parametrize(
    "settings",
    [
        {"graph_version": "latest"},
        {"repo": "other"},
        {"path": "other.py"},
        {"check_sha256": "x" * 64},
        {"base_commit": "a" * 40},
        {"extra": "private"},
    ],
)
def test_only_pinned_checkout_settings_apply(
    tmp_path: Path, settings: JsonObject
) -> None:
    raw = (INTAKE / "github.json").read_bytes()

    result = prepare(tmp_path, raw, settings=settings)

    refused(result)
