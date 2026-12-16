from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from secrets import token_hex

from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.models.console import LoginTarget
from kora.protocols.time import Clock

CAPACITY = 128
LINK_LIFETIME = timedelta(seconds=60)
SESSION_LIFETIME = timedelta(hours=8)
TEAM_SESSION_LIFETIME = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Credential:
    digest: str = field(repr=False)
    token_id: str
    owner: str


@dataclass(frozen=True, slots=True)
class BrowserIdentity:
    owner: str
    token_id: str


@dataclass(frozen=True, slots=True)
class LoginLink:
    credential: Credential
    selection: LoginTarget
    expires: datetime


@dataclass(frozen=True, slots=True)
class ConsoleSession:
    credential: Credential | BrowserIdentity
    csrf: str = field(repr=False)
    expires: datetime
    page_tag: str = field(default_factory=lambda: token_hex(16), repr=False)


class ConsoleSessions:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.links: dict[str, LoginLink] = {}
        self.reserved: set[str] = set()
        self.sessions: dict[str, ConsoleSession] = {}
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.links.clear()
        self.reserved.clear()
        self.sessions.clear()

    def issue(self, selection: LoginTarget, credential: Credential) -> str | None:
        now = self.clock.now()
        self.links = {
            key: value for key, value in self.links.items() if value.expires > now
        }
        if self.closed or len(self.links) + len(self.reserved) >= CAPACITY:
            return None
        code = token_hex(32)
        if code in self.links or code in self.reserved:
            raise RuntimeError("A login code collision occurred.")
        self.links[code] = LoginLink(credential, selection, now + LINK_LIFETIME)
        return code

    @contextmanager
    def reserve(self, code: str) -> Generator[LoginLink | None]:
        link = self.links.pop(code, None)
        if link is None or link.expires <= self.clock.now():
            yield None
            return
        self.reserved.add(code)
        try:
            yield link
        finally:
            self.reserved.discard(code)

    def start(
        self, link: LoginLink, now: datetime, *, team: bool = False
    ) -> tuple[str, ConsoleSession] | None:
        if now >= link.expires:
            return None
        lifetime = TEAM_SESSION_LIFETIME if team else SESSION_LIFETIME
        return self._start(link.credential, now, lifetime)

    def start_team(self, owner: str) -> tuple[str, ConsoleSession] | None:
        if type(owner) is not str or not is_identifier(owner):
            return None
        identity = BrowserIdentity(owner, IdentifierGenerator(self.clock.now).new())
        return self._start(identity, self.clock.now(), TEAM_SESSION_LIFETIME)

    def _start(
        self,
        credential: Credential | BrowserIdentity,
        now: datetime,
        lifetime: timedelta,
    ) -> tuple[str, ConsoleSession] | None:
        self.sessions = {
            key: value for key, value in self.sessions.items() if value.expires > now
        }
        if self.closed or len(self.sessions) >= CAPACITY:
            return None
        key = token_hex(32)
        if key in self.sessions:
            raise RuntimeError("A browser session collision occurred.")
        session = ConsoleSession(credential, token_hex(32), now + lifetime)
        self.sessions[key] = session
        return key, session

    def current(self, key: str | None) -> ConsoleSession | None:
        if key is None or (session := self.sessions.get(key)) is None:
            return None
        if session.expires <= self.clock.now():
            del self.sessions[key]
            return None
        return session
