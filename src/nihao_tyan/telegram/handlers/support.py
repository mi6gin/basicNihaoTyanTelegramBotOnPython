import logging
from datetime import datetime

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from nihao_tyan.config import settings
from nihao_tyan.i18n import translate
from nihao_tyan.services.activity_log import record_event
from nihao_tyan.storage.appeals import (
    add_user_message,
    close_appeal,
    create_appeal,
    get_appeal,
    get_appeal_at,
    get_appeal_messages,
    get_appeal_offset,
    rate_closed_appeal,
)
from nihao_tyan.storage.users import get_user_language
from nihao_tyan.telegram.common import authorize_callback, edit_screen, parse_attachments_request, send_attachment, send_attachments, sync_user
from nihao_tyan.telegram.constants import ATTACHMENTS_PAGE_SIZE, CATEGORIES, MAX_APPEAL_LENGTH
from nihao_tyan.telegram.keyboards.admin import admin_notice_keyboard
from nihao_tyan.telegram.keyboards.support import (
    appeal_keyboard,
    appeals_keyboard,
    attachments_more_keyboard,
    cancel_keyboard,
    category_keyboard,
    created_keyboard,
    rating_keyboard,
    support_keyboard,
)
from nihao_tyan.telegram.presentation import appeal_category, appeal_status, format_dialog, format_dialog_page
from nihao_tyan.telegram.states import SupportState

logger = logging.getLogger(__name__)
router = Router(name="support")


def message_content(message: Message, language: str) -> tuple[str, str, str | None, str | None] | None:
    if message.text is not None:
        return message.text.strip(), "text", None, None
    if message.photo:
        return (message.caption or translate("attachment.photo", language)).strip(), "photo", message.photo[-1].file_id, None
    if message.document:
        file_name = message.document.file_name or translate("attachment.document", language)
        return (message.caption or file_name).strip(), "document", message.document.file_id, file_name
    return None


@router.callback_query(lambda query: (query.data or "").startswith("support:"))
async def open_support(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, _ = authorized
    await state.clear()
    await edit_screen(callback, translate("support.menu", language), support_keyboard(callback.from_user.id, language))
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("appeals:"))
async def list_appeals(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    await state.clear()
    offset = int(data.value) if data.value and data.value.isdigit() else 0
    appeal, count = await get_appeal_at(callback.from_user.id, offset)
    if appeal is None:
        await edit_screen(callback, translate("support.empty", language), support_keyboard(callback.from_user.id, language))
    else:
        status = appeal_status(appeal, language)
        created_at = datetime.fromisoformat(appeal.created_at).strftime("%d.%m.%Y %H:%M UTC")
        await edit_screen(
            callback,
            translate(
                "support.list",
                language,
                number=appeal.id,
                category=appeal_category(appeal.category, language),
                status=status,
                created_at=created_at,
            ),
            appeals_keyboard(callback.from_user.id, language, offset, count, appeal.id),
        )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("appeal:"))
