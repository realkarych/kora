import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from enum import IntEnum
from functools import cache
from itertools import islice
from pathlib import Path
from sqlite3 import SQLITE_BUSY as SQLITE_BUSY
from sqlite3 import SQLITE_LOCKED as SQLITE_LOCKED
from sqlite3 import Error as Error
from sqlite3 import NotSupportedError, OperationalError, ProgrammingError
from threading import Lock
from typing import Literal, TypeAlias
from weakref import WeakSet

Parameters: TypeAlias = Sequence[object] | Mapping[str, object]
Row: TypeAlias = tuple[object, ...]
Admission: TypeAlias = Callable[[int, int], bool]
Authorizer: TypeAlias = Callable[
    [int, str | None, str | None, str | None, str | None], int
]
RetiredAction: TypeAlias = Callable[[], None]


class OrdinaryUpgradeAdmission(IntEnum):
    REFUSED = 0
    WRITER = 1
    CURRENT = 2


class IsolatedMarker(IntEnum):
    METADATA = 1
    JOURNAL = 2
    JOURNAL_REOPEN = 3
    METADATA_REOPEN = 4
    METADATA_READ = 5


@cache
def driver_version() -> str:
    try:
        from kora.sqlite import _native
    except ImportError as error:
        raise OperationalError("The installed SQLite driver is unavailable.") from error
    return _native.sqlite_version


class Connection:
    def __init__(self, retire: Callable[["Connection"], None] | None = None) -> None:
        driver_version()
        from kora.sqlite import _native

        self.native = _native
        self.handle: object = _native.allocate()
        self.cursors: WeakSet[Cursor] = WeakSet()
        self.isolation_level: str | None = None
        self._retire = retire
        self._opened = False
        self._migrating = False

    def open(
        self,
        path: Path,
        readonly: bool,
        timeout_ms: int,
        admit: Admission,
        *,
        journal: Callable[[int], bool] | None = None,
        directory: int = -1,
        prepare: bool = False,
        pool: int = 0,
        reuse_only: bool = False,
        custody: bool = False,
        authority_journal: bool = False,
        _marker: IsolatedMarker | None = None,
        snapshot: Literal["immutable", "live", "exclusive"] | None = None,
    ) -> None:
        selected = str(path)
        uri = snapshot in ("immutable", "live")
        if uri:
            options = "immutable=1" if snapshot == "immutable" else "readonly_shm=1"
            selected = f"{path.as_uri()}?mode=ro&{options}"
        self.native.open(
            self.handle,
            selected,
            readonly,
            timeout_ms,
            admit,
            journal,
            directory,
            prepare,
            pool,
            reuse_only,
            custody,
            authority_journal,
            0 if _marker is None else int(_marker),
            uri,
            snapshot == "exclusive",
        )
        self._opened = True

    def begin_ordinary_upgrade(
        self, full: bool, fullfsync: bool, preview: bool, fresh: bool
    ) -> OrdinaryUpgradeAdmission:
        return OrdinaryUpgradeAdmission(
            self.native.begin_ordinary_upgrade(
                self.handle, full, fullfsync, preview, fresh
            )
        )

    def commit_isolated_marker(self) -> None:
        self.native.commit_marker(self.handle)

    def begin_isolated_migration(self, observer: Callable[[int, int], bool]) -> None:
        self.native.begin_migration(self.handle, observer)
        self._migrating = True

    def begin_isolated_frontier(self, observer: Callable[[int, int], bool]) -> None:
        self.native.begin_migration(self.handle, observer)

    def commit_isolated_frontier(self) -> None:
        self.native.commit_migration(self.handle)

    @property
    def isolated_migration_active(self) -> bool:
        return self._opened and self._migrating and self.in_transaction

    def checkpoint_isolated_migration(self, committed: bool) -> None:
        self.native.checkpoint_migration(self.handle, committed)

    def retire_isolated_migration_names(self) -> bool:
        return self.native.retire_migration_names(self.handle)

    def reused_main(self) -> bool:
        return self.native.reused_main(self.handle)

    def acquired_main(self) -> bool:
        return self.native.acquired_main(self.handle)

    def set_length_limit(self, maximum: int) -> None:
        self.native.set_length_limit(self.handle, maximum)

    def close(self) -> None:
        for cursor in tuple(self.cursors):
            cursor.close()
        try:
            self.native.close(self.handle)
        finally:
            retire, self._retire = self._retire, None
            opened, self._opened = self._opened, False
            try:
                if retire is not None:
                    retire(self)
            finally:
                if opened or (retire is not None and self.reused_main()):
                    NativeRetirement.progress(self)

    def settled(self) -> bool:
        return self.native.settled(self.handle)

    @property
    def in_transaction(self) -> bool:
        return self.native.state(self.handle)[0] == 0

    def cursor(self) -> "Cursor":
        cursor = Cursor(self)
        self.cursors.add(cursor)
        return cursor

    def execute(self, query: str, parameters: Parameters = ()) -> "Cursor":
        return self.cursor().execute(query, parameters)

    def executemany(self, query: str, parameters: Iterable[Parameters]) -> "Cursor":
        return self.cursor().executemany(query, parameters)

    def commit(self) -> None:
        if self._migrating:
            self.native.commit_migration(self.handle)
        elif self.in_transaction:
            self.execute("COMMIT").close()

    def rollback(self) -> None:
        if self.in_transaction:
            self.execute("ROLLBACK").close()

    def interrupt(self) -> None:
        self.native.interrupt(self.handle)

    def set_progress_handler(
        self, handler: Callable[[], int] | None, interval: int
    ) -> None:
        self.native.callback(self.handle, 0, handler, interval)

    def set_trace_callback(self, handler: Callable[[str], object] | None) -> None:
        self.native.callback(self.handle, 1, handler, 0)

    def set_authorizer(self, handler: Authorizer | None) -> None:
        self.native.callback(self.handle, 2, handler, 0)

    def create_function(
        self,
        name: str,
        arguments: int,
        handler: Callable[..., object],
        *,
        deterministic: bool = False,
    ) -> None:
        self.native.function(self.handle, name, arguments, handler, deterministic)

    def blobopen(
        self, table: str, column: str, row: int, *, readonly: bool, name: str
    ) -> "Blob":
        if not readonly or name != "main":
            raise NotSupportedError(
                "Only readonly blobs in the main database are supported."
            )
        return Blob(self, self.native.open_blob(self.handle, table, column, row))


