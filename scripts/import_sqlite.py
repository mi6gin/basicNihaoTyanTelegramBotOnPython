"""One-time import of the bot's legacy SQLite databases into PostgreSQL."""

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from nihao_tyan.storage.database import APPEALS_DATABASE, USERS_DATABASE, create_database_engine
from nihao_tyan.storage.tables import appeal_messages, appeals, bot_chats, data_imports, fsm_states, users

LEGACY_IMPORT_NAME = "legacy-sqlite-v1"
USERS_IMPORT_NAME = "legacy-sqlite-users-v1"
APPEALS_IMPORT_NAME = "legacy-sqlite-appeals-v1"
PLACEHOLDER_PREFIX = "legacy-sqlite-placeholder-user:"


class SQLiteImportConflictError(RuntimeError):
    """Raised when legacy SQLite IDs conflict with existing PostgreSQL records."""


def _rows(path: Path, table: str) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        return [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')] if exists else []


def _datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result


async def import_sqlite(
    *,
    database_url: str | None = None,
    users_db: Path | None = None,
    appeals_db: Path | None = None,
    recover: Literal["users", "appeals"] | None = None,
) -> bool:
    if recover not in {None, "users", "appeals"}:
        raise ValueError(f"Unsupported recovery source: {recover}")

    users_path = users_db if users_db is not None else USERS_DATABASE
    appeals_path = appeals_db if appeals_db is not None else APPEALS_DATABASE
    if recover == "users" and not users_path.is_file():
        print("SQLite users recovery skipped: users.db not found")
        return False
    if recover == "appeals" and not appeals_path.is_file():
        print("SQLite appeals recovery skipped: appeals.db not found")
        return False
    if not users_path.is_file() and not appeals_path.is_file():
        print("SQLite import skipped: no legacy databases found")
        return False

    if database_url is None:
        from nihao_tyan.config import settings

        database_url = settings.database_url

    engine = create_database_engine(database_url)
    try:
        async with engine.begin() as connection:
            completed = set(
                (
                    await connection.execute(
                        select(data_imports.c.name).where(
                            data_imports.c.name.in_((LEGACY_IMPORT_NAME, USERS_IMPORT_NAME, APPEALS_IMPORT_NAME))
                        )
                    )
                ).scalars().all()
            )
            if recover is None and LEGACY_IMPORT_NAME in completed:
                print("SQLite import already completed")
                return False

            should_import_users = (
                recover in {None, "users"}
                and users_path.is_file()
                and USERS_IMPORT_NAME not in completed
            )
            should_import_appeals = (
                recover in {None, "appeals"}
                and appeals_path.is_file()
                and APPEALS_IMPORT_NAME not in completed
            )
            if not should_import_users and not should_import_appeals:
                print("SQLite import already completed for available files")
                return False

            if should_import_users:
                placeholder_names = set(
                    (
                        await connection.execute(
                            select(data_imports.c.name).where(data_imports.c.name.like(f"{PLACEHOLDER_PREFIX}%"))
                        )
                    ).scalars().all()
                )
                placeholder_ids = {
                    int(name.removeprefix(PLACEHOLDER_PREFIX))
                    for name in placeholder_names
                    if name.removeprefix(PLACEHOLDER_PREFIX).isdigit()
                }
                resolved_placeholder_names: list[str] = []

                for row in _rows(users_path, "users"):
                    telegram_id = int(row["telegram_id"])
                    registered = _datetime(row.get("registered_at")) or datetime.now(UTC)
                    last_seen = _datetime(row.get("last_seen_at")) or registered
                    username = row.get("username")
                    first_name = row.get("first_name") or "Unknown"
                    last_name = row.get("last_name")
                    language = row.get("language") if row.get("language") in {"ru", "en"} else "ru"
                    has_private = bool(row.get("has_private_chat", False))

                    if telegram_id in placeholder_ids:
                        await connection.execute(
                            update(users)
                            .where(
                                (users.c.telegram_id == telegram_id)
                                & (users.c.first_name == "Unknown")
                                & users.c.username.is_(None)
                                & users.c.last_name.is_(None)
                            )
                            .values(
                                username=username,
                                first_name=first_name,
                                last_name=last_name,
                                language=language,
                                has_private_chat=True if has_private else users.c.has_private_chat,
                                registered_at=func.least(users.c.registered_at, registered),
                                last_seen_at=func.greatest(users.c.last_seen_at, last_seen),
                            )
                        )
                        resolved_placeholder_names.append(f"{PLACEHOLDER_PREFIX}{telegram_id}")
                    else:
                        statement = insert(users).values(
                            telegram_id=telegram_id,
                            username=username,
                            first_name=first_name,
                            last_name=last_name,
                            language=language,
                            has_private_chat=has_private,
                            registered_at=registered,
                            last_seen_at=last_seen,
                        ).on_conflict_do_nothing()
                        await connection.execute(statement)

                if resolved_placeholder_names:
                    await connection.execute(
                        delete(data_imports).where(data_imports.c.name.in_(resolved_placeholder_names))
                    )

                for row in _rows(users_path, "bot_chats"):
                    first_seen = _datetime(row.get("first_seen_at")) or datetime.now(UTC)
                    await connection.execute(
                        insert(bot_chats)
                        .values(
                            chat_id=int(row["chat_id"]),
                            chat_type=row.get("chat_type") or "group",
                            title=row.get("title"),
                            username=row.get("username"),
                            bot_status=row.get("bot_status") or "active",
                            first_seen_at=first_seen,
                            last_seen_at=_datetime(row.get("last_seen_at")) or first_seen,
                        )
                        .on_conflict_do_nothing()
                    )

                for row in _rows(users_path, "fsm_states"):
                    raw_data = row.get("data") or "{}"
                    await connection.execute(
                        insert(fsm_states)
                        .values(
                            bot_id=int(row["bot_id"]),
                            chat_id=int(row["chat_id"]),
                            user_id=int(row["user_id"]),
                            thread_id=int(row.get("thread_id") or 0),
                            business_connection_id=row.get("business_connection_id") or "",
                            destiny=row.get("destiny") or "default",
                            state=row.get("state"),
                            data=json.loads(raw_data) if isinstance(raw_data, str) else raw_data,
                        )
                        .on_conflict_do_nothing()
                    )

                await connection.execute(insert(data_imports).values(name=USERS_IMPORT_NAME))

            if should_import_appeals:
                appeal_rows = _rows(appeals_path, "appeals")
                message_rows = _rows(appeals_path, "appeal_messages")

                incoming_appeal_ids = {int(row["id"]) for row in appeal_rows}
                incoming_message_ids = {int(row["id"]) for row in message_rows}

                if incoming_appeal_ids:
                    conflicting_appeals = sorted(
                        (
                            await connection.execute(
                                select(appeals.c.id).where(appeals.c.id.in_(incoming_appeal_ids))
                            )
                        ).scalars().all()
                    )
                    if conflicting_appeals:
                        sample = ", ".join(str(item) for item in conflicting_appeals[:10])
                        raise SQLiteImportConflictError(
                            f"Cannot import appeals.db: appeal IDs already exist in PostgreSQL ({sample}). "
                            "Import aborted and rolled back to prevent mixing conversations."
                        )

                if incoming_message_ids:
                    conflicting_messages = sorted(
                        (
                            await connection.execute(
                                select(appeal_messages.c.id).where(appeal_messages.c.id.in_(incoming_message_ids))
                            )
                        ).scalars().all()
                    )
                    if conflicting_messages:
                        sample = ", ".join(str(item) for item in conflicting_messages[:10])
                        raise SQLiteImportConflictError(
                            f"Cannot import appeals.db: appeal_message IDs already exist in PostgreSQL ({sample}). "
                            "Import aborted and rolled back to prevent mixing conversations."
                        )

                dangling_appeal_ids = sorted(
                    {int(row["appeal_id"]) for row in message_rows} - incoming_appeal_ids
                )
                if dangling_appeal_ids:
                    sample = ", ".join(str(item) for item in dangling_appeal_ids[:10])
                    raise SQLiteImportConflictError(
                        f"Cannot import appeals.db: appeal_messages reference missing appeal IDs ({sample}). "
                        "Import aborted and rolled back."
                    )

                appeal_user_ids: set[int] = set()
                for row in appeal_rows:
                    user_id = int(row["user_id"])
                    appeal_user_ids.add(user_id)
                    created = _datetime(row.get("created_at")) or datetime.now(UTC)
                    inserted_id = await connection.scalar(
                        insert(users)
                        .values(
                            telegram_id=user_id,
                            username=None,
                            first_name="Unknown",
                            last_name=None,
                            language="ru",
                            has_private_chat=True,
                            registered_at=created,
                            last_seen_at=created,
                        )
                        .on_conflict_do_nothing()
                        .returning(users.c.telegram_id)
                    )
                    if inserted_id is not None:
                        await connection.execute(
                            insert(data_imports)
                            .values(name=f"{PLACEHOLDER_PREFIX}{user_id}")
                            .on_conflict_do_nothing()
                        )

                if appeal_user_ids:
                    await connection.execute(
                        update(users).where(users.c.telegram_id.in_(appeal_user_ids)).values(has_private_chat=True)
                    )

                for row in appeal_rows:
                    created = _datetime(row.get("created_at")) or datetime.now(UTC)
                    workflow = row.get("workflow_status") or ("closed" if row.get("status") else "new")
                    await connection.execute(
                        insert(appeals).values(
                            id=int(row["id"]),
                            user_id=int(row["user_id"]),
                            text=row.get("text") or "",
                            status=bool(row.get("status")),
                            answer=row.get("answer"),
                            created_at=created,
                            answered_at=_datetime(row.get("answered_at")),
                            workflow_status=workflow,
                            updated_at=_datetime(row.get("updated_at")) or created,
                            closed_at=_datetime(row.get("closed_at")),
                            category=row.get("category") if row.get("category") in {
                                "technical", "account", "question", "suggestion", "other"
                            } else "other",
                        )
                    )

                for row in message_rows:
                    await connection.execute(
                        insert(appeal_messages).values(
                            id=int(row["id"]),
                            appeal_id=int(row["appeal_id"]),
                            sender_id=int(row["sender_id"]),
                            sender_role=row.get("sender_role") or "user",
                            text=row.get("text") or "",
                            created_at=_datetime(row.get("created_at")) or datetime.now(UTC),
                            content_type=row.get("content_type") or "text",
                            file_id=row.get("file_id"),
                            file_name=row.get("file_name"),
                        )
                    )

                await connection.execute(
                    text(
                        "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), "
                        "COALESCE((SELECT MAX(id) FROM appeals), 1), EXISTS(SELECT 1 FROM appeals))"
                    ),
                    {"table_name": "appeals"},
                )
                await connection.execute(
                    text(
                        "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), "
                        "COALESCE((SELECT MAX(id) FROM appeal_messages), 1), EXISTS(SELECT 1 FROM appeal_messages))"
                    ),
                    {"table_name": "appeal_messages"},
                )
                await connection.execute(insert(data_imports).values(name=APPEALS_IMPORT_NAME))

        print("SQLite import completed")
        return True
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Import legacy SQLite databases into PostgreSQL.")
    parser.add_argument(
        "--recover",
        choices=("users", "appeals"),
        default=None,
        help="Explicitly import a single legacy source even if the old combined marker is present.",
    )
    arguments = parser.parse_args()
    asyncio.run(import_sqlite(recover=arguments.recover))


if __name__ == "__main__":
    main()
