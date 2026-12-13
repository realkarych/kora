from hashlib import sha256
from typing import Final

from kora.protocols.first_agent import FirstAgentMismatch

SCRIPT_SIZE: Final = 1150
SCRIPT_SHA256: Final = (
    "1e96d7a7b8bcae47d7a71ad01a67668f5d5e6d66653d68feebfa96529e9ed280"
)


def check_first_agent_script(script: bytes) -> None:
    if len(script) != SCRIPT_SIZE or sha256(script).hexdigest() != SCRIPT_SHA256:
        raise FirstAgentMismatch()