async def view_appeal(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    await state.clear()
    request = parse_attachments_request(data.value)
    if request is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    appeal_id, before_id = request
    appeal = await get_appeal(callback.from_user.id, appeal_id)
    offset = await get_appeal_offset(callback.from_user.id, appeal_id)
    if appeal is None or offset is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    status = appeal_status(appeal, language)
    messages = await get_appeal_messages(appeal.id, limit=9, before_id=before_id)
    dialog, oldest_shown_id, has_older = format_dialog_page(messages, language)
    await edit_screen(
        callback,
        translate(
            "support.view",
            language,
            number=appeal.id,
            category=appeal_category(appeal.category, language),
            dialog=dialog,
            status=status,
        ),
        appeal_keyboard(
            callback.from_user.id,
            language,
            offset,
            appeal.id,
            appeal.workflow_status == "closed",
            bool(await get_appeal_messages(appeal.id, limit=1, attachments_only=True)),
            older_before_id=oldest_shown_id if has_older else None,
            viewing_history=before_id is not None,
        ),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("report:"))
async def request_appeal_text(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, _ = authorized
    await state.clear()
    prompt_message_id = await edit_screen(
        callback,
        translate("support.choose_category", language),
        category_keyboard(callback.from_user.id, language),
    )
    await state.set_state(SupportState.waiting_for_category)
    await state.update_data(prompt_message_id=prompt_message_id)
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("category:"))
async def choose_appeal_category(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    state_data = await state.get_data()
    if await state.get_state() != SupportState.waiting_for_category.state or state_data.get("prompt_message_id") != callback.message.message_id:
        await callback.answer(translate("support.expired", language), show_alert=True)
        return
    if data.value not in CATEGORIES:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    prompt_message_id = await edit_screen(
        callback,
        translate("support.prompt", language, category=appeal_category(data.value, language), limit=MAX_APPEAL_LENGTH),
        cancel_keyboard(callback.from_user.id, language),
    )
    await state.set_state(SupportState.waiting_for_text)
    await state.update_data(
        category=data.value,
        prompt_message_id=prompt_message_id,
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("cancel:"))
async def cancel_appeal(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, _ = authorized
    state_data = await state.get_data()
    if await state.get_state() not in {
        SupportState.waiting_for_category.state,
        SupportState.waiting_for_text.state,
        SupportState.waiting_for_followup.state,
    } or state_data.get("prompt_message_id") != callback.message.message_id:
        await callback.answer(translate("support.expired", language), show_alert=True)
        return
    await state.clear()
    await edit_screen(callback, translate("support.menu", language), support_keyboard(callback.from_user.id, language))
    await callback.answer()


@router.message(SupportState.waiting_for_text)
async def receive_appeal(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    language = await sync_user(message.from_user, private_chat=message.chat.type == "private")
    if message.chat.type != "private":
        await state.clear()
        await message.answer(translate("error.private_chat_only", language))
        return
    content = message_content(message, language)
    if content is None:
        await message.answer(translate("support.unsupported_attachment", language))
        return
    appeal_text, content_type, file_id, file_name = content
    if not appeal_text:
        await message.answer(translate("support.empty_text", language))
        return
    if len(appeal_text) > MAX_APPEAL_LENGTH:
        await message.answer(translate("support.too_long", language, limit=MAX_APPEAL_LENGTH))
        return
    state_data = await state.get_data()
    category = state_data.get("category")
    if category not in CATEGORIES:
        await state.clear()
        await message.answer(translate("support.choose_category_again", language), reply_markup=support_keyboard(message.from_user.id, language))
        return
    appeal_id = await create_appeal(message.from_user.id, appeal_text, content_type, file_id, file_name, category)
    record_event("appeal_created", appeal_id=appeal_id, user_id=message.from_user.id, category=category, content_type=content_type)
    await state.clear()
    prompt_message_id = state_data.get("prompt_message_id")
    if prompt_message_id:
        try:
            await bot.delete_message(message.chat.id, prompt_message_id)
        except TelegramBadRequest:
            pass
    await message.answer(
        translate("support.created", language, number=appeal_id, category=appeal_category(category, language)),
        reply_markup=created_keyboard(message.from_user.id, language),
    )
    full_name = " ".join(filter(None, [message.from_user.first_name, message.from_user.last_name]))
    username = f"@{message.from_user.username}" if message.from_user.username else "—"
    for admin_id in settings.admin_ids:
        try:
            admin_language = await get_user_language(admin_id)
            await bot.send_message(
                admin_id,
                translate(
                    "support.admin_notice",
                    admin_language,
                    number=appeal_id,
                    name=full_name,
                    user_id=message.from_user.id,
                    username=username,
                    text=appeal_text,
                    category=appeal_category(category, admin_language),
                ),
                reply_markup=admin_notice_keyboard(admin_id, appeal_id, admin_language),
            )
            await send_attachment(bot, admin_id, content_type, file_id)
        except Exception:
            logger.exception("Не удалось уведомить администратора %s об обращении %s", admin_id, appeal_id)


@router.callback_query(lambda query: (query.data or "").startswith("addmsg:"))
async def request_followup(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    appeal = await get_appeal(callback.from_user.id, appeal_id)
    if appeal is None or appeal.workflow_status == "closed":
        await callback.answer(translate("support.closed", language), show_alert=True)
        return
    prompt_message_id = await edit_screen(
        callback,
        translate("support.followup_prompt", language, number=appeal.id, limit=MAX_APPEAL_LENGTH),
        cancel_keyboard(callback.from_user.id, language),
    )
    await state.set_state(SupportState.waiting_for_followup)
    await state.update_data(appeal_id=appeal.id, prompt_message_id=prompt_message_id)
    await callback.answer()


@router.message(SupportState.waiting_for_followup)
async def receive_followup(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    language = await sync_user(message.from_user, private_chat=message.chat.type == "private")
    if message.chat.type != "private":
        await state.clear()
        await message.answer(translate("error.private_chat_only", language))
        return
    content = message_content(message, language)
    if content is None:
        await message.answer(translate("support.unsupported_attachment", language))
        return
    text, content_type, file_id, file_name = content
    if not text:
        await message.answer(translate("support.empty_text", language))
        return
    if len(text) > MAX_APPEAL_LENGTH:
        await message.answer(translate("support.too_long", language, limit=MAX_APPEAL_LENGTH))
        return
    state_data = await state.get_data()
    appeal_id = state_data.get("appeal_id")
    appeal = await add_user_message(message.from_user.id, appeal_id, text, content_type, file_id, file_name) if isinstance(appeal_id, int) else None
    if appeal is None:
        await state.clear()
        await message.answer(translate("support.closed", language), reply_markup=support_keyboard(message.from_user.id, language))
        return
    record_event("appeal_followup", appeal_id=appeal.id, user_id=message.from_user.id, category=appeal.category, content_type=content_type)
    await state.clear()
    prompt_message_id = state_data.get("prompt_message_id")
    if prompt_message_id:
        try:
            await bot.delete_message(message.chat.id, prompt_message_id)
        except TelegramBadRequest:
            pass
    await message.answer(
        translate("support.followup_saved", language, number=appeal.id),
        reply_markup=created_keyboard(message.from_user.id, language),
    )
    for admin_id in settings.admin_ids:
        try:
            admin_language = await get_user_language(admin_id)
            await bot.send_message(
                admin_id,
                translate("support.admin_followup", admin_language, number=appeal.id, user_id=appeal.user_id, text=text),
                reply_markup=admin_notice_keyboard(admin_id, appeal.id, admin_language),
            )
            await send_attachment(bot, admin_id, content_type, file_id)
        except Exception:
            logger.exception("Не удалось уведомить администратора %s о дополнении обращения %s", admin_id, appeal.id)


@router.callback_query(lambda query: (query.data or "").startswith("closeappeal:"))
async def close_user_appeal(callback: CallbackQuery, state: FSMContext) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    appeal_id = int(data.value) if data.value and data.value.isdigit() else 0
    appeal = await close_appeal(appeal_id, user_id=callback.from_user.id)
    if appeal is None:
        await callback.answer(translate("support.closed", language), show_alert=True)
        return
    record_event("appeal_closed", appeal_id=appeal.id, user_id=callback.from_user.id, closed_by="user", category=appeal.category)
    if await state.get_state() == SupportState.waiting_for_followup.state and (await state.get_data()).get("appeal_id") == appeal.id:
        await state.clear()
    offset = await get_appeal_offset(callback.from_user.id, appeal.id)
    messages = await get_appeal_messages(appeal.id, limit=9)
    dialog = format_dialog(messages, language)
    await edit_screen(
        callback,
        translate(
            "support.view",
            language,
            number=appeal.id,
            category=appeal_category(appeal.category, language),
            dialog=dialog,
            status=appeal_status(appeal, language),
        ),
        appeal_keyboard(
            callback.from_user.id,
            language,
            offset or 0,
            appeal.id,
            True,
            bool(await get_appeal_messages(appeal.id, limit=1, attachments_only=True)),
        ),
    )
    await callback.answer(translate("support.closed_success", language))
    await callback.message.answer(
        translate("support.rating_prompt", language, number=appeal.id),
        reply_markup=rating_keyboard(callback.from_user.id, appeal.id, language),
    )


@router.callback_query(lambda query: (query.data or "").startswith("rateappeal:"))
async def rate_user_appeal(callback: CallbackQuery) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    parts = (data.value or "").split(".", maxsplit=1)
    if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in {"1", "-1"}:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    appeal_id, rating = int(parts[0]), int(parts[1])
    appeal = await rate_closed_appeal(callback.from_user.id, appeal_id, rating)
    if appeal is None:
        await callback.answer(translate("support.rating_unavailable", language), show_alert=True)
        return
    record_event("appeal_rated", appeal_id=appeal.id, user_id=appeal.user_id, rating=rating)
    await edit_screen(
        callback,
        translate("support.rating_thanks", language),
        created_keyboard(callback.from_user.id, language),
    )
    await callback.answer()


@router.callback_query(lambda query: (query.data or "").startswith("files:"))
async def send_user_attachments(callback: CallbackQuery, bot: Bot) -> None:
    authorized = await authorize_callback(callback)
    if authorized is None:
        return
    language, data = authorized
    request = parse_attachments_request(data.value)
    if request is None:
        await callback.answer(translate("error.not_found", language), show_alert=True)
        return
    appeal_id, before_id = request
    appeal = await get_appeal(callback.from_user.id, appeal_id)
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
            reply_markup=attachments_more_keyboard(callback.from_user.id, appeal.id, batch[0].id, language, action="files"),
        )
