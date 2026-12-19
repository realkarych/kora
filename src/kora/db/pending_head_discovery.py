from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import approval_request, node_instance, run, wait


@dataclass(frozen=True, slots=True)
class PendingHeadCandidate:
    namespace_id: str
    approval_id: str
    wait_id: str
    run_id: str


@dataclass(frozen=True, slots=True)
class PendingHeadPage:
    candidates: tuple[PendingHeadCandidate, ...]
    cursor: str | None
    ceiling: str | None
    wrapped: bool


class PendingHeadSweep:
    """Keyset-paginated read sweep over open commit-bound approval waits."""

    def __init__(self, page_size: int = 100) -> None:
        if type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("a pending_head discovery page holds 1 to 100 rows")
        self.page_size = page_size
        self._cursor: str | None = None
        self._ceiling: str | None = None

    def rewind_to(self, cursor: str | None, ceiling: str | None) -> None:
        """Rewind the sweep cursor so deferred candidates are revisited."""
        self._cursor = cursor
        self._ceiling = ceiling

    async def next_page(self, connection: AsyncConnection) -> PendingHeadPage:
        """Read the next bounded page of pending commit-bound approvals."""
        req, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
        joined = (
            approval_request.join(wait, req.wait_id == timer.id)
            .join(node_instance, req.node_instance_id == node.id)
            .join(run, node.run_id == parent.id)
        )
        filters = (
            req.status == "pending",
            req.bound_commit_sha.is_not(None),
            timer.kind == "approval",
            timer.status == "open",
            node.status == "waiting",
            parent.status == "running",
        )
        base = (
            select(parent.namespace_id, req.id, timer.id, parent.id)
            .select_from(joined)
            .where(*filters)
        )
        wrapped = self._ceiling is None
        ceiling, cursor = self._ceiling, self._cursor
        if wrapped:
            ceiling = await connection.scalar(
                select(req.id)
                .select_from(joined)
                .where(*filters)
                .order_by(req.id.desc())
                .limit(1)
            )
            cursor = None
        rows: tuple[PendingHeadCandidate, ...] = ()
        if ceiling is not None:
            statement = base.where(req.id <= ceiling)
            if cursor is not None:
                statement = statement.where(req.id > cursor)
            with await connection.execute(
                statement.order_by(req.id).limit(self.page_size)
            ) as result:
                rows = tuple(
                    PendingHeadCandidate(
                        str(row[0]), str(row[1]), str(row[2]), str(row[3])
                    )
                    for row in result.all()
                )
        next_cursor = rows[-1].approval_id if rows else cursor
        next_ceiling = ceiling if len(rows) == self.page_size else None
        self._cursor = next_cursor
        self._ceiling = next_ceiling
        return PendingHeadPage(rows, next_cursor, next_ceiling, wrapped)
