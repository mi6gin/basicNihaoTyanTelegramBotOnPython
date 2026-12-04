import asyncio
import logging
from datetime import datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from nihao_tyan.config import settings
from nihao_tyan.i18n import translate
from nihao_tyan.services.activity_log import TIMEZONE, get_journal, record_event
from nihao_tyan.storage.appeals import (
    answer_appeal,
    close_appeal,
    count_open_appeals_by_category,
    count_pending_appeals,
    get_admin_appeal,
    get_admin_appeal_at,
    get_appeal_messages,
)
from nihao_tyan.storage.chats import count_active_chats, get_chat_at
from nihao_tyan.storage.models import Appeal
from nihao_tyan.storage.users import get_user_at, get_user_language
from nihao_tyan.telegram.callbacks import Callback
from nihao_tyan.telegram.common import authorize_callback, edit_screen, parse_attachments_request, send_attachments, sync_user
from nihao_tyan.telegram.constants import ATTACHMENTS_PAGE_SIZE, CATEGORIES, MAX_ANSWER_LENGTH, QUICK_REPLY_KEYS
from nihao_tyan.telegram.keyboards.admin import (
    admin_appeal_keyboard,
    admin_appeals_keyboard,
    admin_cancel_keyboard,
    admin_categories_keyboard,
    admin_directory_keyboard,
    admin_empty_category_keyboard,
    admin_log_entry_keyboard,
    admin_log_summary_keyboard,
    admin_logs_keyboard,
    admin_menu_keyboard,
    admin_quick_preview_keyboard,
    admin_reply_templates_keyboard,
)
from nihao_tyan.telegram.keyboards.support import attachments_more_keyboard, created_keyboard, rating_keyboard
from nihao_tyan.telegram.presentation import appeal_category, appeal_status, format_dialog, format_dialog_page, format_journal_entry
from nihao_tyan.telegram.states import AdminState

logger = logging.getLogger(__name__)
router = Router(name="admin")


async def notify_user_about_answer(bot: Bot, appeal: Appeal, answer: str) -> bool:
    try:
        user_language = await get_user_language(appeal.user_id)
        await bot.send_message(
            appeal.user_id,
            translate("support.answer_notification", user_language, number=appeal.id, answer=answer),
            reply_markup=created_keyboard(appeal.user_id, user_language),
        )
        return True
    except Exception:
        logger.exception("Не удалось уведомить пользователя %s об ответе на обращение %s", appeal.user_id, appeal.id)
        return False


async def authorize_admin(callback: CallbackQuery) -> tuple[str, Callback] | None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return None
    language, data = authorized
    if callback.from_user.id not in settings.admin_ids:
        await callback.answer(translate("admin.denied", language), show_alert=True)
        return None
    return language, data


def parse_list_position(value: str | None) -> tuple[str, int]:
    parts = (value or "pending.0").split(".")
    allowed = {"pending", "new", "all", *CATEGORIES, *(f"{category}_all" for category in CATEGORIES)}
    filter_name = parts[0] if parts[0] in allowed else "pending"
    offset = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return filter_name, offset


def parse_appeal_position(value: str | None) -> tuple[int, str, int] | None:
    parts = (value or "").split(".")
    if not parts or not parts[0].isdigit():
        return None
    allowed = {"pending", "new", "all", *CATEGORIES, *(f"{category}_all" for category in CATEGORIES)}
    filter_name = parts[1] if len(parts) > 1 and parts[1] in allowed else "all"
    offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    return int(parts[0]), filter_name, offset


def parse_appeal_before_id(value: str | None) -> int | None:
    parts = (value or "").split(".")
    return int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None


def admin_appeal_view_text(appeal: Appeal, messages: list, language: str, *, dialog: str | None = None) -> str:
    result = translate(
        "admin.view", language,
        number=appeal.id,
        user_id=appeal.user_id,
        category=appeal_category(appeal.category, language),
        dialog=dialog if dialog is not None else format_dialog(messages, language),
        status=appeal_status(appeal, language, admin=True),
    )
    if appeal.workflow_status == "closed":
        rating = translate("admin.rating_none" if appeal.rating is None else "support.rating_yes" if appeal.rating == 1 else "support.rating_no", language)
        result += "\n\n" + translate("admin.rating", language, rating=rating)
    return result


async def current_admin_answer(callback: CallbackQuery, state: FSMContext, appeal_id: int) -> dict | None:
    if await state.get_state() != AdminState.waiting_for_answer.state:
        return None
    draft = await state.get_data()
    if draft.get("appeal_id") != appeal_id or draft.get("prompt_message_id") != callback.message.message_id:
        return None
    return draft


