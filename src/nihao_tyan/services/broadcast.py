"""Deliver administrator broadcasts to known bot users at a moderate rate."""

import asyncio
import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup

from nihao_tyan.services.activity_log import record_event
from nihao_tyan.storage.broadcasts import get_pending_broadcast_recipients, record_broadcast_delivery
from nihao_tyan.storage.users import get_broadcast_recipients

logger = logging.getLogger(__name__)
broadcast_lock = asyncio.Lock()
active_broadcast_tasks: set[asyncio.Task[None]] = set()
SEND_INTERVAL_SECONDS = 0.1


def track_broadcast_task(task: asyncio.Task[None]) -> asyncio.Task[None]:
    active_broadcast_tasks.add(task)
    task.add_done_callback(active_broadcast_tasks.discard)
    return task


async def cancel_active_broadcasts() -> None:
    tasks = tuple(active_broadcast_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class BroadcastResult:
    sent: int
    unavailable: int
    failed: int


async def recipient_batches(through_id: int, explicit_ids: tuple[int, ...] | None):
    if explicit_ids is not None:
        for offset in range(0, len(explicit_ids), 200):
            yield explicit_ids[offset : offset + 200]
        return
    last_id = 0
    while recipients := await get_broadcast_recipients(last_id, through_id):
        yield recipients
        last_id = recipients[-1]


async def pending_recipient_batches(broadcast_id: int):
    last_id = 0
    while recipients := await get_pending_broadcast_recipients(broadcast_id, last_id):
        yield recipients
        last_id = recipients[-1]


async def collect_recipient_ids(through_id: int, explicit_ids: tuple[int, ...] | None) -> list[int]:
    if explicit_ids is not None:
        return list(explicit_ids)
    collected: list[int] = []
    async for batch in recipient_batches(through_id, None):
        collected.extend(batch)
    return collected


async def deliver_broadcast(
    bot: Bot,
    admin_id: int,
    kind: str,
    text: str,
    through_id: int,
    target_count: int,
    audience: str,
    explicit_ids: tuple[int, ...] | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    broadcast_id: int | None = None,
) -> BroadcastResult:
    sent = unavailable = failed = 0
    record_event(
        "broadcast_started",
        admin_id=admin_id,
        kind=kind,
        audience=audience,
        recipients=target_count,
        broadcast_id=broadcast_id,
    )
    batches = pending_recipient_batches(broadcast_id) if broadcast_id is not None else recipient_batches(through_id, explicit_ids)
    async for recipients in batches:
        for user_id in recipients:
            outcome = "failed"
            for attempt in range(3):
                try:
                    await bot.send_message(user_id, text, reply_markup=reply_markup)
                    sent += 1
                    outcome = "sent"
                    break
                except TelegramRetryAfter as error:
                    if attempt == 2:
                        failed += 1
                        outcome = "failed"
                        logger.warning("Рассылка: превышен лимит при отправке пользователю %s", user_id)
                        break
                    await asyncio.sleep(error.retry_after + 1)
                except TelegramForbiddenError:
                    unavailable += 1
                    outcome = "unavailable"
                    break
                except TelegramBadRequest as error:
                    if error.message.lower().removeprefix("bad request: ") == "chat not found":
                        unavailable += 1
                        outcome = "unavailable"
                    else:
                        failed += 1
                        outcome = "failed"
                        logger.warning("Broadcast rejected for user %s: %s", user_id, error)
                    break
                except TelegramAPIError as error:
                    failed += 1
                    outcome = "failed"
                    logger.warning("Рассылка: не удалось отправить пользователю %s: %s", user_id, error)
                    break
            if broadcast_id is not None:
                await record_broadcast_delivery(broadcast_id, user_id, outcome)
            await asyncio.sleep(SEND_INTERVAL_SECONDS)
    result = BroadcastResult(sent=sent, unavailable=unavailable, failed=failed)
    record_event(
        "broadcast_finished",
        admin_id=admin_id,
        kind=kind,
        audience=audience,
        sent=result.sent,
        unavailable=result.unavailable,
        failed=result.failed,
        broadcast_id=broadcast_id,
    )
    return result
