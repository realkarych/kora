from __future__ import annotations

import asyncio
import hashlib
import json
import lzma
import os
import re
import shlex
import signal
import stat
import sys
import tarfile
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote

ARCHIVE_ORIGIN = "https://archive.ubuntu.com/ubuntu"
SUITES = ("noble", "noble-updates", "noble-security", "noble-backports")
COMPONENTS = ("main", "restricted", "universe", "multiverse")
CONSOLE_REQUESTS = ("libnss3-tools", "xdg-utils")
SIGNER = Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
SIGNER_SIZE = 3607
SIGNER_SHA256 = "80a36b0a6de2f69f49d2df75ef473ccde121e9e190b9ea01d20a4f63778d5c31"
SIGNER_FINGERPRINT = "F6ECB3762474EDA9D21B7022871920D1991BC93C"
BASE_SHA256 = "cdb2f31d809f589719a53c6ad15f255b27569c4059542ada282aaa21b8e164b0"
EMPTY_INDEX_SHA256 = "0040f94d11d0039505328a90b2ff48968db873e9e7967307631bf40ef5679275"
STATUS = Path("/var/lib/dpkg/status")
MARKS = Path("/var/lib/apt/extended_states")
MIB = 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]{0,63}")
VERSION = re.compile(r"[0-9][A-Za-z0-9.+:~\-]*")
POOL_PATH = re.compile(
    r"pool/(?:main|restricted|universe|multiverse)/(?:lib[a-z0-9]|[a-z0-9])/"
    r"[a-z0-9+.-]+/[A-Za-z0-9+._~:-]+\.deb"
)
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
NATIVE_ENV = {
    "PATH": SYSTEM_PATH,
    "LANG": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
}
IDENTITY_FIELDS = (
    b"Filename",
    b"Package",
    b"Architecture",
    b"Version",
    b"Size",
    b"SHA256",
)
SCAN_ADAPTER = """#!/bin/sh
set -euC
test "$#" -ge 4
test "$#" -le 131
test "$1" = install
test "$2" = -s
test "$3" = --no-install-recommends
shift 3
for package do
    case "$package" in
        ''|[!a-z0-9]*|*[!a-z0-9+.-]*|*[-+]) exit 65 ;;
    esac
    test "${#package}" -le 64
done
printf '%s\\n' "$@" > "$QUALIFICATION_REQUESTS"
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
/usr/bin/apt-get -c "$QUALIFICATION_APT" install -s --no-install-recommends -- "$@"
: > "$QUALIFICATION_REQUESTS.ok"
"""


@dataclass(frozen=True)
class Member:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Release(Member):
    suite: str
    date: str
    valid_until: str | None


@dataclass(frozen=True)
class Index(Member):
    suite: str
    component: str


@dataclass(frozen=True)
class Package(Member):
    name: str
    architecture: str
    version: str


@dataclass(frozen=True)
class NativeResult:
    status: int
    stdout: bytes
    stderr: bytes


def refuse_unless(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


async def execute(
    command: Sequence[str],
    environment: dict[str, str],
    timeout: int,
) -> NativeResult:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
        start_new_session=True,
    )
    read = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(read), timeout)
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        finally:
            await read
        raise
    return NativeResult(await process.wait(), stdout, stderr)


def native(command: Sequence[str], timeout: int = 25) -> bytes:
    result = asyncio.run(execute(command, NATIVE_ENV, timeout))
    refuse_unless(
        result.status == 0, f"Native {Path(command[0]).name} failed ({result.status})"
    )
    return result.stdout


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_member(tree: Path, member: Member) -> None:
    path = tree / member.path
    refuse_unless(
        path.stat().st_size == member.size and digest(path) == member.sha256,
        f"Signed Ubuntu bytes differ for {member.path}",
    )


