from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from nihao_tyan.i18n import translate
from nihao_tyan.telegram.common import sync_user

router = Router(name="help_command")


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    if message.from_user is None:
        return
    language = await sync_user(message.from_user, private_chat=message.chat.type == "private")
    await message.answer(translate("help.text", language))
