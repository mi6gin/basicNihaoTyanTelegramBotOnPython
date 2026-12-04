"""Regression checks for group menus and stale workflow buttons."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendDocument
from aiogram.types import Chat, Message, User

from nihao_tyan.storage.models import Appeal
from nihao_tyan.telegram import common
from nihao_tyan.telegram.callbacks import Callback
from nihao_tyan.telegram.handlers import admin, broadcast, main_menu, support
from nihao_tyan.telegram.keyboards.main_menu import main_menu_keyboard
from nihao_tyan.telegram.states import AdminState, SupportState


def run(coroutine):
    return asyncio.run(coroutine)


def make_callback(action, *, owner=101, clicker=101, chat_type="supergroup", message_id=10, value=None):
    chat_id = clicker if chat_type == "private" else -100123
    chat = Chat(id=chat_id, type=chat_type, title="Group" if chat_type != "private" else None)
    message = Message(message_id=message_id, date=datetime.now(UTC), chat=chat, text="Menu")
    user = User(id=clicker, is_bot=False, first_name="User")
    return SimpleNamespace(
        data=Callback(action, owner, value).pack(),
        from_user=user,
        message=message,
        answer=AsyncMock(),
    )


@pytest.fixture(autouse=True)
def no_user_database(monkeypatch):
    monkeypatch.setattr(common, "sync_user", AsyncMock(return_value="ru"))


def test_admin_close_preserves_reply_to_another_appeal(monkeypatch):
    callback = make_callback("adminclose", chat_type="private", value="5")
    state = AsyncMock()
    state.get_state.return_value = AdminState.waiting_for_answer.state
    state.get_data.return_value = {"appeal_id": 8}
    appeal = SimpleNamespace(id=5, user_id=7, category="other")
    monkeypatch.setattr(admin, "settings", SimpleNamespace(admin_ids={101}))
    monkeypatch.setattr(admin, "close_appeal", AsyncMock(return_value=appeal))
    monkeypatch.setattr(admin, "get_user_language", AsyncMock(return_value="ru"))
    monkeypatch.setattr(admin, "count_pending_appeals", AsyncMock(return_value=0))
    monkeypatch.setattr(admin, "edit_screen", AsyncMock())

    run(admin.close_admin_appeal(callback, state, AsyncMock()))

    state.clear.assert_not_awaited()
    callback.answer.assert_awaited_once()


def test_old_attachment_with_long_caption_can_be_sent():
    bot = AsyncMock()
    run(common.send_attachment(bot, 7, "document", "file-id", "x" * 1500))
    bot.send_document.assert_awaited_once_with(7, "file-id", caption="x" * 1023 + "…")


def test_ad_prompts_track_their_cancel_button(monkeypatch):
    monkeypatch.setattr(broadcast, "authorize_broadcast_message", AsyncMock(return_value="en"))
    state = AsyncMock()
    state.get_data.return_value = {"kind": "ad"}
    message = SimpleNamespace(from_user=SimpleNamespace(id=101), text="Announcement", answer=AsyncMock())
    message.answer.return_value.message_id = 11

    run(broadcast.receive_broadcast_text(message, state))

    state.update_data.assert_awaited_with(screen_message_id=11)
    assert broadcast.is_current_broadcast_screen(make_callback("broadcastcancel", message_id=11), {"screen_message_id": 11})

    message.text = "Visit"
    message.answer.return_value.message_id = 12
    run(broadcast.receive_broadcast_button(message, state))

    state.update_data.assert_awaited_with(screen_message_id=12)
    assert broadcast.is_current_broadcast_screen(make_callback("broadcastcancel", message_id=12), {"screen_message_id": 12})

def test_attachment_batch_continues_after_telegram_rejects_a_file(monkeypatch):
    events: list[str] = []
    callback = make_callback("files", chat_type="private", value="5")

    async def record_answer(*args, **kwargs):
        events.append("answer")

    callback.answer = AsyncMock(side_effect=record_answer)
    bot = AsyncMock()
    method = SendDocument(chat_id=101, document="old")
    send_results = [TelegramBadRequest(method, "Invalid file"), None]

    async def record_send_document(*args, **kwargs):
        events.append("send_document")
        outcome = send_results.pop(0)
        if isinstance(outcome, Exception):
            raise outcome

    bot.send_document = AsyncMock(side_effect=record_send_document)
    monkeypatch.setattr(support, "get_appeal", AsyncMock(return_value=SimpleNamespace(id=5)))
    monkeypatch.setattr(support, "get_appeal_messages", AsyncMock(return_value=[
        SimpleNamespace(id=1, content_type="document", file_id="old", text="Old"),
        SimpleNamespace(id=2, content_type="document", file_id="new", text="New"),
    ]))

    run(support.send_user_attachments(callback, bot))

    assert events[0] == "answer"
    assert bot.send_document.await_count == 2
    callback.answer.assert_awaited_once_with("Отправляю вложения…")
    bot.send_message.assert_awaited_once_with(101, "Отправлено вложений: 1. Не удалось отправить: 1.")


def test_group_start_shows_owner_buttons_without_admin_panel(monkeypatch):
    monkeypatch.setattr("nihao_tyan.telegram.keyboards.main_menu.settings", SimpleNamespace(admin_ids={101}))
    group_message = SimpleNamespace(
        from_user=User(id=101, is_bot=False, first_name="Owner"),
        chat=Chat(id=-100123, type="supergroup", title="Group"),
        answer=AsyncMock(),
    )

    run(main_menu.send_main_menu(group_message, "ru"))

    markup = group_message.answer.await_args.kwargs["reply_markup"]
    callbacks = {button.callback_data for row in markup.inline_keyboard for button in row}
    assert callbacks == {"support:101", "language:101"}
    private_callbacks = {button.callback_data for row in main_menu_keyboard(101, "ru").inline_keyboard for button in row}
    assert "admin:101" in private_callbacks


@pytest.mark.parametrize("action", ["main", "language", "setlang"])
def test_owner_can_use_allowed_group_menu_buttons(action):
    callback = make_callback(action, value="en" if action == "setlang" else None)

    authorized = run(common.authorize_callback(callback, allow_group=True))

    assert authorized is not None
    assert authorized[1].owner_id == 101
    callback.answer.assert_not_awaited()


@pytest.mark.parametrize("action", ["main", "language", "setlang", "support", "admin"])
def test_other_group_member_cannot_use_menu(action):
    callback = make_callback(action, clicker=202, value="en" if action == "setlang" else None)

    assert run(common.authorize_callback(callback, allow_group=True)) is None
    assert callback.answer.await_args.kwargs["show_alert"] is True
    assert "другому пользователю" in callback.answer.await_args.args[0]


@pytest.mark.parametrize("action", ["support", "admin", "broadcast", "report"])
def test_private_workflow_buttons_are_rejected_in_group_even_for_owner(action):
    callback = make_callback(action)

    assert run(common.authorize_callback(callback, allow_group=True)) is None
    assert "личном чате" in callback.answer.await_args.args[0]


def test_admin_handler_cannot_open_from_group(monkeypatch):
    callback = make_callback("admin")
    count_appeals = AsyncMock()
    monkeypatch.setattr(admin, "count_pending_appeals", count_appeals)

    run(admin.open_admin(callback, AsyncMock()))

    count_appeals.assert_not_awaited()
    assert "личном чате" in callback.answer.await_args.args[0]


def test_old_category_button_cannot_advance_current_support_state(monkeypatch):
    callback = make_callback("category", chat_type="private", message_id=11, value="technical")
    state = AsyncMock()
    state.get_state.return_value = SupportState.waiting_for_category.state
    state.get_data.return_value = {"prompt_message_id": 12}
    edit = AsyncMock()
    monkeypatch.setattr(support, "edit_screen", edit)

    run(support.choose_appeal_category(callback, state))

    edit.assert_not_awaited()
    state.set_state.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert "неактуально" in callback.answer.await_args.args[0]


def test_old_cancel_button_cannot_clear_current_support_state():
    callback = make_callback("cancel", chat_type="private", message_id=11)
    state = AsyncMock()
    state.get_state.return_value = SupportState.waiting_for_text.state
    state.get_data.return_value = {"prompt_message_id": 12}

    run(support.cancel_appeal(callback, state, AsyncMock()))

    state.clear.assert_not_awaited()
    assert "неактуально" in callback.answer.await_args.args[0]


def test_old_broadcast_confirmation_cannot_send_or_clear_new_draft(monkeypatch):
    callback = make_callback("broadcastsend", chat_type="private", message_id=11)
    state = AsyncMock()
    state.get_state.return_value = AdminState.waiting_for_broadcast_confirmation.state
    state.get_data.return_value = {
        "confirm_message_id": 12,
        "kind": "news",
        "audience": "all",
        "text": "Hello",
    }
    send = AsyncMock()
    monkeypatch.setattr(broadcast, "settings", SimpleNamespace(admin_ids={101}))
    monkeypatch.setattr(broadcast, "deliver_broadcast", send)

    run(broadcast.confirm_broadcast(callback, state, AsyncMock()))

    send.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert "недоступен" in callback.answer.await_args.args[0]


def test_old_admin_cancel_cannot_clear_new_answer_state(monkeypatch):
    callback = make_callback("admincancel", chat_type="private", message_id=11, value="5")
    state = AsyncMock()
    state.get_state.return_value = AdminState.waiting_for_answer.state
    state.get_data.return_value = {"appeal_id": 5, "prompt_message_id": 12}
    monkeypatch.setattr(admin, "settings", SimpleNamespace(admin_ids={101}))

    run(admin.cancel_admin_answer(callback, state))

    state.clear.assert_not_awaited()
    assert "неактуален" in callback.answer.await_args.args[0]


def test_group_message_cannot_create_support_request(monkeypatch):
    message = SimpleNamespace(
        from_user=User(id=101, is_bot=False, first_name="User"),
        chat=Chat(id=-100123, type="supergroup", title="Group"),
        text="Private issue",
        answer=AsyncMock(),
    )
    state = AsyncMock()
    create = AsyncMock()
    monkeypatch.setattr(support, "sync_user", AsyncMock(return_value="ru"))
    monkeypatch.setattr(support, "create_appeal", create)

    run(support.receive_appeal(message, state, AsyncMock()))

    create.assert_not_awaited()
    state.clear.assert_awaited_once()
    assert "личном чате" in message.answer.await_args.args[0]


def test_quick_reply_requires_preview_before_sending(monkeypatch):
    callback = make_callback("adminquick", chat_type="private", message_id=11, value="5.details")
    state = AsyncMock()
    state.get_state.return_value = AdminState.waiting_for_answer.state
    state.get_data.return_value = {"appeal_id": 5, "prompt_message_id": 11}
    edit = AsyncMock(return_value=11)
    save = AsyncMock()
    monkeypatch.setattr(admin, "settings", SimpleNamespace(admin_ids={101}))
    monkeypatch.setattr(admin, "edit_screen", edit)
    monkeypatch.setattr(admin, "save_admin_answer", save)

    run(admin.choose_admin_quick_reply(callback, state))

    save.assert_not_awaited()
    state.update_data.assert_awaited_once()
    assert "quick_text" in state.update_data.await_args.kwargs
    assert "Отправить" in edit.await_args.args[1]


def test_confirmed_quick_reply_uses_current_answer_state(monkeypatch):
    callback = make_callback("adminquicksend", chat_type="private", message_id=11, value="5")
    state = AsyncMock()
    state.get_state.return_value = AdminState.waiting_for_answer.state
    state.get_data.return_value = {"appeal_id": 5, "prompt_message_id": 11, "quick_text": "Готовый ответ", "expected_update": "2026-01-01T00:00:00+00:00"}
    appeal = Appeal(5, 7, "Problem", 1, None, "2026-01-01T00:00:00+00:00", None, "waiting_user", None, None, "technical")
    save = AsyncMock(return_value=(appeal, True))
    edit = AsyncMock(return_value=11)
    monkeypatch.setattr(admin, "settings", SimpleNamespace(admin_ids={101}))
    monkeypatch.setattr(admin, "save_admin_answer", save)
    monkeypatch.setattr(admin, "edit_screen", edit)

    run(admin.send_admin_quick_reply(callback, state, AsyncMock()))

    state.clear.assert_awaited_once()
    save.assert_awaited_once()
    assert save.await_args.args[1:] == (5, "Готовый ответ", 101, "2026-01-01T00:00:00+00:00")
    assert "сохранён" in edit.await_args.args[1]


def test_rating_button_is_bound_to_appeal_owner(monkeypatch):
    callback = make_callback("rateappeal", owner=101, clicker=202, chat_type="private", value="5.1")
    rate = AsyncMock()
    monkeypatch.setattr(support, "rate_closed_appeal", rate)

    run(support.rate_user_appeal(callback))

    rate.assert_not_awaited()
    assert "другому пользователю" in callback.answer.await_args.args[0]


def test_broadcast_distinguishes_invalid_content_from_unreachable_chat(monkeypatch):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    from nihao_tyan.services import broadcast as delivery

    method = SendMessage(chat_id=1, text="Test")
    bot = AsyncMock()
    bot.send_message.side_effect = [
        TelegramBadRequest(method=method, message="Bad Request: chat not found"),
        TelegramBadRequest(method=method, message="Bad Request: BUTTON_URL_INVALID"),
        True,
    ]
    monkeypatch.setattr(delivery, "SEND_INTERVAL_SECONDS", 0)
    result = run(delivery.deliver_broadcast(bot, 42, "news", "Test", 0, 3, "selected", (1, 2, 3)))
    assert (result.sent, result.unavailable, result.failed) == (1, 1, 1)


def test_broadcast_audience_reminder_updates_active_screen(monkeypatch):
    monkeypatch.setattr(broadcast, "authorize_broadcast_message", AsyncMock(return_value="ru"))
    state = AsyncMock()
    message = SimpleNamespace(from_user=SimpleNamespace(id=101), answer=AsyncMock())
    message.answer.return_value.message_id = 33

    run(broadcast.remind_broadcast_audience(message, state))

    state.update_data.assert_awaited_once_with(screen_message_id=33)
    assert broadcast.is_current_broadcast_screen(make_callback("broadcastto", message_id=33, value="all"), {"screen_message_id": 33})


def test_confirm_broadcast_runs_in_background_and_releases_lock(monkeypatch):
    from nihao_tyan.services import broadcast as delivery

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_deliver(*args, **kwargs):
            started.set()
            await release.wait()
            return delivery.BroadcastResult(sent=2, unavailable=1, failed=0)

        callback = make_callback("broadcastsend", chat_type="private", message_id=21)
        state = AsyncMock()
        state.get_state.return_value = AdminState.waiting_for_broadcast_confirmation.state
        state.get_data.return_value = {
            "confirm_message_id": 21,
            "kind": "news",
            "audience": "selected",
            "selected_ids": [1, 2, 3],
            "text": "Hello",
        }
        bot = AsyncMock()
        monkeypatch.setattr(broadcast, "settings", SimpleNamespace(admin_ids={101}))
        monkeypatch.setattr(broadcast, "edit_screen", AsyncMock())
        monkeypatch.setattr(broadcast, "create_broadcast", AsyncMock(return_value=77))
        monkeypatch.setattr(broadcast, "set_broadcast_status", AsyncMock())
        monkeypatch.setattr(broadcast, "deliver_broadcast", fake_deliver)

        await broadcast.confirm_broadcast(callback, state, bot)

        assert delivery.broadcast_lock.locked()
        assert len(delivery.active_broadcast_tasks) == 1
        await started.wait()
        release.set()
        await asyncio.gather(*tuple(delivery.active_broadcast_tasks))
        assert not delivery.broadcast_lock.locked()
        assert not delivery.active_broadcast_tasks
        bot.send_message.assert_awaited_once()
        assert "2" in bot.send_message.await_args.args[1]

    run(scenario())


def test_broadcast_cancelled_before_first_step_still_releases_lock(monkeypatch):
    from nihao_tyan.services import broadcast as delivery

    async def scenario():
        deliver = AsyncMock()
        callback = make_callback("broadcastsend", chat_type="private", message_id=22)
        state = AsyncMock()
        state.get_state.return_value = AdminState.waiting_for_broadcast_confirmation.state
        state.get_data.return_value = {
            "confirm_message_id": 22,
            "kind": "news",
            "audience": "selected",
            "selected_ids": [1, 2],
            "text": "Hello",
        }
        bot = AsyncMock()
        monkeypatch.setattr(broadcast, "settings", SimpleNamespace(admin_ids={101}))
        monkeypatch.setattr(broadcast, "edit_screen", AsyncMock())
        monkeypatch.setattr(broadcast, "create_broadcast", AsyncMock(return_value=78))
        monkeypatch.setattr(broadcast, "set_broadcast_status", AsyncMock())
        monkeypatch.setattr(broadcast, "deliver_broadcast", deliver)

        await broadcast.confirm_broadcast(callback, state, bot)
        # Cancel immediately before the background coroutine runs its first step.
        assert delivery.broadcast_lock.locked()
        await delivery.cancel_active_broadcasts()

        assert not delivery.broadcast_lock.locked()
        assert not delivery.active_broadcast_tasks
        deliver.assert_not_awaited()

    run(scenario())


def test_followup_deletes_prompt_message(monkeypatch):
    message = SimpleNamespace(
        from_user=User(id=101, is_bot=False, first_name="User"),
        chat=Chat(id=101, type="private"),
        text="More details",
        photo=None,
        document=None,
        answer=AsyncMock(),
    )
    state = AsyncMock()
    state.get_data.return_value = {"appeal_id": 5, "prompt_message_id": 44}
    bot = AsyncMock()
    appeal = Appeal(5, 101, "Initial", 0, None, "2026-01-01T00:00:00+00:00", None, "in_progress", None, None, "technical")
    monkeypatch.setattr(support, "sync_user", AsyncMock(return_value="ru"))
    monkeypatch.setattr(support, "add_user_message", AsyncMock(return_value=appeal))
    monkeypatch.setattr(support, "settings", SimpleNamespace(admin_ids=frozenset()))

    run(support.receive_followup(message, state, bot))

    state.clear.assert_awaited_once()
    bot.delete_message.assert_awaited_once_with(101, 44)


def test_attachment_batch_retries_rate_limit_and_handles_api_error(monkeypatch):
    from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

    method = SendDocument(chat_id=101, document="file")
    bot = AsyncMock()
    bot.send_document.side_effect = [
        TelegramRetryAfter(method=method, message="Flood", retry_after=1),
        None,
        TelegramAPIError(method=method, message="Server error"),
    ]
    attachments = [
        SimpleNamespace(content_type="document", file_id="first", text="First"),
        SimpleNamespace(content_type="document", file_id="second", text="Second"),
    ]
    sleep = AsyncMock()
    monkeypatch.setattr(common, "ATTACHMENT_SEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(common.asyncio, "sleep", sleep)

    sent, failed = run(common.send_attachments(bot, 101, attachments))

    assert (sent, failed) == (1, 1)
    assert bot.send_document.await_count == 3
    sleep.assert_awaited_once_with(2)


def test_close_user_appeal_checks_owner_atomically(monkeypatch):
    callback = make_callback("closeappeal", chat_type="private", value="5")
    state = AsyncMock()
    close = AsyncMock(return_value=None)
    monkeypatch.setattr(support, "close_appeal", close)

    run(support.close_user_appeal(callback, state))

    close.assert_awaited_once_with(5, user_id=101)
    callback.answer.assert_awaited_once()


def test_attachments_pagination_reaches_first_of_51_attachments(monkeypatch):
    all_attachments = [
        SimpleNamespace(id=i, content_type="document", file_id=f"file-{i}", text=f"Doc {i}")
        for i in range(1, 52)
    ]

    async def fake_get_messages(appeal_id, limit=8, *, attachments_only=False, before_id=None):
        filtered = [item for item in all_attachments if before_id is None or item.id < before_id]
        return filtered[-limit:]

    sent_ids: list[str] = []

    async def fake_send_attachments(bot, chat_id, batch):
        sent_ids.extend(item.file_id for item in batch)
        return len(batch), 0

    bot = AsyncMock()
    monkeypatch.setattr(support, "get_appeal", AsyncMock(return_value=SimpleNamespace(id=5)))
    monkeypatch.setattr(support, "get_appeal_messages", fake_get_messages)
    monkeypatch.setattr(support, "send_attachments", fake_send_attachments)

    next_value: str | None = "5"
    pages = 0
    while next_value is not None:
        bot.send_message.reset_mock()
        callback = make_callback("files", chat_type="private", value=next_value)
        run(support.send_user_attachments(callback, bot))
        pages += 1
        if bot.send_message.await_count:
            markup = bot.send_message.await_args.kwargs["reply_markup"]
            next_data = Callback.unpack(markup.inline_keyboard[0][0].callback_data)
            assert next_data is not None and next_data.action == "files"
            next_value = next_data.value
        else:
            next_value = None

    assert pages == 6
    assert len(sent_ids) == 51
    assert len(set(sent_ids)) == 51
    assert "file-1" in sent_ids
    assert "file-51" in sent_ids


def test_admin_journal_reads_run_in_thread(monkeypatch):
    calls: list[str] = []

    async def fake_to_thread(func, *args, **kwargs):
        calls.append(getattr(func, "__name__", str(func)))
        return func(*args, **kwargs)

    fake_journal = SimpleNamespace(
        summary=lambda day: {
            "counts": {
                "incoming_message": 1,
                "appeal_created": 0,
                "appeal_followup": 0,
                "appeal_answered": 0,
                "appeal_closed": 0,
                "error": 0,
            },
            "categories": {"technical": 0, "suggestion": 0, "other": 0},
            "users": 1,
            "chats": 0,
        },
        file_path=lambda day: None,
        entry=lambda day, offset: ({"time": "2026-09-22T09:00:00+05:00", "event": "incoming_message"}, 1),
    )
    monkeypatch.setattr(admin, "settings", SimpleNamespace(admin_ids={101}))
    monkeypatch.setattr(admin, "get_journal", lambda: fake_journal)
    monkeypatch.setattr(admin, "edit_screen", AsyncMock())
    monkeypatch.setattr(admin.asyncio, "to_thread", fake_to_thread)

    run(admin.show_daily_log(make_callback("adminlog", chat_type="private", value="2026-09-22")))
    run(admin.show_journal_entry(make_callback("adminlogentry", chat_type="private", value="2026-09-22.0")))

    assert len(calls) == 3


def test_returning_to_main_menu_clears_pending_appeal_input(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage

    async def scenario():
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=101, user_id=101))
        monkeypatch.setattr(support, "edit_screen", AsyncMock(return_value=15))
        monkeypatch.setattr(main_menu, "edit_screen", AsyncMock(return_value=10))
        monkeypatch.setattr("nihao_tyan.telegram.keyboards.main_menu.settings", SimpleNamespace(admin_ids=frozenset()))
        create = AsyncMock()
        monkeypatch.setattr(support, "create_appeal", create)

        await support.request_appeal_text(make_callback("report", chat_type="private", message_id=15), state)
        await support.choose_appeal_category(
            make_callback("category", chat_type="private", message_id=15, value="technical"),
            state,
        )
        assert await state.get_state() == SupportState.waiting_for_text.state

        # User clicks an old main menu button from an earlier message.
        await main_menu.open_main_menu(make_callback("main", chat_type="private", message_id=10), state)
        assert await state.get_state() is None
        assert await state.get_data() == {}
        create.assert_not_awaited()

    run(scenario())


def test_appeal_view_paginates_earlier_dialog_history(monkeypatch):
    from nihao_tyan.storage.models import AppealMessage

    messages = [
        AppealMessage(i, 5, 101, "user", f"Message {i}", "2026-10-01T10:00:00+00:00", "text", None, None)
        for i in range(1, 11)
    ]

    async def fake_get_messages(appeal_id, limit=8, *, attachments_only=False, before_id=None):
        if attachments_only:
            return []
        filtered = [item for item in messages if before_id is None or item.id < before_id]
        return filtered[-limit:]

    appeal = Appeal(5, 101, "Message 1", 0, None, "2026-10-01T10:00:00+00:00", None, "in_progress", None, None, "technical")
    edit = AsyncMock()
    monkeypatch.setattr(support, "get_appeal", AsyncMock(return_value=appeal))
    monkeypatch.setattr(support, "get_appeal_offset", AsyncMock(return_value=0))
    monkeypatch.setattr(support, "get_appeal_messages", fake_get_messages)
    monkeypatch.setattr(support, "edit_screen", edit)

    run(support.view_appeal(make_callback("appeal", chat_type="private", value="5"), AsyncMock()))
    first_screen = edit.await_args.args[1]
    first_markup = edit.await_args.args[2]
    assert "Message 10" in first_screen
    assert "Message 1\n" not in first_screen
    earlier_button = first_markup.inline_keyboard[0][0]
    assert earlier_button.callback_data == "appeal:101:5.3"

    run(support.view_appeal(make_callback("appeal", chat_type="private", value="5.3"), AsyncMock()))
    older_screen = edit.await_args.args[1]
    older_markup = edit.await_args.args[2]
    assert "Message 1" in older_screen
    assert "Message 2" in older_screen
    latest_button = older_markup.inline_keyboard[0][0]
    assert latest_button.callback_data == "appeal:101:5"


def test_broadcast_starts_even_if_ui_refresh_fails(monkeypatch):
    from nihao_tyan.services import broadcast as delivery

    async def scenario():
        deliver = AsyncMock(return_value=delivery.BroadcastResult(sent=1, unavailable=0, failed=0))
        set_status = AsyncMock()
        callback = make_callback("broadcastsend", chat_type="private", message_id=25)
        state = AsyncMock()
        state.get_state.return_value = AdminState.waiting_for_broadcast_confirmation.state
        state.get_data.return_value = {
            "confirm_message_id": 25,
            "kind": "news",
            "audience": "selected",
            "selected_ids": [1],
            "text": "Hello",
        }
        bot = AsyncMock()
        monkeypatch.setattr(broadcast, "settings", SimpleNamespace(admin_ids={101}))
        monkeypatch.setattr(broadcast, "create_broadcast", AsyncMock(return_value=81))
        monkeypatch.setattr(broadcast, "set_broadcast_status", set_status)
        monkeypatch.setattr(broadcast, "deliver_broadcast", deliver)
        monkeypatch.setattr(broadcast, "edit_screen", AsyncMock(side_effect=RuntimeError("Telegram timeout")))

        await broadcast.confirm_broadcast(callback, state, bot)
        await asyncio.gather(*tuple(delivery.active_broadcast_tasks))

        deliver.assert_awaited_once()
        set_status.assert_awaited_once_with(81, "completed")
        assert not delivery.broadcast_lock.locked()

    run(scenario())


def test_completed_broadcast_stays_completed_when_summary_notification_fails(monkeypatch):
    from nihao_tyan.services import broadcast as delivery

    async def scenario():
        set_status = AsyncMock()
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("Admin chat unavailable")
        monkeypatch.setattr(
            broadcast,
            "deliver_broadcast",
            AsyncMock(return_value=delivery.BroadcastResult(sent=3, unavailable=0, failed=0)),
        )
        monkeypatch.setattr(broadcast, "set_broadcast_status", set_status)

        await broadcast._run_broadcast_delivery(bot, 101, "ru", "news", "Hi", 0, 3, "selected", (1, 2, 3), None, broadcast_id=77)

        set_status.assert_awaited_once_with(77, "completed")

    run(scenario())


def test_navigating_to_another_appeal_clears_pending_followup_state(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage

    async def scenario():
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=101, user_id=101))
        appeal_one = Appeal(1, 101, "First", 0, None, "2026-10-01T10:00:00+00:00", None, "in_progress", None, None, "technical")
        appeal_two = Appeal(2, 101, "Second", 0, None, "2026-10-01T11:00:00+00:00", None, "in_progress", None, None, "technical")

        monkeypatch.setattr(support, "edit_screen", AsyncMock(return_value=15))
        monkeypatch.setattr(support, "get_appeal", AsyncMock(side_effect=[appeal_one, appeal_two]))
        monkeypatch.setattr(support, "get_appeal_at", AsyncMock(return_value=(appeal_two, 2)))
        monkeypatch.setattr(support, "get_appeal_offset", AsyncMock(return_value=0))
        monkeypatch.setattr(support, "get_appeal_messages", AsyncMock(return_value=[]))

        await support.request_followup(make_callback("addmsg", chat_type="private", message_id=15, value="1"), state)
        assert await state.get_state() == SupportState.waiting_for_followup.state
        assert (await state.get_data())["appeal_id"] == 1

        # User navigates back to list and opens appeal #2 from an earlier message.
        await support.list_appeals(make_callback("appeals", chat_type="private", message_id=10, value="0"), state)
        assert await state.get_state() is None
        assert await state.get_data() == {}

        await support.view_appeal(make_callback("appeal", chat_type="private", message_id=10, value="2"), state)
        assert await state.get_state() is None
        assert await state.get_data() == {}

    run(scenario())