async def save_admin_answer(bot: Bot, appeal_id: int, answer_text: str, admin_id: int, expected_update: str) -> tuple[Appeal | None, bool]:
    appeal = await answer_appeal(appeal_id, answer_text, admin_id, expected_update=expected_update)
    if appeal is None:
        return None, False
    record_event("appeal_answered", appeal_id=appeal.id, admin_id=admin_id, user_id=appeal.user_id, category=appeal.category)
    return appeal, await notify_user_about_answer(bot, appeal, answer_text)


@router.callback_query(lambda query: (query.data or "").startswith("admin:"))
async def open_admin(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, _ = authorized
    await state.clear()
    await edit_screen(
        callback,
        translate("admin.menu", language, count=await count_pending_appeals()),
        admin_menu_keyboard(callback.from_user.id, language),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminlogs:"))
async def list_daily_logs(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    journal = get_journal()
    if journal is None:
        await callback.answer(translate("admin.logs_unavailable", language), show_alert=True)
        return
    today = datetime.now(TIMEZONE).date()
    saved_dates = await asyncio.to_thread(journal.dates)
    days = list(dict.fromkeys([today.isoformat(), (today - timedelta(days=1)).isoformat(), *saved_dates]))
    requested_offset = int(data.value) if data.value and data.value.isdigit() else 0
    offset = min(requested_offset, max(0, ((len(days) - 1) // 7) * 7))
    await edit_screen(
        callback,
        translate("admin.logs_list", language, count=len(saved_dates)),
        admin_logs_keyboard(callback.from_user.id, language, days, offset),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminlog:"))
async def show_daily_log(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    journal = get_journal()
    if journal is None or not data.value:
        await callback.answer(translate("admin.logs_unavailable", language), show_alert=True)
        return
    try:
        summary = await asyncio.to_thread(journal.summary, data.value)
        has_file = (await asyncio.to_thread(journal.file_path, data.value)) is not None
    except ValueError:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    counts = summary["counts"]
    by_category = summary["categories"]
    category_lines = "\n".join(f"{appeal_category(category, language)}: {by_category[category]}" for category in CATEGORIES)
    await edit_screen(
        callback,
        translate(
            "admin.logs_summary",
            language,
            date=data.value,
            messages=counts["incoming_message"],
            users=summary["users"],
            chats=summary["chats"],
            created=counts["appeal_created"],
            followups=counts["appeal_followup"],
            answers=counts["appeal_answered"],
            closed=counts["appeal_closed"],
            errors=counts["error"],
            categories=category_lines,
        ),
        admin_log_summary_keyboard(callback.from_user.id, language, data.value, has_file),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminlogentry:"))
async def show_journal_entry(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    journal = get_journal()
    if journal is None or not data.value:
        await callback.answer(translate("admin.logs_unavailable", language), show_alert=True)
        return
    day, separator, raw_offset = data.value.rpartition(".")
    if not separator or not raw_offset.isdigit():
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    offset = int(raw_offset)
    try:
        item, count = await asyncio.to_thread(journal.entry, day, offset)
    except ValueError:
        item, count = None, 0
    if item is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    await edit_screen(
        callback,
        format_journal_entry(item, language, offset + 1, count),
        admin_log_entry_keyboard(callback.from_user.id, language, day, offset, count),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminlogfile:"))
async def send_daily_log_file(callback: CallbackQuery, bot: Bot) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    journal = get_journal()
    if journal is None or not data.value:
        await callback.answer(translate("admin.logs_unavailable", language), show_alert=True)
        return
    try:
        path = await asyncio.to_thread(journal.file_path, data.value)
    except ValueError:
        path = None
    if path is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    file_size = await asyncio.to_thread(lambda: path.stat().st_size)
    if file_size > 45 * 1024 * 1024:
        await callback.answer(translate("admin.log_too_large", language), show_alert=True)
        return
    await callback.answer()
    try:
        await bot.send_document(callback.from_user.id, FSInputFile(path, filename=path.name))
    except Exception:
        logger.exception("Не удалось отправить журнал за %s администратору %s", data.value, callback.from_user.id)
        await bot.send_message(callback.from_user.id, translate("admin.log_send_failed", language))


@router.callback_query(lambda query: (query.data or "").startswith("adminusers:"))
async def list_known_users(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    offset = int(data.value) if data.value and data.value.isdigit() else 0
    row, count = await get_user_at(offset)
    if row is None:
        text = translate("admin.users_empty", language)
    else:
        user_id, username, first_name, last_name, user_language, registered_at, last_seen_at = row
        name = " ".join(filter(None, [first_name, last_name]))
        text = translate(
            "admin.user_entry",
            language,
            position=offset + 1,
            count=count,
            name=name,
            username=f"@{username}" if username else "—",
            user_id=user_id,
            user_language=user_language,
            registered_at=datetime.fromisoformat(registered_at).astimezone(TIMEZONE).strftime("%d.%m.%Y %H:%M"),
            last_seen_at=datetime.fromisoformat(last_seen_at or registered_at).astimezone(TIMEZONE).strftime("%d.%m.%Y %H:%M"),
        )
    await edit_screen(callback, text, admin_directory_keyboard(callback.from_user.id, language, "adminusers", offset, count))
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("admingroups:"))
async def list_known_chats(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    offset = int(data.value) if data.value and data.value.isdigit() else 0
    row, count = await get_chat_at(offset)
    if row is None:
        text = translate("admin.chats_empty", language)
    else:
        chat_id, chat_type, title, username, bot_status, first_seen_at, last_seen_at = row
        text = translate(
            "admin.chat_entry",
            language,
            position=offset + 1,
            count=count,
            active=await count_active_chats(),
            title=title or "—",
            username=f"@{username}" if username else "—",
            chat_id=chat_id,
            chat_type=chat_type,
            status=translate("admin.chat_left" if bot_status in {"left", "kicked"} else "admin.chat_active", language),
            first_seen_at=datetime.fromisoformat(first_seen_at).astimezone(TIMEZONE).strftime("%d.%m.%Y %H:%M"),
            last_seen_at=datetime.fromisoformat(last_seen_at).astimezone(TIMEZONE).strftime("%d.%m.%Y %H:%M"),
        )
    await edit_screen(callback, text, admin_directory_keyboard(callback.from_user.id, language, "admingroups", offset, count))
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminlist:"))
async def list_admin_appeals(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    filter_name, offset = parse_list_position(data.value)
    appeal, count = await get_admin_appeal_at(offset, filter_name)
    if appeal is None:
        text = translate("admin.empty_pending" if filter_name in {"pending", "new"} else "admin.empty", language)
        category = filter_name[:-4] if filter_name.endswith("_all") else filter_name
        if category in CATEGORIES:
            keyboard = admin_empty_category_keyboard(callback.from_user.id, language, filter_name)
        else:
            keyboard = admin_menu_keyboard(callback.from_user.id, language)
        await edit_screen(callback, text, keyboard)
    else:
        status = appeal_status(appeal, language, admin=True)
        created_at = datetime.fromisoformat(appeal.created_at).strftime("%d.%m.%Y %H:%M UTC")
        await edit_screen(
            callback,
            translate(
                "admin.list",
                language,
                number=appeal.id,
                user_id=appeal.user_id,
                category=appeal_category(appeal.category, language),
                status=status,
                created_at=created_at,
                position=offset + 1,
                count=count,
            ),
            admin_appeals_keyboard(callback.from_user.id, language, offset, count, appeal.id, filter_name),
        )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("admincats:"))
async def list_admin_categories(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, _ = authorized
    await edit_screen(
        callback,
        translate("admin.choose_category", language),
        admin_categories_keyboard(callback.from_user.id, language, await count_open_appeals_by_category()),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminappeal:"))
async def view_admin_appeal(callback: CallbackQuery) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    position = parse_appeal_position(data.value)
    appeal = await get_admin_appeal(position[0]) if position else None
    if appeal is None or position is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    _, filter_name, offset = position
    before_id = parse_appeal_before_id(data.value)
    messages = await get_appeal_messages(appeal.id, limit=9, before_id=before_id)
    dialog, oldest_shown_id, has_older = format_dialog_page(messages, language)
    await edit_screen(
        callback,
        admin_appeal_view_text(appeal, messages, language, dialog=dialog),
        admin_appeal_keyboard(
            callback.from_user.id,
            language,
            appeal.id,
            filter_name,
            offset,
            appeal.workflow_status != "closed",
            bool(await get_appeal_messages(appeal.id, limit=1, attachments_only=True)),
            older_before_id=oldest_shown_id if has_older else None,
            viewing_history=before_id is not None,
        ),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminreply:"))
async def request_admin_answer(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    if not data.value or not data.value.isdigit():
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    appeal = await get_admin_appeal(int(data.value))
    if appeal is None or appeal.workflow_status == "closed":
        await callback.answer(translate("admin.already_answered", language), show_alert=True)
        return
    prompt_message_id = await edit_screen(
        callback,
        translate("admin.answer_prompt", language, number=appeal.id, limit=MAX_ANSWER_LENGTH),
        admin_reply_templates_keyboard(callback.from_user.id, language, appeal.id),
    )
    await state.set_state(AdminState.waiting_for_answer)
    await state.set_data({
        "appeal_id": appeal.id, "prompt_message_id": prompt_message_id,
        "expected_update": appeal.updated_at, "user_id": appeal.user_id,
    })
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminquick:"))
async def choose_admin_quick_reply(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    parts = (data.value or "").split(".", maxsplit=1)
    if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in QUICK_REPLY_KEYS:
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    appeal_id, key = int(parts[0]), parts[1]
    draft = await current_admin_answer(callback, state, appeal_id)
    if draft is None:
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    recipient_language = await get_user_language(draft["user_id"]) if "user_id" in draft else language
    answer_text = translate(f"admin.quick_text_{key}", recipient_language)
    prompt_message_id = await edit_screen(
        callback,
        translate("admin.quick_preview", language, text=answer_text),
        admin_quick_preview_keyboard(callback.from_user.id, language, appeal_id),
    )
    await state.update_data(quick_text=answer_text, prompt_message_id=prompt_message_id)
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("adminquickedit:"))
async def edit_admin_quick_reply(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    draft = await current_admin_answer(callback, state, appeal_id)
    if draft is None or not draft.get("quick_text"):
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    prompt_message_id = await edit_screen(
        callback,
        translate("admin.quick_edit_prompt", language, text=draft["quick_text"], limit=MAX_ANSWER_LENGTH),
        admin_cancel_keyboard(callback.from_user.id, language, appeal_id),
    )
    await state.update_data(quick_text=None, prompt_message_id=prompt_message_id)
    await callback.answer()


async def review_changed_answer(bot: Bot, state: FSMContext, admin_id: int, language: str, appeal_id: int, text: str) -> bool:
    appeal = await get_admin_appeal(appeal_id)
    if appeal is None or appeal.workflow_status == "closed":
        return False
    messages = await get_appeal_messages(appeal_id, limit=9)
    preview = translate("admin.changed_draft", language, dialog=format_dialog(messages, language, 1800), text=text)
    prompt = await bot.send_message(admin_id, preview, reply_markup=admin_quick_preview_keyboard(admin_id, language, appeal_id))
    await state.update_data(expected_update=appeal.updated_at, quick_text=text, prompt_message_id=prompt.message_id, user_id=appeal.user_id)
    return True


@router.callback_query(lambda query: (query.data or "").startswith("adminquicksend:"))
async def send_admin_quick_reply(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    draft = await current_admin_answer(callback, state, appeal_id)
    answer_text = draft.get("quick_text") if draft else None
    if not isinstance(answer_text, str) or not answer_text or len(answer_text) > MAX_ANSWER_LENGTH:
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    version = draft.get("expected_update")
    appeal, notification_sent = await save_admin_answer(bot, appeal_id, answer_text, callback.from_user.id, version) if version else (None, False)
    if appeal is None and await review_changed_answer(bot, state, callback.from_user.id, language, appeal_id, answer_text):
        await callback.answer()
        return
    await state.clear()
    result_key = "admin.answer_saved" if notification_sent else "admin.answer_saved_no_notification"
    text = translate(result_key, language, number=appeal.id) if appeal else translate("admin.already_answered", language)
    await edit_screen(callback, text, admin_menu_keyboard(callback.from_user.id, language))
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("admincancel:"))
async def cancel_admin_answer(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    if await state.get_state() != AdminState.waiting_for_answer.state:
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    state_data = await state.get_data()
    if str(state_data.get("appeal_id")) != data.value or state_data.get("prompt_message_id") != callback.message.message_id:
        await callback.answer(translate("admin.answer_expired", language), show_alert=True)
        return
    await state.clear()
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    appeal = await get_admin_appeal(appeal_id)
    if appeal is None:
        await edit_screen(
            callback,
            translate("admin.menu", language, count=await count_pending_appeals()),
            admin_menu_keyboard(callback.from_user.id, language),
        )
    else:
        messages = await get_appeal_messages(appeal.id, limit=9)
        await edit_screen(
            callback,
            admin_appeal_view_text(appeal, messages, language),
            admin_appeal_keyboard(
                callback.from_user.id,
                language,
                appeal.id,
                "all",
                0,
                appeal.workflow_status != "closed",
                bool(await get_appeal_messages(appeal.id, limit=1, attachments_only=True)),
            ),
        )
    await callback.answer()


@router.message(AdminState.waiting_for_answer, F.text)
async def receive_admin_answer(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None or message.text is None:
        return
    language = await sync_user(message.from_user, private_chat=message.chat.type == "private")
    if message.chat.type != "private":
        await state.clear()
        await message.answer(translate("error.private_chat_only", language))
        return
    if message.from_user.id not in settings.admin_ids:
        await state.clear()
        await message.answer(translate("admin.denied", language))
        return
    answer_text = message.text.strip()
    if not answer_text:
        await message.answer(translate("admin.empty_answer", language))
        return
    if len(answer_text) > MAX_ANSWER_LENGTH:
        await message.answer(translate("admin.answer_too_long", language, limit=MAX_ANSWER_LENGTH))
        return
    state_data = await state.get_data()
    appeal_id = state_data.get("appeal_id")
    version = state_data.get("expected_update")
    appeal, notification_sent = None, False
    if isinstance(appeal_id, int):
        if version:
            appeal, notification_sent = await save_admin_answer(bot, appeal_id, answer_text, message.from_user.id, version)
        if appeal is None and await review_changed_answer(bot, state, message.from_user.id, language, appeal_id, answer_text):
            return
    await state.clear()
    if appeal is None:
        await message.answer(translate("admin.already_answered", language), reply_markup=admin_menu_keyboard(message.from_user.id, language))
        return
    prompt_message_id = state_data.get("prompt_message_id")
    if prompt_message_id:
        try:
            await bot.delete_message(message.chat.id, prompt_message_id)
        except TelegramBadRequest:
            pass
    result_key = "admin.answer_saved" if notification_sent else "admin.answer_saved_no_notification"
    await message.answer(
        translate(result_key, language, number=appeal.id),
        reply_markup=admin_menu_keyboard(message.from_user.id, language),
    )


@router.message(AdminState.waiting_for_answer)
async def reject_admin_attachment(message: Message) -> None:
    if message.from_user is not None:
        language = await sync_user(message.from_user, private_chat=message.chat.type == "private")
        key = "admin.text_only" if message.chat.type == "private" else "error.private_chat_only"
        await message.answer(translate(key, language))


@router.callback_query(lambda query: (query.data or "").startswith("adminclose:"))
async def close_admin_appeal(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    appeal = await close_appeal(appeal_id)
    if appeal is None:
        await callback.answer(translate("support.closed", language), show_alert=True)
        return
    record_event("appeal_closed", appeal_id=appeal.id, admin_id=callback.from_user.id, user_id=appeal.user_id, closed_by="admin", category=appeal.category)
    if await state.get_state() == AdminState.waiting_for_answer.state and (await state.get_data()).get("appeal_id") == appeal.id:
        await state.clear()
    try:
        user_language = await get_user_language(appeal.user_id)
        await bot.send_message(
            appeal.user_id,
            (
                translate("support.closed_by_admin", user_language, number=appeal.id)
                + "\n\n"
                + translate("support.rating_prompt", user_language, number=appeal.id)
            ),
            reply_markup=rating_keyboard(appeal.user_id, appeal.id, user_language),
        )
    except Exception:
        logger.exception("Не удалось уведомить пользователя %s о закрытии обращения %s", appeal.user_id, appeal.id)
    await edit_screen(
        callback,
        translate("admin.menu", language, count=await count_pending_appeals()),
        admin_menu_keyboard(callback.from_user.id, language),
    )
    await callback.answer(translate("admin.closed", language))


@router.callback_query(lambda query: (query.data or "").startswith("adminfiles:"))
async def send_admin_attachments(callback: CallbackQuery, bot: Bot) -> None:
    authorized = await authorize_admin(callback)
    if authorized is None:
        return
    language, data = authorized
    request = parse_attachments_request(data.value)
    if request is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    appeal_id, before_id = request
    appeal = await get_admin_appeal(appeal_id)
    if appeal is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    fetched = await get_appeal_messages(appeal.id, limit=ATTACHMENTS_PAGE_SIZE + 1, attachments_only=True, before_id=before_id)
    if not fetched:
        await callback.answer(translate("support.attachments_none", language))
        return
    has_more = len(fetched) > ATTACHMENTS_PAGE_SIZE
    batch = fetched[1:] if has_more else fetched
    await callback.answer(translate("support.attachments_sending", language))
    sent, failed = await send_attachments(bot, callback.from_user.id, batch)
    if failed:
        await bot.send_message(
            callback.from_user.id,
            translate("support.attachments_partial", language, count=sent, failed=failed),
        )
    if has_more:
        await bot.send_message(
            callback.from_user.id,
            translate("support.attachments_more_prompt", language, number=appeal.id),
            reply_markup=attachments_more_keyboard(callback.from_user.id, appeal.id, batch[0].id, language, action="adminfiles"),
        )