def fetch(tree: Path, relative: str, limit: int) -> Path:
    target = tree / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    transfer = target.with_name(target.name + ".partial")
    receipt = native(
        (
            "/usr/bin/curl",
            "--disable",
            "--fail",
            "--silent",
            "--show-error",
            "--noproxy",
            "*",
            "--proto",
            "=https",
            "--connect-timeout",
            "6",
            "--max-time",
            "25",
            "--max-filesize",
            str(limit),
            "--write-out",
            "%{http_code} %{ssl_verify_result} %{size_download}",
            "--output",
            str(transfer),
            f"{ARCHIVE_ORIGIN}/{relative}",
        ),
        28,
    ).split()
    size = transfer.stat().st_size
    refuse_unless(
        receipt == [b"200", b"0", str(size).encode("ascii")] and 0 < size <= limit,
        f"Unexpected Ubuntu transfer receipt for {relative}",
    )
    transfer.replace(target)
    return target


def release_fields(
    plaintext: bytes,
) -> tuple[dict[str, str], dict[str, tuple[int, str]]]:
    metadata: dict[str, str] = {}
    hashes: dict[str, tuple[int, str]] = {}
    key = ""
    for line in plaintext.decode("utf-8").splitlines():
        if line.startswith(" "):
            if key == "SHA256":
                checksum, size, path = line.split()
                refuse_unless(path not in hashes, "Duplicate signed index path")
                hashes[path] = int(size), checksum
            continue
        key, separator, value = line.partition(":")
        refuse_unless(
            separator == ":" and key not in metadata, "Invalid signed metadata field"
        )
        metadata[key] = value.lstrip()
    return metadata, hashes


def load_release(
    tree: Path, signer: Path, suite: str
) -> tuple[Release, tuple[Index, ...]]:
    relative = f"dists/{suite}/InRelease"
    source = fetch(tree, relative, MIB)
    sha256 = digest(source)
    refuse_unless(
        suite != "noble" or sha256 == BASE_SHA256, "Noble base identity differs"
    )
    signed = asyncio.run(
        execute(
            (
                "/usr/bin/gpgv",
                "--keyring",
                str(signer),
                "--status-fd",
                "2",
                "--output",
                "-",
                str(source),
            ),
            {**NATIVE_ENV, "GNUPGHOME": str(signer.parent)},
            10,
        )
    )
    signing_keys = [
        line.split()[2].decode("ascii")
        for line in signed.stderr.splitlines()
        if line.startswith(b"[GNUPG:] VALIDSIG ")
    ]
    refuse_unless(
        signed.status == 0 and signing_keys == [SIGNER_FINGERPRINT],
        "Unexpected Ubuntu archive signer",
    )
    metadata, hashes = release_fields(signed.stdout)
    expected = {
        "Origin": "Ubuntu",
        "Label": "Ubuntu",
        "Suite": suite,
        "Codename": "noble",
        "Acquire-By-Hash": "yes",
    }
    refuse_unless(
        all(metadata.get(key) == value for key, value in expected.items())
        and "amd64" in metadata["Architectures"].split()
        and set(COMPONENTS) <= set(metadata["Components"].split()),
        f"Unexpected signed archive identity for {suite}",
    )
    date = metadata["Date"]
    expiry = metadata.get("Valid-Until")
    now = datetime.now(UTC)
    refuse_unless(
        parsedate_to_datetime(date) <= now + timedelta(seconds=10)
        and (expiry is None or now <= parsedate_to_datetime(expiry)),
        f"Signed Ubuntu dates outside native bounds for {suite}",
    )
    indexes: list[Index] = []
    for component in COMPONENTS:
        prefix = f"{component}/binary-amd64"
        size, checksum = hashes[f"{prefix}/Packages.xz"]
        refuse_unless(
            0 < size <= 32 * MIB and SHA256.fullmatch(checksum) is not None,
            f"Unsupported signed index identity for {suite}/{component}",
        )
        path = f"dists/{suite}/{prefix}/by-hash/SHA256/{checksum}"
        indexes.append(Index(path, size, checksum, suite, component))
    return Release(relative, source.stat().st_size, sha256, suite, date, expiry), tuple(
        indexes
    )


