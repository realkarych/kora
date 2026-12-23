import signal
import sys
from pathlib import Path

import pytest

from tests.support.ci_progress import progress


def main(arguments: list[str]) -> int:
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if arguments[:1] == ["--ci-progress"]:
        with progress.track(Path(arguments[1])):
            return int(pytest.main(arguments[2:]))
    return int(pytest.main(arguments))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
