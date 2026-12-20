from typing import Literal, TypeAlias

RunStatus: TypeAlias = Literal["pending", "running", "succeeded", "failed", "cancelled"]
