import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aiogram.fsm.storage.base import StorageKey
from aiogram.types import Chat
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine

import nihao_tyan.storage.appeals as appeals
import nihao_tyan.storage.broadcasts as broadcasts
import nihao_tyan.storage.chats as chats
import nihao_tyan.storage.users as users
from nihao_tyan.storage.database import set_database_engine
from nihao_tyan.storage.fsm import PostgreSQLStorage
from nihao_tyan.storage.tables import data_imports, fsm_states, metadata
from nihao_tyan.telegram.constants import ATTACHMENTS_PAGE_SIZE
from scripts.import_sqlite import (
    APPEALS_IMPORT_NAME,
    LEGACY_IMPORT_NAME,
    SQLiteImportConflictError,
    import_sqlite,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not configured")
class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(TEST_DATABASE_URL)
        set_database_engine(self.engine)
        async with self.engine.begin() as connection:
            await connection.run_sync(metadata.drop_all)
            await connection.run_sync(metadata.create_all)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def add_user(self, user_id: int, language: str = "ru") -> None:
        await users.save_user(user_id, f"user{user_id}", "Test", None, language)

    async def test_user_language_is_preserved_and_can_be_changed(self) -> None:
        self.assertEqual(await users.save_user(7, "name", "Test", None, "en"), "en")
        await users.set_user_language(7, "ru")
        self.assertEqual(await users.save_user(7, None, "Changed", "User", "en"), "ru")
        self.assertEqual(await users.get_user_language(7), "ru")

    async def test_known_users_and_group_status_are_preserved(self) -> None:
        await self.add_user(7)
        await users.save_user(7, "updated", "Changed", "Name", "en")
        user, count = await users.get_user_at(0)
        self.assertEqual(count, 1)
        self.assertEqual(user[1:5], ("updated", "Changed", "Name", "ru"))
        chat = Chat(id=-1001, type="supergroup", title="Support group", username="support_group")
        await chats.save_chat(chat, "administrator")
        await chats.save_chat(chat)
        group, count = await chats.get_chat_at(0)
        self.assertEqual(count, 1)
        self.assertEqual(group[0:5], (-1001, "supergroup", "Support group", "support_group", "administrator"))
        self.assertEqual(await chats.count_active_chats(), 1)
        await chats.save_chat(chat, "left")
        self.assertEqual(await chats.count_active_chats(), 0)
        self.assertEqual((await chats.get_chat_at(0))[0][4], "left")

    async def test_broadcast_username_search_is_case_insensitive_and_literal(self) -> None:
        await users.save_user(7, "Mi6_Gin", "One", None, "ru", private_chat=True)
        await users.save_user(8, "mi6xgin", "Two", None, "ru", private_chat=True)
        await users.save_user(9, None, "Three", None, "ru", private_chat=True)
        await users.save_user(10, "Mi6_GroupOnly", "Four", None, "ru", private_chat=False)
        # Subsequent group activity must not revoke private_chat eligibility.
        await users.save_user(7, "Mi6_Gin", "One", None, "ru", private_chat=False)

        matches, count = await users.get_broadcast_users_page(0, username_query="MI6_")
        self.assertEqual((count, [item[0] for item in matches]), (1, [7]))
        all_users, count = await users.get_broadcast_users_page(0)
        self.assertEqual((count, len(all_users)), (3, 3))
        total, through_id = await users.get_broadcast_snapshot()
        self.assertEqual((total, through_id), (3, 9))
        self.assertEqual(await users.get_broadcast_recipients(0, 100), [7, 8, 9])
        self.assertTrue(await users.broadcast_user_exists(7))
        self.assertFalse(await users.broadcast_user_exists(10))

    async def test_only_owner_can_rate_closed_appeal_once(self) -> None:
        await self.add_user(7)
        await self.add_user(8)
        appeal_id = await appeals.create_appeal(7, "Problem")
        self.assertIsNone(await appeals.rate_closed_appeal(7, appeal_id, 1))
        await appeals.close_appeal(appeal_id)
        self.assertIsNone(await appeals.rate_closed_appeal(8, appeal_id, -1))
        rated = await appeals.rate_closed_appeal(7, appeal_id, 1)
        self.assertEqual(rated.rating, 1)
        self.assertIsNone(await appeals.rate_closed_appeal(7, appeal_id, -1))
        self.assertEqual((await appeals.get_admin_appeal(appeal_id)).rating, 1)

    async def test_appeal_supports_dialog_until_closed(self) -> None:
        await self.add_user(7)
        appeal_id = await appeals.create_appeal(7, "First problem", category="technical")
        answered = await appeals.answer_appeal(appeal_id, "First answer", admin_id=42)
        self.assertEqual((answered.answer, answered.workflow_status), ("First answer", "waiting_user"))
        self.assertEqual(await appeals.count_pending_appeals(), 0)
        followup = await appeals.add_user_message(7, appeal_id, "More details")
        self.assertEqual(followup.workflow_status, "in_progress")
        pending, count = await appeals.get_admin_appeal_at(0, "pending")
        self.assertEqual((pending.id, count), (appeal_id, 1))
        await appeals.answer_appeal(appeal_id, "Second answer", admin_id=42)
        messages = await appeals.get_appeal_messages(appeal_id)
        self.assertEqual([message.sender_role for message in messages], ["user", "admin", "user", "admin"])
        self.assertIsNotNone(await appeals.close_appeal(appeal_id))
        self.assertIsNone(await appeals.answer_appeal(appeal_id, "Too late", admin_id=42))

    async def test_admin_filters_categories_and_attachments(self) -> None:
        await self.add_user(7)
        await self.add_user(8)
        technical = await appeals.create_appeal(7, "Broken", "photo", "photo-id", category="technical")
        await appeals.create_appeal(8, "Idea", category="suggestion")
        item, count = await appeals.get_admin_appeal_at(0, "technical")
        self.assertEqual((item.id, count), (technical, 1))
        counts = await appeals.count_open_appeals_by_category()
        self.assertEqual((counts["technical"], counts["suggestion"]), (1, 1))
        await appeals.add_user_message(7, technical, "Log", "document", "doc-id", "error.log")
        messages = await appeals.get_appeal_messages(technical)
        self.assertEqual([message.content_type for message in messages], ["photo", "document"])
        self.assertEqual(messages[1].file_name, "error.log")

    async def test_followups_keep_queue_position_and_invalidate_drafts(self) -> None:
        await self.add_user(7)
        first = await appeals.create_appeal(7, "First", "photo", "photo-id")
        second = await appeals.create_appeal(7, "Second")
        initial = await appeals.get_admin_appeal(first)
        current = await appeals.add_user_message(7, first, "More details")
        self.assertEqual((await appeals.get_admin_appeal_at(0, "pending"))[0].id, first)
        self.assertIsNone(await appeals.answer_appeal(first, "Stale", 42, expected_update=initial.updated_at))
        replies = await asyncio.gather(
            appeals.answer_appeal(first, "A", 42, expected_update=current.updated_at),
            appeals.answer_appeal(first, "B", 43, expected_update=current.updated_at),
        )
        self.assertEqual(sum(reply is not None for reply in replies), 1)
        await appeals.add_user_message(7, first, "One more question")
        self.assertEqual((await appeals.get_admin_appeal_at(0, "pending"))[0].id, second)
        files = await appeals.get_appeal_messages(first, limit=1, attachments_only=True)
        self.assertEqual([item.file_id for item in files], ["photo-id"])

    async def test_fsm_state_and_data_survive_new_storage_instance(self) -> None:
        key = StorageKey(bot_id=1, chat_id=2, user_id=3)
        storage = PostgreSQLStorage(self.engine)
        await storage.set_state(key, "SupportState:waiting_for_text")
        await storage.set_data(key, {"prompt_message_id": 10})
        reopened = PostgreSQLStorage(self.engine)
        self.assertEqual(await reopened.get_state(key), "SupportState:waiting_for_text")
        self.assertEqual(await reopened.get_data(key), {"prompt_message_id": 10})

    async def test_clearing_fsm_removes_empty_row(self) -> None:
        storage = PostgreSQLStorage(self.engine)
        first = StorageKey(bot_id=1, chat_id=2, user_id=3)
        await storage.set_state(first, "SupportState:waiting_for_text")
        await storage.set_data(first, {"prompt_message_id": 10})
        await storage.set_state(first, None)
        await storage.set_data(first, {})

        second = StorageKey(bot_id=1, chat_id=2, user_id=4)
        await storage.set_state(second, "SupportState:waiting_for_text")
        await storage.set_data(second, {"prompt_message_id": 11})
        await storage.set_data(second, {})
        await storage.set_state(second, None)

        async with self.engine.connect() as connection:
            count = await connection.scalar(select(func.count()).select_from(fsm_states))
        self.assertEqual(count, 0)

    async def test_close_appeal_with_user_id_enforces_owner(self) -> None:
        await self.add_user(7)
        await self.add_user(8)
        appeal_id = await appeals.create_appeal(7, "Owner appeal")
        self.assertIsNone(await appeals.close_appeal(appeal_id, user_id=8))
        self.assertEqual((await appeals.get_admin_appeal(appeal_id)).workflow_status, "new")
        closed = await appeals.close_appeal(appeal_id, user_id=7)
        self.assertIsNotNone(closed)
        self.assertEqual(closed.workflow_status, "closed")

    async def test_sqlite_import_handles_sequential_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            users_db = Path(directory) / "users.db"
            appeals_db = Path(directory) / "appeals.db"

            conn = sqlite3.connect(users_db)
            conn.execute(
                "CREATE TABLE users ("
                "telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT, "
                "language TEXT, registered_at TEXT, last_seen_at TEXT)"
            )
            conn.execute(
                "INSERT INTO users VALUES "
                "(7, 'alice', 'Alice', NULL, 'ru', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
            conn.close()

            self.assertTrue(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))
            self.assertIsNotNone((await users.get_user_at(0))[0])

            conn = sqlite3.connect(appeals_db)
            conn.execute(
                "CREATE TABLE appeals ("
                "id INTEGER PRIMARY KEY, user_id INTEGER, text TEXT, status INTEGER, answer TEXT, "
                "created_at TEXT, answered_at TEXT, workflow_status TEXT, updated_at TEXT, closed_at TEXT, category TEXT)"
            )
            conn.execute(
                "INSERT INTO appeals VALUES "
                "(1, 7, 'Legacy issue', 0, NULL, '2026-01-02T00:00:00+00:00', NULL, "
                "'new', '2026-01-02T00:00:00+00:00', NULL, 'technical')"
            )
            conn.execute(
                "CREATE TABLE appeal_messages ("
                "id INTEGER PRIMARY KEY, appeal_id INTEGER, sender_id INTEGER, sender_role TEXT, "
                "text TEXT, created_at TEXT, content_type TEXT, file_id TEXT, file_name TEXT)"
            )
            conn.execute(
                "INSERT INTO appeal_messages VALUES "
                "(1, 1, 7, 'user', 'Legacy issue', '2026-01-02T00:00:00+00:00', 'text', NULL, NULL)"
            )
            conn.commit()
            conn.close()

            self.assertTrue(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))
            imported = await appeals.get_admin_appeal(1)
            self.assertIsNotNone(imported)
            self.assertEqual(imported.text, "Legacy issue")
            self.assertTrue(await users.broadcast_user_exists(7))
            self.assertFalse(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))

    async def test_sqlite_import_aborts_on_appeal_id_conflict(self) -> None:
        await self.add_user(7)
        live_appeal_id = await appeals.create_appeal(7, "Live user message")
        self.assertEqual(live_appeal_id, 1)

        with tempfile.TemporaryDirectory() as directory:
            users_db = Path(directory) / "users.db"
            appeals_db = Path(directory) / "appeals.db"
            conn = sqlite3.connect(appeals_db)
            conn.execute(
                "CREATE TABLE appeals ("
                "id INTEGER PRIMARY KEY, user_id INTEGER, text TEXT, status INTEGER, answer TEXT, "
                "created_at TEXT, answered_at TEXT, workflow_status TEXT, updated_at TEXT, closed_at TEXT, category TEXT)"
            )
            conn.execute(
                "INSERT INTO appeals VALUES "
                "(1, 8, 'Other user legacy issue', 0, NULL, '2026-01-02T00:00:00+00:00', NULL, "
                "'new', '2026-01-02T00:00:00+00:00', NULL, 'technical')"
            )
            conn.execute(
                "CREATE TABLE appeal_messages ("
                "id INTEGER PRIMARY KEY, appeal_id INTEGER, sender_id INTEGER, sender_role TEXT, "
                "text TEXT, created_at TEXT, content_type TEXT, file_id TEXT, file_name TEXT)"
            )
            conn.execute(
                "INSERT INTO appeal_messages VALUES "
                "(99, 1, 8, 'user', 'Private text from another user', '2026-01-02T00:01:00+00:00', 'text', NULL, NULL)"
            )
            conn.commit()
            conn.close()

            with self.assertRaises(SQLiteImportConflictError):
                await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db)

        messages = await appeals.get_appeal_messages(live_appeal_id, limit=10)
        self.assertEqual([item.text for item in messages], ["Live user message"])
        async with self.engine.connect() as connection:
            marker = await connection.scalar(select(data_imports.c.name).where(data_imports.c.name == APPEALS_IMPORT_NAME))
        self.assertIsNone(marker)

    async def test_sqlite_import_backfills_placeholder_profile_in_reverse_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            users_db = Path(directory) / "users.db"
            appeals_db = Path(directory) / "appeals.db"

            conn = sqlite3.connect(appeals_db)
            conn.execute(
                "CREATE TABLE appeals ("
                "id INTEGER PRIMARY KEY, user_id INTEGER, text TEXT, status INTEGER, answer TEXT, "
                "created_at TEXT, answered_at TEXT, workflow_status TEXT, updated_at TEXT, closed_at TEXT, category TEXT)"
            )
            conn.execute(
                "INSERT INTO appeals VALUES "
                "(1, 7, 'Reverse order issue', 0, NULL, '2026-01-02T00:00:00+00:00', NULL, "
                "'new', '2026-01-02T00:00:00+00:00', NULL, 'technical')"
            )
            conn.execute(
                "CREATE TABLE appeal_messages ("
                "id INTEGER PRIMARY KEY, appeal_id INTEGER, sender_id INTEGER, sender_role TEXT, "
                "text TEXT, created_at TEXT, content_type TEXT, file_id TEXT, file_name TEXT)"
            )
            conn.execute(
                "INSERT INTO appeal_messages VALUES "
                "(1, 1, 7, 'user', 'Reverse order issue', '2026-01-02T00:00:00+00:00', 'text', NULL, NULL)"
            )
            conn.commit()
            conn.close()

            self.assertTrue(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))
            placeholder, _ = await users.get_user_at(0)
            self.assertEqual(placeholder[2], "Unknown")
            self.assertTrue(await users.broadcast_user_exists(7))

            conn = sqlite3.connect(users_db)
            conn.execute(
                "CREATE TABLE users ("
                "telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT, "
                "language TEXT, registered_at TEXT, last_seen_at TEXT)"
            )
            conn.execute(
                "INSERT INTO users VALUES "
                "(7, 'alice', 'Alice', 'Smith', 'en', '2026-01-01T00:00:00+00:00', '2026-01-03T00:00:00+00:00')"
            )
            conn.commit()
            conn.close()

            self.assertTrue(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))
            profile, _ = await users.get_user_at(0)
            self.assertEqual(profile[1:5], ("alice", "Alice", "Smith", "en"))
            self.assertTrue(await users.broadcast_user_exists(7))

    async def test_sqlite_import_recovers_missing_source_with_legacy_marker(self) -> None:
        await self.add_user(7)
        async with self.engine.begin() as connection:
            await connection.execute(insert(data_imports).values(name=LEGACY_IMPORT_NAME))

        with tempfile.TemporaryDirectory() as directory:
            users_db = Path(directory) / "users.db"
            appeals_db = Path(directory) / "appeals.db"

            conn = sqlite3.connect(appeals_db)
            conn.execute(
                "CREATE TABLE appeals ("
                "id INTEGER PRIMARY KEY, user_id INTEGER, text TEXT, status INTEGER, answer TEXT, "
                "created_at TEXT, answered_at TEXT, workflow_status TEXT, updated_at TEXT, closed_at TEXT, category TEXT)"
            )
            conn.execute(
                "INSERT INTO appeals VALUES "
                "(1, 7, 'Recovered appeal', 0, NULL, '2026-01-02T00:00:00+00:00', NULL, "
                "'new', '2026-01-02T00:00:00+00:00', NULL, 'technical')"
            )
            conn.execute(
                "CREATE TABLE appeal_messages ("
                "id INTEGER PRIMARY KEY, appeal_id INTEGER, sender_id INTEGER, sender_role TEXT, "
                "text TEXT, created_at TEXT, content_type TEXT, file_id TEXT, file_name TEXT)"
            )
            conn.execute(
                "INSERT INTO appeal_messages VALUES "
                "(1, 1, 7, 'user', 'Recovered appeal', '2026-01-02T00:00:00+00:00', 'text', NULL, NULL)"
            )
            conn.commit()
            conn.close()

            # Automatic run respects the legacy combined marker.
            self.assertFalse(await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db))
            self.assertIsNone(await appeals.get_admin_appeal(1))

            # Explicit recovery imports the missing source safely.
            self.assertTrue(
                await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db, recover="appeals")
            )
            recovered = await appeals.get_admin_appeal(1)
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered.text, "Recovered appeal")
            self.assertFalse(
                await import_sqlite(database_url=TEST_DATABASE_URL, users_db=users_db, appeals_db=appeals_db, recover="appeals")
            )

    async def test_attachment_pagination_reaches_first_of_51_in_postgres(self) -> None:
        await self.add_user(7)
        appeal_id = await appeals.create_appeal(7, "Doc 1", "document", "file-1", "doc1.txt")
        for index in range(2, 52):
            await appeals.add_user_message(7, appeal_id, f"Doc {index}", "document", f"file-{index}", f"doc{index}.txt")

        seen_files: list[str] = []
        before_id: int | None = None
        while True:
            fetched = await appeals.get_appeal_messages(
                appeal_id,
                limit=ATTACHMENTS_PAGE_SIZE + 1,
                attachments_only=True,
                before_id=before_id,
            )
            has_more = len(fetched) > ATTACHMENTS_PAGE_SIZE
            batch = fetched[1:] if has_more else fetched
            seen_files.extend(item.file_id for item in batch if item.file_id)
            if not has_more:
                break
            before_id = batch[0].id

        self.assertEqual(len(seen_files), 51)
        self.assertEqual(len(set(seen_files)), 51)
        self.assertIn("file-1", seen_files)
        self.assertIn("file-51", seen_files)

    async def test_broadcast_progress_persists_and_resumes_without_duplicates(self) -> None:
        from unittest.mock import AsyncMock, patch

        import nihao_tyan.services.broadcast as broadcast_service

        broadcast_id = await broadcasts.create_broadcast(42, "news", "selected", "Hello all", [7, 8, 9])
        await broadcasts.record_broadcast_delivery(broadcast_id, 7, "sent")
        await broadcasts.record_broadcast_delivery(broadcast_id, 8, "unavailable")

        marked = await broadcasts.mark_running_broadcasts_interrupted()
        self.assertEqual(marked, 1)
        interrupted = await broadcasts.get_interrupted_broadcasts()
        self.assertEqual(len(interrupted), 1)
        self.assertEqual((interrupted[0].id, interrupted[0].remaining_count), (broadcast_id, 1))

        await broadcasts.set_broadcast_status(broadcast_id, "running")
        bot = AsyncMock()
        with patch.object(broadcast_service, "SEND_INTERVAL_SECONDS", 0):
            result = await broadcast_service.deliver_broadcast(
                bot,
                42,
                "news",
                "Hello all",
                0,
                1,
                "selected",
                broadcast_id=broadcast_id,
            )
        await broadcasts.set_broadcast_status(broadcast_id, "completed")

        self.assertEqual((result.sent, result.unavailable, result.failed), (1, 0, 0))
        bot.send_message.assert_awaited_once_with(9, "Hello all", reply_markup=None)
        final = await broadcasts.get_broadcast(broadcast_id)
        self.assertIsNotNone(final)
        self.assertEqual((final.status, final.sent_count, final.unavailable_count, final.remaining_count), ("completed", 2, 1, 0))
        self.assertEqual(await broadcasts.get_interrupted_broadcasts(), [])