class Blob:
    def __init__(self, connection: Connection, handle: object) -> None:
        self.connection = connection
        self.handle = handle

    def __len__(self) -> int:
        return self.connection.native.blob_length(self.handle)

    def close(self) -> None:
        self.connection.native.close_blob(self.handle)

    def __enter__(self) -> "Blob":
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()


class _RetirementObservation:
    def __init__(self) -> None:
        self.ready: asyncio.Event = asyncio.Event()
        self.failure: Exception | None = None
        self._loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._dispatch: Lock = Lock()
        self._active: bool = True

    def wake(self) -> None:
        with self._dispatch:
            if self._active:
                self._loop.call_soon_threadsafe(self.ready.set)

    def disarm(self) -> None:
        with self._dispatch:
            self._active = False


class NativeRetirement:
    _lock = Lock()
    _pending: dict[Path, dict[Connection, RetiredAction]] = {}
    _after: dict[Path, set[RetiredAction]] = {}
    _draining: set[Path] = set()
    _retry: set[Path] = set()
    _errors: dict[Path, Exception] = {}
    _observations: dict[Path, set[_RetirementObservation]] = {}

    @classmethod
    @contextmanager
    def observe(cls, path: Path) -> Generator[Callable[[], Awaitable[None]]]:
        observation = _RetirementObservation()

        async def settled() -> None:
            while True:
                observation.ready.clear()
                with cls._lock:
                    if path not in cls._pending:
                        cls._result(path, True, observation.failure)
                        return
                await observation.ready.wait()

        with cls._lock:
            observers = cls._observations.setdefault(path, set())
            observers.add(observation)
        try:
            yield settled
        finally:
            observation.disarm()
            with cls._lock:
                observers.remove(observation)
                if not observers:
                    del cls._observations[path]

    @classmethod
    def after(cls, path: Path, release: Callable[[], None]) -> None:
        with cls._lock:
            if path in cls._pending:
                cls._after.setdefault(path, set()).add(release)
                return
        release()

    @classmethod
    def retain(cls, path: Path, connection: Connection, release: RetiredAction) -> None:
        if connection.settled():
            release()
            return
        with cls._lock:
            cls._pending.setdefault(path, {})[connection] = release
            if path in cls._draining:
                cls._retry.add(path)
        cls.drain(path)

    @classmethod
    def progress(cls, released: Connection) -> None:
        with cls._lock:
            pending = tuple(
                (path, tuple(scope)) for path, scope in cls._pending.items()
            )
        for path, scope in pending:
            if any(
                released.native.related(released.handle, held.handle) for held in scope
            ):
                cls.drain(path, report=False)

    @classmethod
    def _release(cls, path: Path, action: RetiredAction) -> None:
        try:
            action()
        except OSError as error:
            with cls._lock:
                cls._errors.setdefault(path, error)

    @classmethod
    def drain(cls, path: Path, *, report: bool = True) -> bool:
        with cls._lock:
            if path in cls._draining:
                if not report:
                    cls._retry.add(path)
                return False
            scope = cls._pending.get(path)
            if scope is None:
                return cls._result(path, report)
            cls._draining.add(path)
            pending = tuple(scope.items())
        owns_drain = True
        observers: tuple[_RetirementObservation, ...] = ()
        try:
            while True:
                for connection, release in pending:
                    if connection.settled():
                        with cls._lock:
                            del scope[connection]
                        cls._release(path, release)
                with cls._lock:
                    if path in cls._retry:
                        cls._retry.remove(path)
                        pending = tuple(scope.items())
                        continue
                    actions = () if scope else cls._after.pop(path, ())
                    if not actions:
                        cls._draining.remove(path)
                        owns_drain = False
                        if scope:
                            return False
                        del cls._pending[path]
                        observers = tuple(cls._observations.get(path, ()))
                        failure = cls._errors.get(path)
                        for observation in observers:
                            if observation.failure is None:
                                observation.failure = failure
                        return cls._result(path, report)
                    pending = ()
                for action in actions:
                    cls._release(path, action)
        finally:
            if owns_drain:
                with cls._lock:
                    cls._draining.remove(path)
            for observation in observers:
                observation.wake()

    @classmethod
    def _result(
        cls, path: Path, report: bool, observed: Exception | None = None
    ) -> bool:
        if observed is not None:
            if cls._errors.get(path) is observed:
                del cls._errors[path]
            raise observed
        if report and (failure := cls._errors.pop(path, None)) is not None:
            raise failure
        return True


