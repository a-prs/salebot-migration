"""
scheduler.py — дрип-планировщик.

Каждые SCHEDULER_INTERVAL секунд (default 30) проверяет scheduled_step WHERE
perform_at <= now() AND state='pending', исполняет шаги через FunnelEngine.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import db

if TYPE_CHECKING:
    from engine import FunnelEngine

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, engine: "FunnelEngine", interval_seconds: int = 30) -> None:
        self._engine = engine
        self._interval = interval_seconds
        self._running = False
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="scheduler")
        logger.info("Scheduler started (interval=%ss)", self._interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Scheduler stopped")

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick()
            except Exception as e:
                logger.error("Scheduler tick error: %s", e, exc_info=True)
            await asyncio.sleep(self._interval)

    async def _tick(self) -> None:
        steps = await db.get_due_steps()
        if not steps:
            return

        logger.info("Scheduler: %d due steps to execute", len(steps))

        for step in steps:
            step_id = step["id"]
            bot_name = step["bot"]
            tg_user_id = step["tg_user_id"]
            block_id = step["block_id"]

            try:
                await self._engine.execute_block_direct(bot_name, tg_user_id, block_id)
                await db.mark_step_done(step_id)
                logger.debug(
                    "Scheduled step done: id=%s user=%s block=%s",
                    step_id, tg_user_id, block_id,
                )
            except Exception as e:
                logger.error(
                    "Scheduled step failed: id=%s user=%s block=%s: %s",
                    step_id, tg_user_id, block_id, e,
                    exc_info=True,
                )
                # Не помечаем done — попробуем снова на следующем тике
                # Чтобы не зациклиться вечно при постоянной ошибке — помечаем done
                await db.mark_step_done(step_id)