def get_index(tree: Path, index: Index) -> None:
    fetch(tree, index.path, index.size)
    verify_member(tree, index)
    if (index.suite, index.component) == ("noble-backports", "restricted"):
        with lzma.open(tree / index.path, "rb") as stream:
            refuse_unless(
                index.sha256 == EMPTY_INDEX_SHA256 and stream.read(1) == b"",
                "The required restricted-backports empty index differs",
            )


def apt_configuration(work: Path, tree: Path, signer: Path) -> Path:
    (work / "sources").mkdir()
    (work / "lists").mkdir()
    (work / "archives").mkdir()
    source = work / "ubuntu.sources"
    source.write_text(
        f"Types: deb\nURIs: file:{tree}\nSuites: {' '.join(SUITES)}\n"
        f"Components: {' '.join(COMPONENTS)}\nArchitectures: amd64\n"
        f"Targets: Packages\nBy-Hash: force\nSigned-By: {signer}\n",
        encoding="ascii",
    )
    marks = work / "extended_states"
    marks.write_bytes(MARKS.read_bytes() if MARKS.is_file() else b"")
    values = {
        "Dir::Etc::sourcelist": str(source),
        "Dir::Etc::sourceparts": str(work / "sources"),
        "Dir::State::status": str(STATUS),
        "Dir::State::extended_states": str(marks),
        "Dir::State::lists": str(work / "lists"),
        "Dir::Cache::archives": str(work / "archives"),
        "Dir::Cache::pkgcache": "",
        "Dir::Cache::srcpkgcache": "",
        "APT::Sandbox::User": "root",
        "APT::Update::Error-Mode": "any",
        "Acquire::Check-Date": "true",
        "Acquire::Check-Valid-Until": "true",
        "APT::Get::AllowUnauthenticated": "false",
        "Acquire::AllowInsecureRepositories": "false",
        "Acquire::AllowDowngradeToInsecureRepositories": "false",
        "Acquire::AllowWeakRepositories": "false",
    }
    config = work / "apt.conf"
    config.write_text(
        "".join(f'{name} "{value}";\n' for name, value in values.items())
        + 'Acquire::Languages "none";\nAcquire::CompressionTypes::Order { "xz"; };\n',
        encoding="ascii",
    )
    effective = native(("/usr/bin/apt-config", "-c", str(config), "dump")).decode(
        "utf-8"
    )
    selected = dict(
        (key.lower(), value.removesuffix('";'))
        for line in effective.splitlines()
        for key, boundary, value in (line.partition(' "'),)
        if boundary and value.endswith('";')
    )
    mismatches = sorted(
        key for key, value in values.items() if selected.get(key.lower()) != value
    )
    refuse_unless(
        not mismatches,
        f"Native diagnostic APT settings differ: {', '.join(mismatches)}",
    )
    refuse_unless(
        selected.get("rootdir", "") in ("", "/")
        and all(not key.startswith("apt::sources::with::") for key in selected)
        and not selected.get("apt::sources::with", ""),
        "Native diagnostic APT selected an unexpected root or additional sources",
    )
    return config


def apt_index_update(work: Path, config: Path) -> None:
    output = native(("/usr/bin/apt-get", "-c", str(config), "update"), 55)
    expected_indexes = {
        f"_{suite}_{component}_binary-amd64_Packages"
        for suite in SUITES
        for component in COMPONENTS
        if (suite, component) != ("noble-backports", "restricted")
    }
    expected = expected_indexes | {f"_{suite}_InRelease" for suite in SUITES}
    found = {
        path.name.removesuffix(".lz4").removesuffix(".xz").rpartition("_dists")[2]
        for path in (work / "lists").iterdir()
        if path.is_file() and path.name != "lock"
    }
    refuse_unless(
        expected == found and b"Err:" not in output,
        "Incomplete native APT index acquisition",
    )


