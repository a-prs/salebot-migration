"""Разово: ставит inline-кнопку под пост канала через @ai_prs_bot.
Usage: python set_button.py <channel_id> <message_id> <text> <callback_data>
"""
import asyncio, sys
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from config import get_settings


async def main(chat_id: int, message_id: int, text: str, cb: str) -> None:
    s = get_settings()
    bot = Bot(s.BOT_TOKEN_2)  # ai_prs_bot
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=cb)]])
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=kb)
        print(f"OK: кнопка '{text}' (callback={cb}) под постом {chat_id}/{message_id}")
    except Exception as e:
        print(f"FAIL: {e}")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]))
