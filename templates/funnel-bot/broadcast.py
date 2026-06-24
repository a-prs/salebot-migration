"""
broadcast.py — рассылка сообщений от ADMIN_TELEGRAM_ID всем активным подписчикам.

Логика:
  - Любое сообщение от ADMIN_TELEGRAM_ID (форвард или обычное) → рассылка
  - Тип сохраняется: текст→текст, фото+caption→фото+caption, видео, документ, аудио
  - Батчи по 29 сообщений/сек (лимит TG ≈ 30/сек)
  - После рассылки: статус в ответ (отправлено/ошибок)
  - Каналы и группы (отрицательный tg_user_id) — автоматически исключаются
  - TEST_CHANNEL_ID: если задан в конфиге, сначала шлёт туда (тест), потом пишет
    "Ответь /broadcast_confirm для отправки всем <N> подписчикам"
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional, TYPE_CHECKING

from aiogram import Bot
from aiogram.types import Message

import db

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

BROADCAST_RATE = 29  # сообщений в секунду


@dataclass
class BroadcastResult:
    total: int
    sent: int
    errors: int
    blocked: int


async def broadcast_message(
    bots: dict[str, Bot],
    admin_message: Message,
    rate: int = BROADCAST_RATE,
) -> BroadcastResult:
    """
    Разослать сообщение от администратора всем активным подписчикам.
    bots: {bot_name: Bot instance}
    """
    subscribers = await db.get_active_subscribers()
    total = len(subscribers)
    sent = 0
    errors = 0
    blocked_count = 0

    from config import get_settings
    cfg = get_settings()
    excluded = cfg.excluded_chat_ids_set

    # Фильтр 1: каналы/группы (отрицательный ID) — исключаем
    # Фильтр 2: явно указанные EXCLUDED_CHAT_IDS — исключаем
    subscribers = [
        s for s in subscribers
        if s["tg_user_id"] > 0 and s["tg_user_id"] not in excluded
    ]
    total = len(subscribers)
    logger.info("Broadcast started: %d real subscribers (channels/groups excluded)", total)

    # Группируем по боту
    by_bot: dict[str, list[dict]] = {}
    for sub in subscribers:
        by_bot.setdefault(sub["bot"], []).append(sub)

    for bot_name, subs in by_bot.items():
        bot = bots.get(bot_name)
        if bot is None:
            logger.warning("Broadcast: no bot instance for %s, skipping %d subs", bot_name, len(subs))
            errors += len(subs)
            continue

        batch_count = 0
        for sub in subs:
            tg_user_id = sub["tg_user_id"]
            ok, is_blocked = await _send_one(bot, tg_user_id, admin_message)
            if ok:
                sent += 1
            elif is_blocked:
                blocked_count += 1
                await db.mark_subscriber_blocked(bot_name, tg_user_id)
            else:
                errors += 1

            batch_count += 1
            if batch_count >= rate:
                # Ждём 1 секунду после каждых `rate` сообщений
                await asyncio.sleep(1)
                batch_count = 0

    logger.info(
        "Broadcast done: total=%d sent=%d errors=%d blocked=%d",
        total, sent, errors, blocked_count,
    )
    return BroadcastResult(total=total, sent=sent, errors=errors, blocked=blocked_count)


async def _send_one(bot: Bot, tg_user_id: int, msg: Message) -> tuple[bool, bool]:
    """
    Отправить одно сообщение пользователю.
    Возвращает (ok, is_blocked).
    """
    try:
        if msg.photo:
            # Берём наибольшее фото
            photo = msg.photo[-1]
            await bot.send_photo(
                tg_user_id,
                photo.file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities,
            )
        elif msg.video:
            await bot.send_video(
                tg_user_id,
                msg.video.file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities,
            )
        elif msg.document:
            await bot.send_document(
                tg_user_id,
                msg.document.file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities,
            )
        elif msg.audio:
            await bot.send_audio(
                tg_user_id,
                msg.audio.file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities,
            )
        elif msg.voice:
            await bot.send_voice(
                tg_user_id,
                msg.voice.file_id,
                caption=msg.caption,
            )
        elif msg.sticker:
            await bot.send_sticker(tg_user_id, msg.sticker.file_id)
        elif msg.text:
            await bot.send_message(
                tg_user_id,
                msg.text,
                entities=msg.entities,
            )
        else:
            logger.debug("Broadcast: unsupported message type from admin, skip user %s", tg_user_id)
            return False, False

        return True, False

    except Exception as e:
        err_str = str(e).lower()
        if "blocked" in err_str or "bot was blocked" in err_str or "user is deactivated" in err_str:
            logger.debug("User %s blocked the bot: %s", tg_user_id, e)
            return False, True
        logger.warning("Broadcast send failed to %s: %s", tg_user_id, e)
        return False, False
