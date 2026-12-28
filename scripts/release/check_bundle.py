import json
import platform
import sys
import threading
from pathlib import Path

from kora.cli.demo import SOURCE
from kora.ir.json import parse_json_object
from kora.protocols.time import SystemClock
from kora.sqlite import _native
from kora.standalone._agent_files import FileComparison
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_installation import (
    prepare_personal_files,
    selected_runtime,
)


def main(bundle: Path, example: Path) -> None:
    runtime = bundle / "runtime"
    if Path(sys.prefix) != runtime or not Path(_native.__file__).is_relative_to(
        runtime
    ):
        raise RuntimeError("Package uses an external runtime.")
    compiled = parse_json_object(json.loads(example.read_bytes()))
    if not _native.sqlite_version or not compiled["graph"]:
        raise RuntimeError("Missing SQLite or example.")
    if (
        not SOURCE.is_relative_to(runtime)
        or SOURCE.read_bytes() != Path("examples/feedback/graph.py").read_bytes()
    ):
        raise RuntimeError("Missing or outdated bundled demo.")
    InstalledConsole.load(None)
    if sys.platform == "darwin" and platform.machine() == "arm64":
        files = prepare_personal_files(runtime, *selected_runtime())
        clock = SystemClock()
        check = FileComparison(
            clock, clock.monotonic_ns() + 10_000_000_000, threading.Event()
        )
        check.compare(files)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