def playwright_requests(
    work: Path, config: Path, node: Path, cli: Path
) -> tuple[str, ...]:
    refuse_unless(
        native((str(node), "--version")).strip() == b"v24.22.0"
        and native((str(node), str(cli), "--version")).strip() == b"Version 1.64.1",
        "Unexpected locked Playwright or Node identity",
    )
    safe_bin = work / "bin"
    safe_bin.mkdir()
    adapter = safe_bin / "apt-get"
    adapter.write_text(SCAN_ADAPTER, encoding="ascii")
    adapter.chmod(0o700)
    record = work / "requests.txt"
    scan = asyncio.run(
        execute(
            (
                str(node),
                str(cli),
                "install-deps",
                "--dry-run",
                "chromium-headless-shell",
            ),
            {
                **NATIVE_ENV,
                "PATH": str(safe_bin),
                "QUALIFICATION_REQUESTS": str(record),
                "QUALIFICATION_APT": str(config),
            },
            35,
        )
    )
    refuse_unless(
        (work / "requests.txt.ok").is_file()
        and (
            scan.status == 0
            and scan.stdout == b"All system dependencies are installed.\n"
            or scan.status == 1
            and scan.stdout.startswith(b"Missing system dependencies (")
        ),
        "Locked Playwright did not complete its guarded native dry-run",
    )
    requests = tuple(record.read_text(encoding="ascii").splitlines())
    refuse_unless(
        0 < len(requests) <= 128
        and len(set(requests)) == len(requests)
        and all(PACKAGE_NAME.fullmatch(request) for request in requests),
        "Invalid Playwright requests",
    )
    return requests


def candidate_plan(
    config: Path,
    tree: Path,
    requests: tuple[str, ...],
) -> tuple[dict[str, int], tuple[str, ...]]:
    apt = ("/usr/bin/apt-get", "-c", str(config), "install", "--no-install-recommends")
    names = ("--", *requests)
    simulation = native((*apt, "-s", *names), 35).decode("utf-8")
    actions = tuple(
        line
        for line in simulation.splitlines()
        if line.startswith(("Inst ", "Conf ", "Remv ", "Purg "))
    )
    refuse_unless(
        all(line.startswith(("Inst ", "Conf ")) for line in actions),
        "Diagnostic APT selected package removal",
    )
    planned = native((*apt, "-y", "--print-uris", *names), 35).decode("utf-8")
    paths: dict[str, int] = {}
    prefix = f"file:{tree}/"
    for line in planned.splitlines():
        if not line.startswith("'"):
            continue
        uri, _, raw_size, _ = shlex.split(line)
        refuse_unless(uri.startswith(prefix), "Diagnostic APT selected a nonlocal URI")
        path = unquote(uri.removeprefix(prefix), encoding="ascii", errors="strict")
        size = int(raw_size)
        refuse_unless(
            POOL_PATH.fullmatch(path) is not None
            and 0 < size <= 64 * MIB
            and path not in paths,
            "Diagnostic APT selected an invalid package path or size",
        )
        paths[path] = size
    refuse_unless(
        len(paths) == sum(line.startswith("Inst ") for line in actions),
        "Native diagnostic simulation and URI plan disagree",
    )
    return paths, actions


def index_records(path: Path) -> Iterator[dict[bytes, bytes]]:
    with lzma.open(path, "rb") as stream:
        expanded = 0
        fields: dict[bytes, bytes] = {}
        while line := stream.readline(MIB + 1):
            expanded += len(line)
            refuse_unless(
                len(line) <= MIB and expanded <= 256 * MIB,
                "Signed index exceeds diagnostic bounds",
            )
            if not line.strip():
                yield fields
                fields = {}
                continue
            key, boundary, value = line.rstrip(b"\n").partition(b": ")
            if boundary and key in IDENTITY_FIELDS:
                refuse_unless(key not in fields, "Duplicate package identity field")
                fields[key] = value
        if fields:
            yield fields


