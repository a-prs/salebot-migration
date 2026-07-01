"""Разовый скрипт: получить chat_id канала по юзернейму через @ai_prs_bot."""
import asyncio, sys
from aiogram import Bot
from config import get_settings


async def main(username: str) -> None:
    s = get_settings()
    bot = Bot(s.BOT_TOKEN_2)  # ai_prs_bot
    try:
        chat = await bot.get_chat(username)
        print(f"id={chat.id}  type={chat.type}  title={chat.title!r}")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "@ai_prs"))
