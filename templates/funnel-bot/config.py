"""
config.py — загрузка конфига из .env через pydantic-settings.
Путь к .env берётся из переменной окружения FUNNEL_ENV_FILE,
по умолчанию — /home/office/multi2/orchestrator/.claude/funnels-work/.env
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_DEFAULT_ENV = Path("/home/office/multi2/orchestrator/.claude/funnels-work/.env")
_DEFAULT_FUNNEL_JSON = Path("/home/office/multi2/orchestrator/.claude/funnels-work/funnel-528032.json")


class Settings(BaseSettings):
    BOT_TOKEN_1: str
    BOT_TOKEN_2: str
    ADMIN_TELEGRAM_ID: int
    FUNNEL_JSON_PATH: str = str(_DEFAULT_FUNNEL_JSON)
    SQLITE_PATH: str = str(Path("/home/office/multi2/orchestrator/.claude/funnels-work/engine/engine.db"))

    # Опциональные параметры
    CHANNEL_ID: Optional[int] = None          # telegram channel for subscription check gate
    EXCLUDED_CHAT_IDS: str = ""               # каналы/чаты исключённые из рассылок (через запятую: -100xxx,-100yyy)

    @property
    def excluded_chat_ids_set(self) -> set[int]:
        if not self.EXCLUDED_CHAT_IDS.strip():
            return set()
        return {int(x.strip()) for x in self.EXCLUDED_CHAT_IDS.split(",") if x.strip()}
    BROADCAST_RATE: int = 29                   # messages per second limit
    SCHEDULER_INTERVAL: int = 30              # seconds between scheduler polls
    LOG_LEVEL: str = "INFO"

    model_config = SettingsConfigDict(
        env_file=os.environ.get("FUNNEL_ENV_FILE", str(_DEFAULT_ENV)),
        env_file_encoding="utf-8",
        extra="ignore",
    )



def get_settings() -> Settings:
    return Settings()