def signed_packages(
    tree: Path, indexes: tuple[Index, ...], wanted: dict[str, int]
) -> dict[str, Package]:
    admitted: dict[str, Package] = {}
    requested = {path.encode("ascii"): path for path in wanted}
    if not requested:
        return admitted
    for index in indexes:
        for fields in index_records(tree / index.path):
            relative = requested.get(fields.get(b"Filename", b""))
            if relative is None:
                continue
            name, architecture, version, raw_size, sha256 = (
                fields[key].decode("ascii") for key in IDENTITY_FIELDS[1:]
            )
            refuse_unless(
                architecture in ("amd64", "all")
                and PACKAGE_NAME.fullmatch(name) is not None
                and VERSION.fullmatch(version) is not None
                and int(raw_size) == wanted[relative]
                and SHA256.fullmatch(sha256) is not None,
                f"Native candidate differs from its signed identity for {relative}",
            )
            package = Package(
                relative, int(raw_size), sha256, name, architecture, version
            )
            refuse_unless(
                admitted.setdefault(relative, package) == package,
                "Conflicting signed package identities",
            )
    refuse_unless(
        admitted.keys() == wanted.keys(),
        "Native candidate absent from the signed indexes",
    )
    return admitted


def get_package(tree: Path, package: Package) -> None:
    path = fetch(tree, package.path, package.size)
    verify_member(tree, package)
    identity = native(
        (
            "/usr/bin/dpkg-deb",
            "--showformat=${Package}\t${Architecture}\t${Version}\n",
            "--show",
            str(path),
        )
    ).decode("ascii")
    refuse_unless(
        identity == f"{package.name}\t{package.architecture}\t{package.version}\n",
        f"Archive control fields differ from signed identity for {package.path}",
    )


def write_archive(
    root: Path, tree: Path, members: Sequence[Member]
) -> dict[str, int | str]:
    temporary = root / "subset.tar.partial"
    archive_path = root / "subset.tar"
    unique = {member.path for member in members}
    refuse_unless(
        len(members) == len(unique)
        and unique
        == {str(path.relative_to(tree)) for path in tree.rglob("*") if path.is_file()},
        "Producer source inventory differs from the admitted archive inventory",
    )
    with tarfile.open(temporary, "x", format=tarfile.USTAR_FORMAT) as archive:
        for member in sorted(members, key=lambda item: item.path):
            entry = tarfile.TarInfo(member.path)
            entry.size = member.size
            entry.mode = 0o444
            with (tree / member.path).open("rb") as stream:
                archive.addfile(entry, stream)
    temporary.replace(archive_path)
    return {
        "entries": len(members),
        "expanded_bytes": sum(member.size for member in members),
        "size": archive_path.stat().st_size,
        "sha256": digest(archive_path),
    }


def write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="ascii",
    )


def require_custody(root: Path) -> None:
    refuse_unless(
        root.is_absolute()
        and re.fullmatch(r"/[A-Za-z0-9_./-]+", str(root)) is not None
        and root.resolve(strict=True) == root,
        "Private producer location is unsupported",
    )
    status = root.stat()
    refuse_unless(
        stat.S_ISDIR(status.st_mode)
        and status.st_uid == 0
        and stat.S_IMODE(status.st_mode) == 0o700
        and not any(root.iterdir()),
        "Producer requires an empty root-owned mode-0700 directory",
    )
    for parent in root.parents:
        ancestor = parent.stat()
        refuse_unless(
            ancestor.st_uid == 0
            and (not ancestor.st_mode & 0o022 or bool(ancestor.st_mode & stat.S_ISVTX)),
            "Producer root has a writable parent outside its custody",
        )


