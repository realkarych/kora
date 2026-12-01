import asyncio
import os
import re
import select
import sys
import time
from pathlib import Path

CLEAN_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
}


async def main(arguments: list[str]) -> int:
    if os.geteuid() != 0 or len(arguments) != 3:
        return 78
    cutoff, mode, raw_root = arguments
    if not cutoff.isdecimal() or mode not in {"prepare", "consume", "cleanup"}:
        return 78
    if (
        re.fullmatch(r"/var/lib/kora-console-qualification\.[A-Za-z0-9]{8}", raw_root)
        is None
    ):
        return 78
    root = Path(raw_root)
    code = Path(__file__).parent
    if code != root.with_suffix(root.suffix + ".code") or root.resolve() != root:
        return 78
    if mode == "consume" and {
        entry.name for entry in Path("/sys/class/net").iterdir()
    } != {"lo"}:
        return 78
    invocation = os.environ.get("INVOCATION_ID", "")
    cgroup = Path("/proc/self/cgroup").read_text(encoding="ascii")
    if (
        re.fullmatch("[a-f0-9]{32}", invocation) is None
        or re.fullmatch(
            r"0::/system.slice/kora-browser-packages-[a-f0-9]{32}\.service\n", cgroup
        )
        is None
    ):
        return 78
    sys.stdout.buffer.write(f"{invocation}\n".encode("ascii"))
    sys.stdout.buffer.flush()
    remaining = (int(cutoff) - time.monotonic_ns()) / 1_000_000_000
    if remaining <= 0 or not select.select([sys.stdin], [], [], remaining)[0]:
        return 78
    expected = f"{invocation} {cgroup.removeprefix('0::')}".encode("ascii")
    if os.read(sys.stdin.fileno(), 256) != expected or time.monotonic_ns() >= int(
        cutoff
    ):
        return 78
    sys.stdout.buffer.write(b"accepted\n")
    sys.stdout.buffer.flush()
    if mode == "cleanup":
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/rm",
            "-rf",
            "--",
            str(root),
            f"{root}.apt",
            str(code),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=sys.stderr,
            env=CLEAN_ENV,
        )
        return await process.wait()
    suffix = ("hosted",) if mode == "consume" else ()
    command = (
        "/usr/bin/python3",
        "-I",
        str(code / f"{mode}.py"),
        str(root),
        str(code / "node"),
        str(code / "node_modules/playwright/cli.js"),
        *suffix,
    )
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL, stdout=sys.stderr, env=CLEAN_ENV
    )
    return await process.wait()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
