"""The lease table: acquire, renew, release, and the fence writes check.

Expiry is compared against the database clock, so every process agrees on who
holds a session even when their wall clocks do not.
"""

from __future__ import annotations

from psycopg import AsyncConnection, errors

from .db import Database
from .lease import Lease, LeaseBusy, LeaseLost
from .session import UnknownSession

LEASE_COLUMNS = "session_id, holder, epoch, expires_at"


_SELECT_LEASE = f"select {LEASE_COLUMNS} from session_lease where session_id = %s"

_LIVE_SESSION_LEASE = (
    f"select {LEASE_COLUMNS} from session_lease "
    "where session_id = %s and expires_at > now()"
)


_INSERT_LEASE = f"""
insert into session_lease (session_id, holder, epoch, expires_at)
values (%s, %s, 1, now() + make_interval(secs => %s))
returning {LEASE_COLUMNS}
"""

_TAKE_OVER_LEASE = f"""
update session_lease
set holder = %s,
    epoch = epoch + 1,
    expires_at = now() + make_interval(secs => %s),
    updated_at = now()
where session_id = %s
returning {LEASE_COLUMNS}
"""

_EXTEND_LEASE = f"""
update session_lease
set expires_at = now() + make_interval(secs => %s), updated_at = now()
where session_id = %s and holder = %s and epoch = %s and expires_at > now()
returning {LEASE_COLUMNS}
"""

# Releasing expires the row instead of deleting it: the epoch must keep
# climbing across releases, or a holder that lost its lease could come back
# with an epoch the next holder also gets.
_RELEASE_LEASE = """
update session_lease set expires_at = now(), updated_at = now()
where session_id = %s and holder = %s and epoch = %s
"""

_LIVE_LEASE = """
select 1 from session_lease
where session_id = %s and holder = %s and epoch = %s and expires_at > now()
"""

_LOCK_SESSION = "select 1 from session where id = %s for update"


async def lock_session(conn: AsyncConnection, session_id: str) -> None:
    """Take the session row before the lease row, in the order writes use."""
    cursor = await conn.execute(_LOCK_SESSION, (session_id,))
    if await cursor.fetchone() is None:
        raise UnknownSession(f"no session with id {session_id}")


async def select_lease(conn: AsyncConnection, session_id: str) -> Lease | None:
    cursor = await conn.execute(_SELECT_LEASE, (session_id,))
    row = await cursor.fetchone()
    return _to_lease(row) if row is not None else None


async def insert_lease(
    conn: AsyncConnection, session_id: str, *, holder: str, ttl_s: float
) -> Lease:
    cursor = await conn.execute(_INSERT_LEASE, (session_id, holder, ttl_s))
    row = await cursor.fetchone()
    if row is None:
        raise LeaseLost(f"session {session_id} refused a lease insert")
    return _to_lease(row)


async def take_over_lease(
    conn: AsyncConnection, session_id: str, *, holder: str, ttl_s: float
) -> Lease:
    cursor = await conn.execute(_TAKE_OVER_LEASE, (holder, ttl_s, session_id))
    row = await cursor.fetchone()
    if row is None:
        raise LeaseBusy(f"session {session_id} was taken while acquiring it")
    return _to_lease(row)


async def extend_lease(
    conn: AsyncConnection, lease: Lease, *, ttl_s: float
) -> Lease | None:
    cursor = await conn.execute(
        _EXTEND_LEASE, (ttl_s, lease.session_id, lease.holder, lease.epoch)
    )
    row = await cursor.fetchone()
    return _to_lease(row) if row is not None else None


async def release_lease(conn: AsyncConnection, lease: Lease) -> None:
    await conn.execute(_RELEASE_LEASE, (lease.session_id, lease.holder, lease.epoch))


async def lease_is_live(conn: AsyncConnection, lease: Lease) -> bool:
    cursor = await conn.execute(
        _LIVE_LEASE, (lease.session_id, lease.holder, lease.epoch)
    )
    return await cursor.fetchone() is not None


async def require_lease(conn: AsyncConnection, lease: Lease) -> None:
    """Hold the lease row while the caller's transaction writes.

    The share lock makes an acquire wait until this write commits, so the epoch
    cannot turn over between the check and the rows it guards.
    """
    cursor = await conn.execute(
        _LIVE_LEASE + " for share", (lease.session_id, lease.holder, lease.epoch)
    )
    if await cursor.fetchone() is None:
        raise LeaseLost(
            f"lease {lease.epoch} on session {lease.session_id} is no longer live; "
            "the write was refused"
        )


def _to_lease(row: dict[str, object]) -> Lease:
    return Lease(
        session_id=row["session_id"],  # type: ignore[arg-type]
        holder=row["holder"],  # type: ignore[arg-type]
        epoch=row["epoch"],  # type: ignore[arg-type]
        expires_at=row["expires_at"],  # type: ignore[arg-type]
    )


class PostgresLeaseStore:
    """Leases kept in Postgres; the database clock decides expiry."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def acquire(self, session_id: str, *, holder: str, ttl_s: float) -> Lease:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        try:
            async with self._db.transaction() as tx:
                await lock_session(tx, session_id)
                current = await select_lease(tx, session_id)
                if current is None:
                    return await insert_lease(
                        tx, session_id, holder=holder, ttl_s=ttl_s
                    )
                if await lease_is_live(tx, current):
                    raise LeaseBusy(
                        f"session {session_id} is held by {current.holder} "
                        f"until {current.expires_at.isoformat()}"
                    )
                return await take_over_lease(tx, session_id, holder=holder, ttl_s=ttl_s)
        except errors.ForeignKeyViolation as exc:
            raise UnknownSession(f"no session with id {session_id}") from exc

    async def renew(self, lease: Lease, *, ttl_s: float) -> Lease:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        async with self._db.transaction() as tx:
            renewed = await extend_lease(tx, lease, ttl_s=ttl_s)
        if renewed is None:
            raise LeaseLost(
                f"lease {lease.epoch} on session {lease.session_id} cannot be renewed"
            )
        return renewed

    async def release(self, lease: Lease) -> None:
        async with self._db.transaction() as tx:
            await release_lease(tx, lease)

    async def holds(self, lease: Lease) -> bool:
        async with self._db.transaction(readonly=True) as tx:
            return await lease_is_live(tx, lease)

    async def live(self, session_id: str) -> Lease | None:
        async with self._db.transaction(readonly=True) as tx:
            cursor = await tx.execute(_LIVE_SESSION_LEASE, (session_id,))
            row = await cursor.fetchone()
            return _to_lease(row) if row is not None else None


__all__ = [
    "PostgresLeaseStore",
    "extend_lease",
    "insert_lease",
    "lease_is_live",
    "lock_session",
    "release_lease",
    "require_lease",
    "select_lease",
    "take_over_lease",
]
