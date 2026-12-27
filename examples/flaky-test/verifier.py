import json
import os
import re
import signal
import socket
import stat
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal, NamedTuple

from kora.ir.structured_json import StructuredOutputValidationError, decode_json

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check

sys.path.pop(0)

LINE_LIMIT = 512 * 1024
SOURCE_LIMIT = 64 * 1024
REPORT_LIMIT = 2 * 1024
FIELDS = {"version", "nonce", "check_sha256", "original", "proposal"}
USAGE = "Usage: verifier.py --digest | --original | --socket /private/dir/check.sock"


class Verdict(NamedTuple):
    status: Literal["reproduced", "verified", "not_reproduced", "rejected"]
    report: str
    replacement: str | None = None


def check_digest() -> str:
    digest = sha256()
    for path in (Path(__file__), Path(check.__file__)):
        digest.update(path.name.encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def evaluate(original: str, raw: bytes | None) -> Verdict:
    if original != check.ORIGINAL:
        return Verdict(
            "not_reproduced" if raw is None else "rejected",
            "The source differs from the exact checkout fixture. No trials ran.",
        )
    base, reproduced = check.reproduce(check.SCHEDULE)
    if not reproduced:
        return Verdict("not_reproduced", "The pass and failure did not reproduce.")
    observations = ", ".join(
        f"{t.update_at}s {'passed' if t.outcome == 'passed' else 'failed'}"
        for t in base
    )
    baseline = (
        f"test_order_ready_banner on a virtual clock. Original by update time "
        f"({observations}). Reproduced {check.FAILURE}."
    )
    if raw is None:
        return Verdict("reproduced", baseline)
    edit = check.proposal(raw)
    if edit is None:
        return Verdict("rejected", baseline + " Invalid or oversized checkout edit.")
    result = check.verify(check.SCHEDULE, edit)
    trials = " ".join(
        f"Update at {t.update_at}s, read or stop at {t.elapsed}s ({t.outcome})."
        for t in result.trials
    )
    report = (
        f"{baseline} Candidate trials. {trials} "
        f"Missing update produced {result.missing.outcome} "
        f"at {result.missing.elapsed}s. "
        f"Stale banner produced {result.stale.outcome}."
    )
    if result.reasons:
        reasons = ", ".join(reason.replace("_", " ") for reason in result.reasons)
        return Verdict("rejected", f"{report} Rejected for {reasons}.")
    return Verdict("verified", report + " Assertion preserved.", edit.replacement())


Evaluate = Callable[[str, bytes | None], Verdict]


def response(line: bytes, digest: str, assess: Evaluate) -> bytes | None:
    try:
        data = decode_json(line, max_bytes=LINE_LIMIT)
    except StructuredOutputValidationError:
        return None
    if not isinstance(data, dict) or data.keys() != FIELDS:
        return None
    version, nonce = data["version"], data["nonce"]
    requested = data["check_sha256"]
    original, proposal = data["original"], data["proposal"]
    if (
        type(version) is not int
        or version != 1
        or not isinstance(nonce, str)
        or not re.fullmatch("[0-9a-f]{32}", nonce)
        or not isinstance(requested, str)
        or not re.fullmatch("[0-9a-f]{64}", requested)
        or not isinstance(original, str)
        or not isinstance(proposal, str | None)
    ):
        return None
    source = original.encode()
    raw = proposal.encode() if proposal is not None else None
    if requested != digest:
        result = Verdict("rejected", "The requested verifier digest does not match.")
    elif len(source) > SOURCE_LIMIT:
        result = Verdict("rejected", "The original exceeds the size limit.")
    else:
        result = assess(original, raw)
    if len(result.report.encode()) > REPORT_LIMIT or (
        result.replacement is not None
        and len(result.replacement.encode()) > SOURCE_LIMIT
    ):
        return None
    reply = {
        "version": 1,
        "nonce": nonce,
        "check_sha256": digest,
        "original_sha256": sha256(source).hexdigest(),
        "proposal_sha256": sha256(raw).hexdigest() if raw is not None else None,
        "status": result.status,
        "replacement": result.replacement,
        "report": result.report,
    }
    return json.dumps(reply, separators=(",", ":")).encode() + b"\n"


def exchange(peer: socket.socket, digest: str, assess: Evaluate) -> None:
    deadline = monotonic() + 3
    line = bytearray()
    while len(line) < LINE_LIMIT:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        peer.settimeout(remaining)
        chunk = peer.recv(min(65536, LINE_LIMIT - len(line)))
        if not chunk or b"\r" in chunk:
            return
        line.extend(chunk)
        if b"\n" in chunk:
            if chunk.find(b"\n") != len(chunk) - 1:
                return
            reply = response(bytes(line[:-1]), digest, assess)
            if reply is not None:
                peer.sendall(reply)
            return


def private_directory() -> bool:
    info = os.stat(".")
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700


def serve(path: Path, digest: str, assess: Evaluate) -> None:
    if not path.is_absolute() or not path.name:
        raise SystemExit(USAGE)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchdir(directory)
    finally:
        os.close(directory)
    if not private_directory():
        raise SystemExit("Use an owned private directory with mode 0700.")
    endpoint = Path(path.name)
    os.umask(0o177)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(endpoint))
        bound = endpoint.lstat()
        try:
            if not stat.S_ISSOCK(bound.st_mode) or stat.S_IMODE(bound.st_mode) != 0o600:
                raise SystemExit("Expected a private socket with mode 0600.")
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            listener.listen(4)
            sys.stdout.write("ready\n")
            sys.stdout.flush()
            while True:
                peer, _ = listener.accept()
                with peer:
                    if not private_directory():
                        raise SystemExit("The socket directory is no longer private.")
                    try:
                        exchange(peer, digest, assess)
                    except OSError:
                        continue
        finally:
            try:
                if os.path.samestat(bound, endpoint.lstat()):
                    endpoint.unlink()
            except FileNotFoundError:
                pass


def main(args: list[str], original: str, digest: str, assess: Evaluate) -> None:
    if args == ["--original"]:
        sys.stdout.buffer.write(original.encode())
    elif args == ["--digest"]:
        sys.stdout.write(digest + "\n")
    elif len(args) == 2 and args[0] == "--socket":
        serve(Path(args[1]), digest, assess)
    else:
        raise SystemExit(USAGE)


if __name__ == "__main__":
    try:
        main(sys.argv[1:], check.ORIGINAL, check_digest(), evaluate)
    except KeyboardInterrupt:
        sys.exit(0)
    except OSError:
        raise SystemExit("Cannot operate the private checkout verifier.") from None
