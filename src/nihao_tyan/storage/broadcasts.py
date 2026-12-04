"""PostgreSQL persistence for broadcast progress and recovery."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from nihao_tyan.storage.database import get_database_engine
from nihao_tyan.storage.models import BroadcastRecord
from nihao_tyan.storage.tables import broadcast_deliveries, broadcasts

BROADCAST_COLUMNS = (
    broadcasts.c.id,
    broadcasts.c.admin_id,
    broadcasts.c.kind,
    broadcasts.c.audience,
    broadcasts.c.text,
    broadcasts.c.button_text,
    broadcasts.c.button_url,
    broadcasts.c.status,
    broadcasts.c.total_recipients,
    broadcasts.c.sent_count,
    broadcasts.c.unavailable_count,
    broadcasts.c.failed_count,
    broadcasts.c.created_at,
    broadcasts.c.updated_at,
    broadcasts.c.finished_at,
)


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _record(row) -> BroadcastRecord | None:
    if row is None:
        return None
    values = tuple(row)
    return BroadcastRecord(
        id=int(values[0]),
        admin_id=int(values[1]),
        kind=values[2],
        audience=values[3],
        text=values[4],
        button_text=values[5],
        button_url=values[6],
        status=values[7],
        total_recipients=int(values[8]),
        sent_count=int(values[9]),
        unavailable_count=int(values[10]),
        failed_count=int(values[11]),
        created_at=_timestamp(values[12]) or "",
        updated_at=_timestamp(values[13]) or "",
        finished_at=_timestamp(values[14]),
    )


async def create_broadcast(
    admin_id: int,
    kind: str,
    audience: str,
    text: str,
    recipient_ids: Sequence[int],
    *,
    button_text: str | None = None,
    button_url: str | None = None,
) -> int:
    unique_ids = sorted({int(user_id) for user_id in recipient_ids})
    now = datetime.now(UTC)
    async with get_database_engine().begin() as connection:
        broadcast_id = int(
            await connection.scalar(
                broadcasts.insert()
                .values(
                    admin_id=admin_id,
                    kind=kind,
                    audience=audience,
                    text=text,
                    button_text=button_text,
                    button_url=button_url,
                    status="running",
                    total_recipients=len(unique_ids),
                    created_at=now,
                    updated_at=now,
                )
                .returning(broadcasts.c.id)
            )
        )
        for offset in range(0, len(unique_ids), 500):
            chunk = [
                {"broadcast_id": broadcast_id, "user_id": user_id, "status": "pending", "updated_at": now}
                for user_id in unique_ids[offset : offset + 500]
            ]
            await connection.execute(insert(broadcast_deliveries).values(chunk).on_conflict_do_nothing())
    return broadcast_id


async def get_pending_broadcast_recipients(broadcast_id: int, after_id: int = 0, limit: int = 200) -> list[int]:
    async with get_database_engine().connect() as connection:
        rows = (
            await connection.execute(
                select(broadcast_deliveries.c.user_id)
                .where(
                    (broadcast_deliveries.c.broadcast_id == broadcast_id)
                    & (broadcast_deliveries.c.status == "pending")
                    & (broadcast_deliveries.c.user_id > after_id)
                )
                .order_by(broadcast_deliveries.c.user_id)
                .limit(limit)
            )
        ).scalars().all()
    return [int(user_id) for user_id in rows]


async def record_broadcast_delivery(
    broadcast_id: int,
    user_id: int,
    outcome: Literal["sent", "unavailable", "failed"],
) -> None:
    counter_column = {
        "sent": broadcasts.c.sent_count,
        "unavailable": broadcasts.c.unavailable_count,
        "failed": broadcasts.c.failed_count,
    }[outcome]
    now = datetime.now(UTC)
    async with get_database_engine().begin() as connection:
        updated = await connection.execute(
            update(broadcast_deliveries)
            .where(
                (broadcast_deliveries.c.broadcast_id == broadcast_id)
                & (broadcast_deliveries.c.user_id == user_id)
                & (broadcast_deliveries.c.status == "pending")
            )
            .values(status=outcome, updated_at=now)
        )
        if updated.rowcount:
            await connection.execute(
                update(broadcasts)
                .where(broadcasts.c.id == broadcast_id)
                .values({counter_column.name: counter_column + 1, "updated_at": now})
            )


async def set_broadcast_status(
    broadcast_id: int,
    status: Literal["running", "completed", "interrupted", "failed"],
) -> None:
    now = datetime.now(UTC)
    values: dict[str, object] = {"status": status, "updated_at": now}
    if status == "completed":
        values["finished_at"] = now
    async with get_database_engine().begin() as connection:
        await connection.execute(update(broadcasts).where(broadcasts.c.id == broadcast_id).values(**values))


async def mark_running_broadcasts_interrupted() -> int:
    now = datetime.now(UTC)
    async with get_database_engine().begin() as connection:
        result = await connection.execute(
            update(broadcasts)
            .where(broadcasts.c.status == "running")
            .values(status="interrupted", updated_at=now)
        )
    return int(result.rowcount or 0)


async def get_broadcast(broadcast_id: int) -> BroadcastRecord | None:
    async with get_database_engine().connect() as connection:
        row = (await connection.execute(select(*BROADCAST_COLUMNS).where(broadcasts.c.id == broadcast_id))).one_or_none()
    return _record(row)


async def get_interrupted_broadcasts(limit: int = 10) -> list[BroadcastRecord]:
    remaining = broadcasts.c.total_recipients - broadcasts.c.sent_count - broadcasts.c.unavailable_count - broadcasts.c.failed_count
    async with get_database_engine().connect() as connection:
        rows = (
            await connection.execute(
                select(*BROADCAST_COLUMNS)
                .where(broadcasts.c.status.in_(("interrupted", "failed")) & (remaining > 0))
                .order_by(broadcasts.c.id.desc())
                .limit(max(limit, 1))
            )
        ).all()
    return [record for row in rows if (record := _record(row)) is not None]