def prepare(root: Path, node: Path, cli: Path) -> None:
    started = time.monotonic()
    tree = root / "ubuntu"
    tree.mkdir()
    work = root / "discovery"
    work.mkdir()
    initial = (digest(STATUS), digest(MARKS) if MARKS.is_file() else None)
    signer = work / SIGNER.name
    key = SIGNER.read_bytes()
    refuse_unless(
        len(key) == SIGNER_SIZE and hashlib.sha256(key).hexdigest() == SIGNER_SHA256,
        "Ubuntu archive keyring differs from the approved pin",
    )
    signer.write_bytes(key)
    with ThreadPoolExecutor(max_workers=8) as pool:
        metadata = tuple(
            pool.map(lambda suite: load_release(tree, signer, suite), SUITES)
        )
        releases = tuple(release for release, _ in metadata)
        indexes = tuple(index for _, items in metadata for index in items)
        refuse_unless(
            sum(index.size for index in indexes) <= 192 * MIB,
            "Signed indexes exceed diagnostic budget",
        )
        tuple(pool.map(lambda index: get_index(tree, index), indexes))
        metadata_done = time.monotonic()
        config = apt_configuration(work, tree, signer)
        diagnostic_marks = work / "extended_states"
        original_marks = diagnostic_marks.read_bytes()
        apt_index_update(work, config)
        playwright = playwright_requests(work, config, node, cli)
        requests = {"playwright": playwright, "console": CONSOLE_REQUESTS}
        candidates: dict[str, tuple[str, ...]] = {}
        plans: dict[str, tuple[str, ...]] = {}
        wanted: dict[str, int] = {}
        for operation, names in requests.items():
            diagnostic_marks.write_bytes(original_marks)
            paths, actions = candidate_plan(config, tree, names)
            candidates[operation] = tuple(sorted(paths))
            plans[operation] = actions
            for path, size in paths.items():
                refuse_unless(
                    wanted.setdefault(path, size) == size,
                    "Inconsistent native package size",
                )
        refuse_unless(
            len(wanted) <= 200 and sum(wanted.values()) <= 128 * MIB,
            "Package candidates exceed diagnostic budget",
        )
        refuse_unless(
            initial == (digest(STATUS), digest(MARKS) if MARKS.is_file() else None),
            "Native package state changed during diagnostic discovery",
        )
        discovery_done = time.monotonic()
        admitted = signed_packages(tree, indexes, wanted)
        packages = tuple(admitted[path] for path in sorted(admitted))
        tuple(pool.map(lambda package: get_package(tree, package), packages))
    download_done = time.monotonic()
    archive = write_archive(root, tree, (*releases, *indexes, *packages))
    (root / "requests.txt").write_text("\n".join(playwright) + "\n", encoding="ascii")
    write_json(
        root / "discovery.json",
        {
            "initial_state": {
                "dpkg_status": initial[0],
                "apt_marks": initial[1],
            },
            "independent_initial_state_plans": plans,
            "tools": {
                "node_sha256": digest(node),
                "playwright_cli_sha256": digest(cli),
            },
            "timings": {
                "authenticate_metadata": round(metadata_done - started, 3),
                "native_discovery": round(discovery_done - metadata_done, 3),
                "authenticate_packages": round(download_done - discovery_done, 3),
                "close_archive": round(time.monotonic() - download_done, 3),
            },
        },
    )
    write_json(
        root / "manifest.json",
        {
            "schema": 1,
            "archive": archive,
            "releases": [asdict(release) for release in releases],
            "indexes": [asdict(index) for index in indexes],
            "packages": [asdict(package) for package in packages],
            "requests": requests,
            "candidates": candidates,
        },
    )
    sys.stdout.write(
        f"producer=complete releases={len(releases)} indexes={len(indexes)} "
        f"packages={len(packages)} archive_bytes={archive['size']}\n"
    )


def noble_runner() -> bool:
    os_release = Path("/etc/os-release").read_text(encoding="ascii").splitlines()
    return (
        "VERSION_CODENAME=noble" in os_release
        and native(("/usr/bin/dpkg", "--print-architecture")).strip() == b"amd64"
    )


def main(arguments: Sequence[str]) -> None:
    refuse_unless(
        len(arguments) == 3,
        "Usage: prepare.py <private-root> <absolute-node> <absolute-playwright-cli>",
    )
    root, node, cli = (Path(argument) for argument in arguments)
    refuse_unless(
        sys.platform == "linux" and os.geteuid() == 0 and noble_runner(),
        "Producer requires a disposable Noble amd64 runner and root custody",
    )
    refuse_unless(
        all(path.is_absolute() and path.is_file() for path in (node, cli)),
        "Locked Node and Playwright require absolute file paths",
    )
    require_custody(root)
    os.umask(0o077)
    prepare(root, node, cli)


if __name__ == "__main__":
    main(sys.argv[1:])
