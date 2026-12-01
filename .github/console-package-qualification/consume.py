from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from hashlib import file_digest, sha256
from pathlib import Path
from tarfile import HeaderError, TarInfo
from time import monotonic
from typing import BinaryIO, cast
from urllib.parse import unquote

APT = "/usr/bin/apt-get"
DPKG_STATUS = Path("/var/lib/dpkg/status")
DPKG_LOG = Path("/var/log/dpkg.log")
APT_MARKS = Path("/var/lib/apt/extended_states")
FRONTEND_LOCK = Path("/var/lib/dpkg/lock-frontend")
SIGNER = Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
KEY_SHA = "80a36b0a6de2f69f49d2df75ef473ccde121e9e190b9ea01d20a4f63778d5c31"
BASE_SHA = "cdb2f31d809f589719a53c6ad15f255b27569c4059542ada282aaa21b8e164b0"
FINGERPRINT = "F6ECB3762474EDA9D21B7022871920D1991BC93C"
SUITES = ("noble", "noble-updates", "noble-security", "noble-backports")
COMPONENTS = ("main", "restricted", "universe", "multiverse")
CONSOLE = ("libnss3-tools", "xdg-utils")
INSTALL = ("install", "-y", "--no-install-recommends")
MULTI_ARCH = frozenset({"none", "same", "foreign", "allowed"})
ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
}
HEX = re.compile(r"[a-f0-9]{64}")
NAME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,63}")
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.+:~\-]{0,191}")
ROOT_PATH = re.compile(r"/[a-zA-Z0-9_.\-/]{1,190}")
POOL_PATH = re.compile(
    r"pool/(?:main|restricted|universe|multiverse)/(?:[a-z0-9.+-]+/){2}[a-zA-Z0-9.+~_%:\-]+\.deb"
)
SOLVER = re.compile(
    r"(Inst|Conf) ([a-z0-9.+-]+)(?::amd64)? (?:\[([^\]]+)\] )?"
    r"\(([^ ]+) .+ \[(amd64|all)\]\)(?: \[.*\])?"
)
MAX_ARCHIVE = 384 * 1024 * 1024
MAX_RECORD = 1024 * 1024
MAX_PROTOCOL = 4 * 1024 * 1024


class Refuse(RuntimeError):
    pass


def require(condition: object, reason: str) -> None:
    if not condition:
        raise Refuse(reason)


def emit(phase: str, **details: object) -> None:
    sys.stdout.write(json.dumps({"phase": phase, **details}, sort_keys=True) + "\n")
    sys.stdout.flush()