class Cursor:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.row_factory: Callable[[Cursor, Row], object] | None = None
        self.arraysize: int = 1
        self.description: (
            tuple[tuple[str, None, None, None, None, None, None], ...] | None
        ) = None
        self.rowcount: int = -1
        self.lastrowid: int | None = None
        self._closed: bool = False
        self._statement: object | None = None
        self._row: Row | None = None

    def execute(self, query: str, parameters: Parameters = ()) -> "Cursor":
        if self._closed:
            raise ProgrammingError("Cannot operate on a closed cursor.")
        self._clear()
        native = self.connection.native
        operation = query.split(None, 1)[0].upper() if query.strip() else ""
        writes = operation in {"INSERT", "UPDATE", "DELETE", "REPLACE"}
        if (
            writes
            and self.connection.isolation_level is not None
            and not self.connection.in_transaction
        ):
            self.connection.execute(f"BEGIN {self.connection.isolation_level}").close()
        statement = native.prepare(self.connection.handle, query, parameters)
        if statement is None:
            self.description = None
            return self
        self._statement = statement
        self._row = native.step(statement)
        columns = native.columns(statement)
        self.description = (
            None
            if columns is None
            else tuple(
                (column, None, None, None, None, None, None) for column in columns
            )
        )
        _, changed, self.lastrowid = native.state(self.connection.handle)
        self.rowcount = changed if writes and self._row is None else -1
        return self

    def executemany(self, query: str, parameters: Iterable[Parameters]) -> "Cursor":
        total = 0
        for item in parameters:
            self.execute(query, item)
            if self.description is not None:
                raise ProgrammingError(
                    "SQLite executemany requires a statement without rows."
                )
            total += self.rowcount
        self.rowcount = total
        return self

    def fetchone(self) -> object:
        if self._closed:
            raise ProgrammingError("Cannot operate on a closed cursor.")
        row = self._row
        if row is None or self._statement is None:
            return None
        self._row = self.connection.native.step(self._statement)
        return row if self.row_factory is None else self.row_factory(self, row)

    def fetchmany(self, size: int | None = None) -> list[object]:
        return list(islice(self, self.arraysize if size is None else size))

    def fetchall(self) -> list[object]:
        return list(self)

    def __iter__(self) -> Iterator[object]:
        while self._row is not None:
            yield self.fetchone()

    def close(self) -> None:
        self._clear()
        self._closed = True

    def _clear(self) -> None:
        if self._statement is not None:
            self.connection.native.finalize(self._statement)
        self._statement = None
        self._row = None
