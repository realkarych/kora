from enum import Enum
from typing import Final, Literal

from kora.ir.agent_workspace import HarnessOptions

LOW: Final[Literal["low"]] = "low"
MEDIUM: Final[Literal["medium"]] = "medium"
HIGH: Final[Literal["high"]] = "high"
XHIGH: Final[Literal["xhigh"]] = "xhigh"
GPT_6_SOL: Final = "gpt-6-sol"
GPT_5_4: Final = "gpt-5.4"
CLAUDE_SONNET_5_5: Final = "claude-sonnet-5-5"


class Codex(HarnessOptions):
    """Use Codex with optional settings for this agent."""


class Claude(HarnessOptions):
    """Use Claude Code with optional settings for this agent."""


class Pi(HarnessOptions):
    """Use Pi with optional settings for this agent."""


class Harness(Enum):
    """Agent runner. Match CODEX, PI or CLAUDE to the personal service.

    Use CLAUDE for a Git approval graph. The harness is pinned at deployment.
    """

    CODEX = "codex"
    PI = "pi"
    CLAUDE = "claude"


__all__ = [
    "CLAUDE_SONNET_5_5",
    "GPT_5_4",
    "GPT_6_SOL",
    "HIGH",
    "LOW",
    "MEDIUM",
    "XHIGH",
    "Claude",
    "Codex",
    "Harness",
    "Pi",
]