def record(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise Refuse("invalid-object")
    return cast(dict[str, object], value)


def array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise Refuse("invalid-array")
    return cast(list[object], value)


def string(value: object) -> str:
    if not isinstance(value, str):
        raise Refuse("invalid-string")
    return value


def number(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise Refuse("invalid-integer")
    return value


def store(path: Path, value: object) -> None:
    with path.open("x", encoding="ascii") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")


def open_owned(path: Path, limit: int) -> BinaryIO:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    stream = os.fdopen(descriptor, "rb")
    status = os.fstat(stream.fileno())
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_uid != 0
        or status.st_mode & 0o022
        or status.st_nlink != 1
        or not 0 < status.st_size <= limit
    ):
        stream.close()
        raise Refuse("input-custody-or-size")
    return stream


def private_json(path: Path) -> dict[str, object]:
    with open_owned(path, MAX_RECORD) as stream:
        value: object = json.load(stream)
        return record(value)


def owned_root(root: Path) -> None:
    require(
        os.geteuid() == 0 and sys.platform == "linux", "requires-private-linux-root"
    )
    require(
        ROOT_PATH.fullmatch(str(root)) and root.resolve(strict=True) == root,
        "invalid-root-path",
    )
    for parent in (root, *root.parents):
        info = parent.stat(follow_symlinks=False)
        require(
            info.st_uid == 0
            and stat.S_ISDIR(info.st_mode)
            and not info.st_mode & 0o022,
            "path-custody",
        )
    require(stat.S_IMODE(root.stat().st_mode) == 0o700, "root-mode")


def run(
    command: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    log: Path | None = None,
    executable: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    async def execute(stream: BinaryIO | None) -> subprocess.CompletedProcess[bytes]:
        process = await asyncio.create_subprocess_exec(
            *command,
            executable=executable,
            env=ENV if env is None else env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if stream is None else stream,
            stderr=(
                asyncio.subprocess.PIPE if stream is None else asyncio.subprocess.STDOUT
            ),
        )
        stdout, stderr = await process.communicate()
        return subprocess.CompletedProcess(
            command, await process.wait(), stdout or b"", stderr or b""
        )

    if log is None:
        return asyncio.run(execute(None))
    with log.open("xb") as stream:
        return asyncio.run(execute(stream))


def output(command: Sequence[str], reason: str) -> str:
    result = run(command)
    require(result.returncode == 0 and len(result.stdout) <= MAX_PROTOCOL, reason)
    return result.stdout.decode("utf-8")


@dataclass(frozen=True)
class Member:
    path: str
    size: int
    sha256: str

    @classmethod
    def from_record(cls, data: dict[str, object]) -> Member:
        item = cls(string(data["path"]), number(data["size"]), string(data["sha256"]))
        require(
            0 < item.size <= MAX_ARCHIVE and HEX.fullmatch(item.sha256),
            "invalid-member-size-or-hash",
        )
        return item


@dataclass(frozen=True)
class Package:
    name: str
    architecture: str
    version: str
    member: Member

    @classmethod
    def from_record(cls, data: dict[str, object], member: Member) -> Package:
        pkg = cls(
            string(data["name"]),
            string(data["architecture"]),
            string(data["version"]),
            member,
        )
        require(
            NAME.fullmatch(pkg.name) and pkg.architecture in {"amd64", "all"},
            "invalid-package-identity",
        )
        require(
            VERSION.fullmatch(pkg.version) and POOL_PATH.fullmatch(member.path),
            "invalid-package-path-or-version",
        )
        require(
            not {".", ".."}.intersection(member.path.split("/")), "unsafe-package-path"
        )
        return pkg


@dataclass(frozen=True)
class Archive:
    size: int
    sha256: str
    expanded: int
    entries: dict[str, Member]
    packages: dict[tuple[str, str, str], Package]
    releases: dict[str, dict[str, object]]
    indexes: dict[tuple[str, str], Member]
    requests: dict[str, tuple[str, ...]]

    @classmethod
    def from_record(cls, manifest: dict[str, object]) -> Archive:
        require(manifest["schema"] == 1, "manifest-schema")
        archive = record(manifest["archive"])
        size, digest = number(archive["size"]), string(archive["sha256"])
        expanded = number(archive["expanded_bytes"])
        require(
            0 < expanded < size <= MAX_ARCHIVE and HEX.fullmatch(digest),
            "archive-bounds",
        )
        entries: dict[str, Member] = {}
        releases: dict[str, dict[str, object]] = {}
        indexes: dict[tuple[str, str], Member] = {}
        packages: dict[tuple[str, str, str], Package] = {}
        for kind in ("releases", "indexes", "packages"):
            for raw in array(manifest[kind]):
                data = record(raw)
                member = Member.from_record(data)
                path = member.path
                require(path not in entries, "duplicate-archive-path")
                entries[path] = member
                if kind == "releases":
                    suite = string(data["suite"])
                    require(
                        suite in SUITES and path == f"dists/{suite}/InRelease",
                        "invalid-release-path",
                    )
                    require(
                        suite != "noble" or member.sha256 == BASE_SHA,
                        "wrong-base-release",
                    )
                    releases[suite] = data
                elif kind == "indexes":
                    suite, component = string(data["suite"]), string(data["component"])
                    require(
                        suite in SUITES and component in COMPONENTS,
                        "invalid-index-target",
                    )
                    expected = (
                        f"dists/{suite}/{component}/binary-amd64/by-hash/SHA256/"
                        f"{member.sha256}"
                    )
                    require(
                        path == expected and (suite, component) not in indexes,
                        "invalid-index-path",
                    )
                    indexes[suite, component] = member
                else:
                    pkg = Package.from_record(data, member)
                    key = pkg.name, pkg.architecture, pkg.version
                    require(key not in packages, "ambiguous-package-identity")
                    packages[key] = pkg
        require(
            set(releases) == set(SUITES) and len(indexes) == 16, "incomplete-metadata"
        )
        require(
            20 <= len(entries) <= 404 and len(entries) == number(archive["entries"]),
            "invalid-entry-count",
        )
        require(
            expanded == sum(item.size for item in entries.values()),
            "invalid-expanded-size",
        )
        all_requests = record(manifest["requests"])
        requests = {
            key: tuple(string(item) for item in array(all_requests[key]))
            for key in ("playwright", "console")
        }
        require(requests["console"] == CONSOLE, "wrong-console-requests")
        names = requests["playwright"]
        require(
            1 <= len(names) <= 128 and len(set(names)) == len(names),
            "invalid-playwright-requests",
        )
        require(
            all(NAME.fullmatch(name) for name in names), "invalid-playwright-request"
        )
        return cls(
            size, digest, expanded, entries, packages, releases, indexes, requests
        )


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def stage_path(root: Path) -> Path:
    return root.with_name(root.name + ".apt")


def extract_archive(archive_path: Path, source: Path, manifest: Archive) -> None:
    with open_owned(archive_path, MAX_ARCHIVE) as archive:
        identity = os.fstat(archive.fileno())
        require(identity.st_size == manifest.size, "archive-size")
        require(
            file_digest(archive, "sha256").hexdigest() == manifest.sha256,
            "archive-hash",
        )
        archive.seek(0)
        source.mkdir()
        admitted: set[str] = set()
        for _ in manifest.entries:
            header = archive.read(512)
            require(
                len(header) == 512 and header[257:265] == b"ustar\x0000",
                "unsafe-tar-header",
            )
            entry = TarInfo.frombuf(header, "ascii", "strict")
            require(
                entry.type == b"0"
                and not entry.linkname
                and entry.name in manifest.entries
                and entry.name not in admitted,
                "unsafe-tar-entry",
            )
            expected = manifest.entries[entry.name]
            require(entry.size == expected.size, "member-size")
            target = source / entry.name
            target.parent.mkdir(parents=True, exist_ok=True)
            remaining = entry.size
            digest = sha256()
            with target.open("xb") as stream:
                while remaining:
                    chunk = archive.read(min(1024 * 1024, remaining))
                    require(chunk, "truncated-member")
                    stream.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
            require(digest.hexdigest() == expected.sha256, "member-hash")
            target.chmod(0o444)
            padding = (-entry.size) % 512
            require(archive.read(padding) == bytes(padding), "invalid-tar-padding")
            admitted.add(entry.name)
        require(admitted == manifest.entries.keys(), "incomplete-tar")
        tail_size = identity.st_size - archive.tell()
        require(
            1024 <= tail_size <= 11264 and archive.read(tail_size) == bytes(tail_size),
            "invalid-tar-end",
        )
        later = os.fstat(archive.fileno())
        require(
            (later.st_size, later.st_ctime_ns, later.st_mtime_ns)
            == (identity.st_size, identity.st_ctime_ns, identity.st_mtime_ns),
            "archive-changed-in-custody",
        )
    for current, _, _ in os.walk(source, topdown=False):
        Path(current).chmod(0o555)


def admit_metadata(
    source: Path, key: Path, manifest: Archive
) -> tuple[set[tuple[str, str]], list[str]]:
    populated: set[tuple[str, str]] = set()
    native_expiry: list[str] = []
    for suite, release in manifest.releases.items():
        signature = run(
            (
                "/usr/bin/gpgv",
                "--keyring",
                str(key),
                "--status-fd",
                "2",
                "--output",
                "-",
                str(source / string(release["path"])),
            )
        )
        signers = [
            line.split()[2]
            for line in signature.stderr.decode("utf-8").splitlines()
            if line.startswith("[GNUPG:] VALIDSIG ")
        ]
        require(
            signature.returncode == 0 and signers == [FINGERPRINT],
            "ubuntu-release-signature",
        )
        lines = signature.stdout.decode("utf-8").splitlines()
        fields = dict(
            line.split(": ", 1)
            for line in lines
            if ": " in line and not line.startswith(" ")
        )
        require(
            all(
                fields.get(key) == value
                for key, value in {
                    "Origin": "Ubuntu",
                    "Label": "Ubuntu",
                    "Suite": suite,
                    "Codename": "noble",
                    "Acquire-By-Hash": "yes",
                    "Date": release["date"],
                    "Valid-Until": release["valid_until"],
                }.items()
            )
            and "amd64" in fields["Architectures"].split()
            and set(COMPONENTS) <= set(fields["Components"].split()),
            "ubuntu-release-identity",
        )
        if "Valid-Until" in fields:
            native_expiry.append(suite)
        hashes: dict[str, tuple[str, int]] = {}
        for line in lines[lines.index("SHA256:") + 1 :]:
            if not line.startswith(" "):
                break
            sha, size, path = line.split()
            require(path not in hashes, "signed-index-duplicate")
            hashes[path] = sha, int(size)
        for component in COMPONENTS:
            index = manifest.indexes[suite, component]
            index_path = f"{component}/binary-amd64/Packages"
            require(
                hashes[f"{index_path}.xz"] == (index.sha256, index.size),
                "signed-index-identity",
            )
            if hashes[index_path][1] > 0:
                populated.add((suite, component))
    return populated, native_expiry


def prepare_apt(root: Path, manifest: Archive) -> set[tuple[str, str]]:
    stage = stage_path(root)
    stage.mkdir()
    stage.chmod(0o711)
    for directory in ("lists", "archives", "sourceparts"):
        path = stage / directory
        path.mkdir()
        path.chmod(0o755)
    key = stage / "ubuntu.gpg"
    with open_owned(SIGNER, 3607) as signer:
        signer_bytes = signer.read()
    require(
        len(signer_bytes) == 3607 and sha256(signer_bytes).hexdigest() == KEY_SHA,
        "ubuntu-key-pin",
    )
    key.write_bytes(signer_bytes)
    key.chmod(0o444)
    start = monotonic()
    source = stage / "ubuntu"
    extract_archive(root / "subset.tar", source, manifest)
    emit(
        "archive-admitted",
        elapsed_seconds=round(monotonic() - start, 3),
        size=manifest.size,
        sha256=manifest.sha256,
        expanded_bytes=manifest.expanded,
        entries=len(manifest.entries),
    )
    populated, expiry = admit_metadata(source, key, manifest)
    (stage / "ubuntu.sources").write_text(
        f"Types: deb\nURIs: file:{source}\nSuites: {' '.join(SUITES)}\n"
        f"Components: {' '.join(COMPONENTS)}\nArchitectures: amd64\nTargets: Packages\n"
        f"By-Hash: force\nSigned-By: {key}\n",
        encoding="ascii",
    )
    emit(
        "ubuntu-metadata-admitted",
        expected_indexes=len(populated),
        native_expiry_suites=expiry,
    )
    return populated


def apt_config(root: Path) -> dict[str, str]:
    stage = stage_path(root)
    return {
        "Dir::Etc::sourceparts": str(stage / "sourceparts"),
        "Dir::Etc::sourcelist": str(stage / "ubuntu.sources"),
        "Dir::State::lists": str(stage / "lists"),
        "Dir::State::status": str(DPKG_STATUS),
        "Dir::State::extended_states": str(APT_MARKS),
        "Dir::Cache::archives": str(stage / "archives"),
        "Dir::Cache::pkgcache": "",
        "Dir::Cache::srcpkgcache": "",
        "APT::Architecture": "amd64",
        "Acquire::Languages": "none",
        "Acquire::Check-Date": "true",
        "Acquire::Check-Valid-Until": "true",
        "Acquire::AllowInsecureRepositories": "false",
        "Acquire::AllowWeakRepositories": "false",
        "Acquire::AllowDowngradeToInsecureRepositories": "false",
        "Acquire::CompressionTypes::Order::": "xz",
        "APT::Get::AllowUnauthenticated": "false",
        "APT::Get::allow-downgrades": "false",
        "APT::Get::allow-remove-essential": "false",
        "APT::Get::Remove": "false",
        "APT::Update::Error-Mode": "any",
        "Debug::NoLocking": "false",
    }


def selectors(values: dict[str, str]) -> tuple[str, ...]:
    return tuple(
        part for key, value in values.items() for part in ("-o", f"{key}={value}")
    )


def validate_config(actual: dict[str, list[str]], root: Path) -> None:
    for key, expected in apt_config(root).items():
        if key == "Acquire::Languages":
            scalar = actual.get("acquire::languages", [""])
            list_key = "acquire::languages::"
            listed = actual.get(list_key, [])
            require(
                not any(tag.startswith(list_key) and tag != list_key for tag in actual),
                "native-configuration-named-language",
            )
            require(
                (scalar == [expected] and not listed)
                or (scalar == [""] and listed == [expected]),
                f"native-configuration-mismatch:{key}",
            )
            continue
        if expected:
            require(
                actual.get(key.lower(), []).count(expected) == 1,
                f"native-configuration-mismatch:{key}",
            )
            if not key.endswith("::"):
                require(
                    actual[key.lower()] == [expected], "native-configuration-ambiguous"
                )
        else:
            require(actual.get(key.lower(), [""]) == [""], "native-cache-not-private")
    require(actual.get("rootdir", ["/"]) in (["/"], [""]), "native-root-mismatch")
    require(
        not any(
            values and any(values) and key.startswith("apt::sources::with")
            for key, values in actual.items()
        ),
        "supplemental-source",
    )
    require(
        actual.get("apt::sandbox::user", ["_apt"]) == ["_apt"],
        "native-apt-sandbox-disabled",
    )


def config_dump(root: Path) -> dict[str, list[str]]:
    result = run(
        (APT, *selectors(apt_config(root)), "dump"), executable="/usr/bin/apt-config"
    )
    require(
        result.returncode == 0 and len(result.stdout) <= MAX_PROTOCOL, "native-config"
    )
    config: dict[str, list[str]] = {}
    for line in result.stdout.decode("utf-8").splitlines():
        key, separator, value = line.partition(' "')
        if separator and value.endswith('";'):
            config.setdefault(key.lower(), []).append(value[:-2])
    validate_config(config, root)
    return config


def native_update(root: Path, populated: set[tuple[str, str]]) -> None:
    start = monotonic()
    log = root / "native-update.log"
    result = run((APT, *selectors(apt_config(root)), "update"), log=log)
    require(result.returncode == 0, "native-update-failed")
    with log.open(encoding="utf-8") as stream:
        require(
            not any(re.match(r"(?:[WE]:|Err:)", line) for line in stream),
            "native-update-non-clean",
        )
    names = tuple(
        item.name for item in (stage_path(root) / "lists").iterdir() if item.is_file()
    )
    indexes = {
        (suite, component)
        for suite in SUITES
        for component in COMPONENTS
        if any(
            re.search(
                rf"_dists_{suite}_{component}_binary-amd64_Packages(?:\.[a-z0-9]+)?$",
                name,
            )
            for name in names
        )
    }
    require(
        indexes == populated and sum("_InRelease" in name for name in names) == 4,
        "native-list-closure",
    )
    timing = {
        "elapsed_seconds": round(monotonic() - start, 3),
        "indexes": len(indexes),
        "releases": 4,
    }
    store(root / "native-update-timing.json", timing)
    emit("native-update", **timing)


def state_hash(path: Path) -> str | None:
    if path.is_file():
        return digest_file(path)
    return None


def apt_state() -> dict[str, object]:
    marks = output(("/usr/bin/apt-mark", "showauto"), "native-apt-marks")
    return {
        "status_sha256": digest_file(DPKG_STATUS),
        "dpkg_log_sha256": state_hash(DPKG_LOG),
        "extended_states_sha256": state_hash(APT_MARKS),
        "auto": sorted(marks.splitlines()),
    }


def inventory() -> dict[str, tuple[str, str]]:
    result = output(
        (
            "/usr/bin/dpkg-query",
            "-W",
            "-f=${Package}\t${Architecture}\t${Version}\t${db:Status-Status}\n",
        ),
        "native-dpkg-inventory",
    )
    result_by_name: dict[str, tuple[str, str]] = {}
    for line in result.splitlines():
        name, arch, version, status = line.split("\t")
        if status == "installed":
            require(name not in result_by_name, "unsupported-foreign-multiarch-state")
            result_by_name[name] = (version, arch)
    return result_by_name


def compare_unchanged(
    before: dict[str, object], after: dict[str, object], requested: Sequence[str]
) -> dict[str, object]:
    require(
        before["status_sha256"] == after["status_sha256"]
        and before["dpkg_log_sha256"] == after["dpkg_log_sha256"],
        "nonmutating-operation-changed-dpkg",
    )
    old, new = (
        set(map(string, array(before["auto"]))),
        set(map(string, array(after["auto"]))),
    )
    marked_manual, marked_auto = sorted(old - new), sorted(new - old)
    require(
        not marked_auto and set(marked_manual) <= set(requested),
        "unexpected-bookkeeping-delta",
    )
    return {
        "dpkg_unchanged": True,
        "marked_manual": marked_manual,
        "marked_auto": marked_auto,
        "extended_states_changed": before["extended_states_sha256"]
        != after["extended_states_sha256"],
    }


def native_plan(
    root: Path, name: str, manifest: Archive, *, deny: bool = False
) -> dict[str, object]:
    phase = monotonic()
    requests = manifest.requests[name]
    settled = inventory()
    simulation = output(
        (APT, *selectors(apt_config(root)), "-s", *INSTALL, *requests),
        "native-plan-solver",
    )
    planned: dict[str, dict[str, object]] = {}
    configs: set[str] = set()
    for line in simulation.splitlines():
        require(
            not line.startswith(("Remv ", "Purg ", "E:")), "solver-removal-or-error"
        )
        if not line.startswith(("Inst ", "Conf ")):
            continue
        match = SOLVER.fullmatch(line)
        if match is None:
            raise Refuse("unknown-solver-action")
        operation, name_, old_version, new_version, arch = match.groups()
        identity = name_, arch, new_version
        if identity not in manifest.packages:
            raise Refuse("signed-package-closure-missing")
        if operation == "Conf":
            require(name_ not in configs, "repeated-solver-configuration")
            configs.add(name_)
            continue
        package = manifest.packages[identity]
        old = settled.get(name_, ("-", "-"))
        require(
            name_ not in planned and old[0] == (old_version or "-"),
            "solver-old-identity",
        )
        if old_version is not None:
            require(
                run(
                    (
                        "/usr/bin/dpkg",
                        "--compare-versions",
                        old_version,
                        "lt",
                        new_version,
                    )
                ).returncode
                == 0,
                "solver-downgrade-or-reinstall",
            )
        planned[name_] = {
            "old": old,
            "new": (new_version, arch),
            "member": asdict(package.member),
        }
    require(configs == set(planned), "solver-configuration-not-closed")
    deny_names = tuple(pkg for pkg in requests if pkg in planned)
    require(not deny or deny_names, "absence-of-signed-console-refusal-witness")
    emit(
        "native-plan",
        operation=name,
        elapsed_seconds=round(monotonic() - phase, 3),
        archives=len(planned),
        configurations=len(configs),
    )
    return {
        "operation": name,
        "packages": planned,
        "deny": deny_names[0] if deny else None,
        "requests": list(requests),
        "before": apt_state() if not planned else None,
    }


def native_parent_lock() -> bool:
    parents: set[int] = set()
    current = os.getppid()
    for _ in range(8):
        if current <= 1:
            break
        proc = Path(f"/proc/{current}")
        if (proc / "exe").resolve(strict=True) == Path(APT):
            parents.add(current)
            break
        status = (proc / "status").read_text(encoding="utf-8")
        current = int(
            next(
                line.split()[1]
                for line in status.splitlines()
                if line.startswith("PPid:")
            )
        )
    lock = FRONTEND_LOCK.stat()
    for line in Path("/proc/locks").read_text(encoding="ascii").splitlines():
        columns = line.split()
        if len(columns) != 8 or columns[3] != "WRITE" or int(columns[4]) not in parents:
            continue
        major, minor, inode = columns[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == (
            os.major(lock.st_dev),
            os.minor(lock.st_dev),
            lock.st_ino,
        ):
            return True
    return False


def hook_command(root: Path, mode: str) -> str:
    return shlex.join(
        ("/usr/bin/python3", "-I", str(Path(__file__).resolve()), mode, str(root))
    )


def write_adapter(root: Path, name: str, mode: str) -> None:
    adapter = root / "bin" / name
    adapter.write_text(
        f'#!/bin/sh\nexec {hook_command(root, mode)} "$@"\n', encoding="ascii"
    )
    adapter.chmod(0o500)


def verify_v3(root: Path) -> None:
    require(native_parent_lock(), "frontend-lock-not-held-by-invoking-apt")
    require(os.environ.get("APT_HOOK_INFO_FD") == "0", "native-hook-fd")
    event = sys.stdin.buffer.read(MAX_PROTOCOL + 1)
    require(0 < len(event) <= MAX_PROTOCOL, "v3-protocol-bounds")
    header, separator, actions = event.decode("utf-8").partition("\n\n")
    fields = header.splitlines()
    require(
        separator and fields and fields[0] == "VERSION 3",
        "unsupported-apt-hook-version",
    )
    config: dict[str, list[str]] = {}
    for line in fields[1:]:
        key, sep, value = line.partition("=")
        require(sep, "invalid-v3-configuration")
        config.setdefault(unquote(key).lower(), []).append(unquote(value))
    validate_config(config, root)
    require(
        str(root / "bin" / "verify-v3") in config.get("dpkg::pre-install-pkgs::", []),
        "missing-effective-v3-hook",
    )
    plan = private_json(root / "current-plan.json")
    expected = record(plan["packages"])
    archives: list[str] = []
    configured: list[str] = []
    denied = plan["deny"]
    require(expected, "v3-on-empty-plan")
    for line in actions.splitlines():
        parts = line.split(" ", 8)
        require(len(parts) == 9, "invalid-v3-action")
        (
            name,
            old_ver,
            old_arch,
            old_multi,
            direction,
            new_ver,
            new_arch,
            new_multi,
            action,
        ) = parts
        require(
            direction == "<" and action != "**REMOVE**",
            "native-removal-downgrade-or-reinstall",
        )
        require(name in expected, "unplanned-native-package")
        package = record(expected[name])
        old_expected, new_expected = array(package["old"]), array(package["new"])
        for field, actual, planned in (
            ("old-version", old_ver, old_expected[0]),
            ("old-architecture", old_arch, old_expected[1]),
            ("new-version", new_ver, new_expected[0]),
            ("new-architecture", new_arch, new_expected[1]),
        ):
            require(actual == planned, f"native-identity-mismatch:{name}:{field}")
        require(
            old_multi in MULTI_ARCH
            and new_multi in MULTI_ARCH
            and (old_ver != "-" or old_multi == "none"),
            f"native-v3-multi-arch:{name}",
        )
        if action == "**CONFIGURE**":
            configured.append(name)
            continue
        member = Member.from_record(record(package["member"]))
        protected = stage_path(root) / "ubuntu" / member.path
        require(action == str(protected), "native-archive-outside-owned-source")
        status = protected.lstat()
        require(
            stat.S_ISREG(status.st_mode) and not status.st_mode & 0o222,
            "native-archive-not-read-only",
        )
        with open_owned(protected, member.size) as stream:
            require(
                os.fstat(stream.fileno()).st_size == member.size, "native-archive-size"
            )
            require(
                file_digest(stream, "sha256").hexdigest() == member.sha256,
                "native-archive-hash",
            )
        archives.append(name)
    require(
        Counter(archives) == Counter(expected.keys())
        and Counter(configured) == Counter(expected.keys()),
        "native-plan-not-exact",
    )
    receipt = {
        "native_frontend_lock": True,
        "archives": archives,
        "configurations": configured,
        "actions": {name: expected[name] for name in archives},
    }
    if denied is not None:
        require(denied in archives, "denied-archive-not-present")
        store(
            root / "current-refused.json",
            {**receipt, "reason": "signed-readable-archive-denied"},
        )
        raise Refuse("signed-readable-archive-denied")
    store(root / "current-v3.json", receipt)


def verify_noop(root: Path) -> None:
    require(native_parent_lock(), "noop-frontend-lock-not-held-by-invoking-apt")
    plan = private_json(root / "current-plan.json")
    require(
        not record(plan["packages"]) and not (root / "current-v3.json").exists(),
        "not-a-zero-dpkg-plan",
    )
    before, after = record(plan["before"]), apt_state()
    requests = tuple(map(string, array(plan["requests"])))
    settled = inventory()
    auto = set(map(string, array(after["auto"])))
    require(
        all(name in settled and name not in auto for name in requests),
        "missing-or-auto-marked-noop-request",
    )
    store(
        root / "current-noop.json",
        {
            "native_frontend_lock": True,
            "installed_requests": {name: settled[name] for name in requests},
            **compare_unchanged(before, after, requests),
        },
    )


def do_update(root: Path) -> None:
    require(not (root / "playwright-update.ok").exists(), "repeated-playwright-update")
    index_names = array(private_json(root / "indexes.json")["indexes"])
    populated: set[tuple[str, str]] = set()
    for item in index_names:
        suite, component = array(item)
        populated.add((string(suite), string(component)))
    native_update(root, populated)
    (root / "playwright-update.ok").touch(exist_ok=False)


def execute_install(
    root: Path, arguments: Sequence[str], plan: dict[str, object]
) -> int:
    requests = tuple(string(item) for item in array(plan["requests"]))
    require(
        tuple(arguments) == (*INSTALL, *requests), "unexpected-native-apt-arguments"
    )
    require((root / "playwright-update.ok").is_file(), "apt-install-before-update")
    require(
        not (root / "current-dispatched.ok").exists(), "repeated-native-apt-install"
    )
    (root / "current-dispatched.ok").touch(exist_ok=False)
    hook = str(root / "bin" / "verify-v3")
    scoped = {
        "DPkg::Pre-Install-Pkgs::": hook,
        f"DPkg::Tools::Options::{hook}::Version": "3",
    }
    if not record(plan["packages"]):
        scoped["APT::Install::Post-Invoke-Success::"] = str(
            root / "bin" / "verify-noop"
        )
    name = string(plan["operation"])
    suffix = "-refused" if plan["deny"] is not None else ""
    started = monotonic()
    result = run(
        (APT, *selectors(apt_config(root)), *selectors(scoped), *arguments),
        log=root / f"native-{name}{suffix}.log",
    )
    timing = {
        "operation": name,
        "refusal_requested": bool(suffix),
        "status": result.returncode,
        "elapsed_seconds": round(monotonic() - started, 3),
    }
    store(root / f"native-{name}{suffix}-timing.json", timing)
    emit("native-install", **timing)
    return result.returncode


def execute_playwright_apt(root: Path, arguments: Sequence[str]) -> int:
    require(
        not (root / "playwright-finished.ok").exists(),
        "playwright-package-stage-already-settled",
    )
    if tuple(arguments) == ("update",):
        do_update(root)
        return 0
    require((root / "playwright-update.ok").is_file(), "apt-install-before-update")
    manifest = Archive.from_record(private_json(root / "manifest.json"))
    require(
        tuple(arguments) == (*INSTALL, *manifest.requests["playwright"]),
        "unexpected-playwright-arguments",
    )
    require(not (root / "current-plan.json").exists(), "repeated-playwright-install")
    plan = native_plan(root, "playwright", manifest)
    store(root / "current-plan.json", plan)
    return execute_install(root, arguments, plan)


def install_report(root: Path, name: str) -> dict[str, object]:
    paths = {suffix: root / f"current-{suffix}.json" for suffix in ("v3", "noop")}
    reports = {
        suffix: private_json(path) for suffix, path in paths.items() if path.is_file()
    }
    require(len(reports) == 1, "missing-or-ambiguous-native-install-proof")
    require(not (root / "current-refused.json").exists(), "unexpected-native-refusal")
    for suffix in reports:
        paths[suffix].unlink()
    (root / "current-dispatched.ok").unlink()
    (root / "current-plan.json").unlink()
    emit("native-install-proved", operation=name, boundary=next(iter(reports)))
    return {
        "witness": reports,
        "timing": private_json(root / f"native-{name}-timing.json"),
    }


def package_work(root: Path, node: str, cli: str, profile: str) -> int:
    started = monotonic()
    require(profile in {"hosted", "missing"}, "invalid-profile")
    require(
        all(Path(path).is_absolute() and Path(path).is_file() for path in (node, cli)),
        "unavailable-pinned-playwright-cli",
    )
    require(
        output((node, "--version"), "node-identity").strip() == "v24.22.0", "wrong-node"
    )
    require(
        output((node, cli, "--version"), "playwright-identity").strip()
        == "Version 1.64.1",
        "wrong-playwright",
    )
    apt = output((APT, "--version"), "native-apt-identity").splitlines()[0]
    expected_banner, expected_package = (
        ("apt 2.8.4 (amd64)", "2.8.4ubuntu0.1")
        if profile == "hosted"
        else ("apt 2.8.3 (amd64)", "2.8.3")
    )
    package_apt = output(
        ("/usr/bin/dpkg-query", "-W", "-f=${Version}", "apt"), "native-apt-package"
    ).strip()
    require(
        apt == expected_banner and package_apt == expected_package,
        "unsupported-native-apt",
    )
    require(
        output(("/usr/bin/dpkg", "--print-architecture"), "native-architecture").strip()
        == "amd64"
        and not output(
            ("/usr/bin/dpkg", "--print-foreign-architectures"), "native-foreign-arch"
        ).strip()
        and not output(("/usr/bin/dpkg", "--audit"), "native-dpkg-audit").strip(),
        "unsupported-or-unsettled-dpkg",
    )
    original = inventory()
    require(
        all((name in original) == (profile == "hosted") for name in CONSOLE),
        "wrong-console-starting-state",
    )
    manifest = Archive.from_record(private_json(root / "manifest.json"))
    populated = prepare_apt(root, manifest)
    config = config_dump(root)
    hook_keys = (
        "apt::update::post-invoke",
        "apt::update::post-invoke-success",
        "dpkg::pre-invoke",
        "dpkg::post-invoke",
    )
    hook_counts = {
        key: len([value for value in config.get(f"{key}::", []) if value])
        for key in hook_keys
    }
    emit(
        "native-profile",
        apt=apt,
        dpkg=output(("/usr/bin/dpkg", "--version"), "native-dpkg-version").splitlines()[
            0
        ],
        ordinary_hook_counts=hook_counts,
    )
    store(root / "indexes.json", {"indexes": sorted(populated)})

    adapters = root / "bin"
    adapters.mkdir(mode=0o700)
    (adapters / "sh").symlink_to("/bin/sh")
    write_adapter(root, "apt-get", "apt")
    write_adapter(root, "verify-v3", "v3")
    write_adapter(root, "verify-noop", "noop")
    playwright = run(
        (node, cli, "install-deps", "chromium-headless-shell"),
        env={**ENV, "PATH": str(adapters)},
        log=root / "playwright-cli.log",
    )
    require(playwright.returncode == 0, "pinned-playwright-install-deps-failed")
    first = install_report(root, "playwright")
    (root / "playwright-finished.ok").touch(exist_ok=False)
    predecessor = inventory()
    require(not set(original) - set(predecessor), "playwright-removed-package")
    require(
        not output(("/usr/bin/dpkg", "--audit"), "post-playwright-dpkg-audit").strip(),
        "unsettled-playwright-install",
    )
    report: dict[str, object] = {
        "profile": profile,
        "playwright": first,
        "update": private_json(root / "native-update-timing.json"),
    }

    if profile == "missing":
        require(
            not any(name in predecessor for name in CONSOLE),
            "playwright-changed-console-baseline",
        )
        before = apt_state()
        plan = native_plan(root, "console", manifest, deny=True)
        store(root / "current-plan.json", plan)
        refusal = execute_install(root, (*INSTALL, *CONSOLE), plan)
        require(
            refusal == 100 and not (root / "current-v3.json").exists(),
            "unexpected-signed-transaction-outcome",
        )
        report["signed_refusal"] = {
            **private_json(root / "current-refused.json"),
            **compare_unchanged(before, apt_state(), CONSOLE),
        }
        for suffix in (
            "current-refused.json",
            "current-plan.json",
            "current-dispatched.ok",
        ):
            (root / suffix).unlink()
        emit("signed-readable-transaction-refused", before_dpkg=True)

    console = native_plan(root, "console", manifest)
    console_packages = record(console["packages"])
    if profile == "hosted":
        require(not console_packages, "hosted-console-incompatible-mutation")
    else:
        require(
            set(CONSOLE) <= console_packages.keys(),
            "missing-profile-not-mutating-both-console-packages",
        )
    store(root / "current-plan.json", console)
    require(
        execute_install(root, (*INSTALL, *CONSOLE), console) == 0,
        "console-install-failed",
    )
    report["console"] = install_report(root, "console")
    final_inventory = inventory()
    require(
        not set(original) - set(final_inventory)
        and set(CONSOLE) <= final_inventory.keys(),
        "final-inventory-incomplete",
    )
    require(
        not output(("/usr/bin/dpkg", "--audit"), "final-dpkg-audit").strip(),
        "unsettled-final-dpkg",
    )
    report["installed_count"] = len(final_inventory)
    report["elapsed_seconds"] = round(monotonic() - started, 3)
    store(root / f"consumer-{profile}.json", report)
    emit(
        "package-work-complete",
        profile=profile,
        elapsed_seconds=report["elapsed_seconds"],
        no_removed_packages=True,
    )
    return 0


def main(arguments: Sequence[str]) -> int:
    os.umask(0o077)
    try:
        if len(arguments) >= 2 and arguments[0] in {"v3", "noop", "apt"}:
            mode, raw_root, *params = arguments
            root = Path(raw_root)
            owned_root(root)
            if mode == "apt":
                return execute_playwright_apt(root, params)
            if mode == "v3":
                verify_v3(root)
            else:
                verify_noop(root)
            return 0
        require(len(arguments) == 4, "consumer-arguments")
        raw_root, node, cli, profile = arguments
        root = Path(raw_root)
        owned_root(root)
        return package_work(root, node, cli, profile)
    except Refuse as exc:
        emit("consumer-refusal", reason=str(exc))
        return 19
    except (OSError, ValueError, KeyError, HeaderError, StopIteration):
        emit("consumer-refusal", reason="owned-input-or-native-protocol-failure")
        return 19


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
