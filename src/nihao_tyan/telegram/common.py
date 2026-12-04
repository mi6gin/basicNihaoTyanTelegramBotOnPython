import asyncio
from collections.abc import Sequence

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, User

from nihao_tyan.i18n import telegram_language, translate
from nihao_tyan.storage.models import AppealMessage
from nihao_tyan.storage.users import save_user
from nihao_tyan.telegram.callbacks import Callback

ATTACHMENT_SEND_INTERVAL_SECONDS = 0.05


async def sync_user(user: User, *, private_chat: bool = False) -> str:
    return await save_user(
        telegram_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        initial_language=telegram_language(user.language_code),
        private_chat=private_chat,
    )


async def authorize_callback(callback: CallbackQuery, *, allow_group: bool = False) -> tuple[str, Callback] | None:
    is_private = isinstance(callback.message, Message) and callback.message.chat.type == "private"
    language = await sync_user(callback.from_user, private_chat=is_private)
    data = Callback.unpack(callback.data)
    if data is None or data.owner_id != callback.from_user.id:
        await callback.answer(translate("error.foreign_menu", language), show_alert=True)
        return None
    if not isinstance(callback.message, Message):
        await callback.answer(translate("error.private_chat_only", language), show_alert=True)
        return None
    chat_type = callback.message.chat.type
    if chat_type != "private" and not (
        allow_group and chat_type in {"group", "supergroup"} and data.action in {"main", "language", "setlang"}
    ):
        await callback.answer(translate("error.private_chat_only", language), show_alert=True)
        return None
    return language, data


async def edit_screen(
    callback: CallbackQuery,
    screen_text: str,
    keyboard: InlineKeyboardMarkup,
) -> int | None:
    if not isinstance(callback.message, Message):
        return None
    try:
        edited = await callback.message.edit_text(screen_text, reply_markup=keyboard)
        return edited.message_id
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            sent = await callback.message.answer(screen_text, reply_markup=keyboard)
            return sent.message_id
        return callback.message.message_id


async def send_attachment(bot: Bot, chat_id: int, content_type: str, file_id: str | None, caption: str | None = None) -> None:
    if not file_id:
        return
    if caption and len(caption) > 1024:
        caption = caption[:1023] + "…"
    if content_type == "photo":
        await bot.send_photo(chat_id, file_id, caption=caption)
    elif content_type == "document":
        await bot.send_document(chat_id, file_id, caption=caption)


async def send_attachments(bot: Bot, chat_id: int, attachments: Sequence[AppealMessage]) -> tuple[int, int]:
    sent = 0
    failed = 0
    for index, item in enumerate(attachments):
        for attempt in range(3):
            try:
                await send_attachment(bot, chat_id, item.content_type, item.file_id, item.text)
                sent += 1
                break
            except TelegramRetryAfter as error:
                if attempt == 2:
                    failed += 1
                    break
                await asyncio.sleep(error.retry_after + 1)
            except TelegramAPIError:
                failed += 1
                break
        if index + 1 < len(attachments) and ATTACHMENT_SEND_INTERVAL_SECONDS > 0:
            await asyncio.sleep(ATTACHMENT_SEND_INTERVAL_SECONDS)
    return sent, failed


def parse_attachments_request(value: str | None) -> tuple[int, int | None] | None:
    parts = (value or "").split(".", maxsplit=1)
    if not parts or not parts[0].isdigit():
        return None
    if len(parts) == 1:
        return int(parts[0]), None
    if not parts[1].isdigit():
        return None
    return int(parts[0]), int(parts[1])
