"""
bot.py — точка входа. Запускает ДВА бота параллельно через asyncio.

Handlers:
  /start                → engine.execute_start()
  callback_query        → engine.handle_callback()
  text message          → пробуем как триггер; если от ADMIN — broadcast
  медиа от ADMIN        → broadcast
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from config import get_settings
import db
from engine import FunnelEngine
from scheduler import Scheduler
from broadcast import broadcast_message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Global state
# ---------------------------------------------------------------------------

settings = get_settings()
logging.getLogger().setLevel(settings.LOG_LEVEL)

engine = FunnelEngine(settings.FUNNEL_JSON_PATH)
scheduler: Optional[Scheduler] = None

# Карта: {bot_token: bot_name}
BOT_CONFIGS = {
    settings.BOT_TOKEN_1: "tg_prs_1bot",
    settings.BOT_TOKEN_2: "ai_prs_bot",
}

# Инстансы ботов
bots: dict[str, Bot] = {}


# ---------------------------------------------------------------------------
# Handler factory — создаём handlers для каждого бота
# ---------------------------------------------------------------------------

def _user_meta(src) -> dict:
    """Достаёт username/имя из Message или CallbackQuery (для подстановки #{message_from*})."""
    u = getattr(src, "from_user", None)
    if not u:
        return {}
    return {"username": u.username or "", "name": u.full_name or ""}


def make_dispatcher(bot_name: str) -> Dispatcher:
    dp = Dispatcher()

    @dp.message(Command("start"))
    async def cmd_start(msg: Message) -> None:
        user_id = msg.from_user.id
        user_name = msg.from_user.full_name if msg.from_user else None
        # Deep-link payload: "/start ca30min" → запускаем цепочку по кодовому слову
        # (так работает ai_prs_bot — у него нет голого /start, только теги).
        parts = (msg.text or "").split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        meta = _user_meta(msg)
        logger.info("/start from %s (bot=%s) payload=%r", user_id, bot_name, payload)
        try:
            if payload:
                handled = await engine.execute_trigger(bot_name, user_id, payload, user_name=user_name, user_meta=meta)
                if handled:
                    return
                logger.info("No chain for start payload %r (bot=%s) — fallback to /start", payload, bot_name)
            await engine.execute_start(bot_name, user_id, user_name=user_name, user_meta=meta)
        except Exception as e:
            logger.error("execute_start failed for %s: %s", user_id, e, exc_info=True)

    @dp.callback_query()
    async def on_callback(cq: CallbackQuery) -> None:
        user_id = cq.from_user.id
        data = cq.data or ""
        logger.info("Callback %r from %s (bot=%s)", data, user_id, bot_name)
        # ВАЖНО: answerCallbackQuery можно вызвать ТОЛЬКО ОДИН раз на callback.
        # Поэтому НЕ отвечаем заранее — движок сам ответит url-редиректом или алертом.
        try:
            await engine.handle_callback(bot_name, user_id, data, cq=cq, user_meta=_user_meta(cq))
        except Exception as e:
            logger.error("handle_callback failed for %s data=%r: %s", user_id, data, e, exc_info=True)
        # Если движок не ответил на callback (обычная кнопка воронки) — убираем часики.
        # Если уже ответил (url/alert) — повторный вызов упадёт, молча игнорируем.
        try:
            await cq.answer()
        except Exception:
            pass

    # === РАССЫЛКА ВРЕМЕННО ОТКЛЮЧЕНА (по просьбе Андрея, 2026-06-24) ===
    # Чтобы вернуть — раскомментируй блок ниже. Тогда рассылка сработает ТОЛЬКО
    # на ПЕРЕСЛАННОЕ боту сообщение (форвард), обычный текст идёт в воронку.
    #
    # @dp.message(F.from_user.id == settings.ADMIN_TELEGRAM_ID, F.forward_origin)
    # async def on_admin_message(msg: Message) -> None:
    #     logger.info("Admin broadcast (forwarded) from %s (bot=%s)", msg.from_user.id, bot_name)
    #     result = await broadcast_message(bots, msg, rate=settings.BROADCAST_RATE)
    #     report = (
    #         f"Рассылка завершена:\n"
    #         f"  Всего: {result.total}\n"
    #         f"  Отправлено: {result.sent}\n"
    #         f"  Ошибок: {result.errors}\n"
    #         f"  Заблокировали бота: {result.blocked}"
    #     )
    #     try:
    #         await msg.reply(report)
    #     except Exception as e:
    #         logger.warning("Failed to send broadcast report: %s", e)

    @dp.message()
    async def on_text(msg: Message) -> None:
        """Текстовое сообщение от обычного пользователя — пробуем как триггер."""
        user_id = msg.from_user.id
        text = (msg.text or "").strip()
        if not text:
            return
        logger.debug("Text from %s: %r (bot=%s)", user_id, text, bot_name)
        try:
            handled = await engine.execute_trigger(bot_name, user_id, text, user_name=msg.from_user.full_name, user_meta=_user_meta(msg))
            if not handled:
                logger.debug("No trigger for text %r from %s", text, user_id)
        except Exception as e:
            logger.error("execute_trigger failed user=%s text=%r: %s", user_id, text, e, exc_info=True)

    return dp


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

async def run_bot(token: str, bot_name: str) -> None:
    """Запускает один бот (polling)."""
    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bots[bot_name] = bot
    engine.register_bot(bot_name, bot)

    dp = make_dispatcher(bot_name)
    logger.info("Starting bot %s", bot_name)
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await bot.session.close()


async def main() -> None:
    # Подключаем SQLite БД
    db.init_db_path(settings.SQLITE_PATH)
    await db.apply_schema()
    logger.info("DB ready: %s", settings.SQLITE_PATH)

    # Загружаем воронку
    engine.load()

    # Запускаем scheduler
    global scheduler
    scheduler = Scheduler(engine, interval_seconds=settings.SCHEDULER_INTERVAL)
    scheduler.start()

    # Запускаем два бота параллельно
    try:
        await asyncio.gather(
            run_bot(settings.BOT_TOKEN_1, "tg_prs_1bot"),
            run_bot(settings.BOT_TOKEN_2, "ai_prs_bot"),
        )
    finally:
        if scheduler:
            await scheduler.stop()
        logger.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(main())
