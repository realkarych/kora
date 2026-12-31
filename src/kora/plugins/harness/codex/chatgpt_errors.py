from enum import StrEnum


class ChatGPTFailure(StrEnum):
    AUTH = "chatgpt_login_required"
    CONFIG = "chatgpt_config_refused"
    THREAD = "chatgpt_thread_refused"
    TOOLS = "chatgpt_tools_refused"


class ChatGPTRefused(Exception):
    def __init__(self, reason: ChatGPTFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)
