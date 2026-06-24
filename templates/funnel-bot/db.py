"""
db.py — aiosqlite helpers. SQLite БД по пути из конфига (SQLITE_PATH).
Таблицы создаются при старте если отсутствуют.
"""
from __future__ import annotations

import json as _json
import logging
from pathlib import Path
from typing import Any, Optional

import aiosqlite
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

_DEFAULT_DB = Path("/home/office/multi2/orchestrator/.claude/funnels-work/engine/engine.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriber (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bot             TEXT NOT NULL,
    tg_user_id      INTEGER NOT NULL,
    name            TEXT,
    first_contact   TEXT,
    last_contact    TEXT,
    current_block   INTEGER,
    subscribed      INTEGER DEFAULT 1,
    blocked         INTEGER DEFAULT 0,
    tags            TEXT DEFAULT '[]',
    lists           TEXT DEFAULT '[]',
    vars            TEXT DEFAULT '{}',
    source          TEXT DEFAULT 'salebot_import',
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(bot, tg_user_id)
);

CREATE TABLE IF NOT EXISTS scheduled_step (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subscriber_id   INTEGER NOT NULL REFERENCES subscriber(id) ON DELETE CASCADE,
    block_id        INTEGER NOT NULL,
    perform_at      TEXT NOT NULL,
    state           TEXT DEFAULT 'pending',
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_step_due ON scheduled_step (perform_at) WHERE state = 'pending';

CREATE TABLE IF NOT EXISTS delivery_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subscriber_id   INTEGER NOT NULL,
    block_id        INTEGER NOT NULL,
    tg_message_id   INTEGER,
    sent_at         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_log_sub ON delivery_log (subscriber_id, block_id);
"""

_db_path: Path = _DEFAULT_DB


def init_db_path(path: str | Path) -> None:
    global _db_path
    _db_path = Path(path)


@asynccontextmanager
async def _conn():
    async with aiosqlite.connect(_db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        yield db


async def apply_schema() -> None:
    async with _conn() as db:
        for stmt in [s.strip() for s in _SCHEMA.split(";") if s.strip()]:
            await db.execute(stmt)
        await db.commit()
    logger.info("DB schema applied: %s", _db_path)


def _row_to_dict(row) -> dict:
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Subscriber helpers
# ---------------------------------------------------------------------------

async def get_user_state(bot: str, tg_user_id: int) -> Optional[dict]:
    async with _conn() as db:
        async with db.execute(
            "SELECT * FROM subscriber WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        ) as cur:
            row = await cur.fetchone()
    return _row_to_dict(row)


async def set_user_state(
    bot: str,
    tg_user_id: int,
    name: Optional[str] = None,
    current_block: Optional[int] = None,
    tags: Optional[list] = None,
    vars_update: Optional[dict] = None,
    blocked: Optional[bool] = None,
    subscribed: Optional[bool] = None,
) -> dict:
    async with _conn() as db:
        await db.execute(
            """
            INSERT INTO subscriber (bot, tg_user_id, name, first_contact, last_contact, source)
            VALUES (?, ?, ?, datetime('now'), datetime('now'), 'bot')
            ON CONFLICT(bot, tg_user_id) DO UPDATE
              SET last_contact = datetime('now'),
                  name = COALESCE(?, subscriber.name)
            """,
            (bot, tg_user_id, name, name),
        )

        if current_block is not None:
            await db.execute(
                "UPDATE subscriber SET current_block = ? WHERE bot = ? AND tg_user_id = ?",
                (current_block, bot, tg_user_id),
            )
        if tags is not None:
            await db.execute(
                "UPDATE subscriber SET tags = ? WHERE bot = ? AND tg_user_id = ?",
                (_json.dumps(tags), bot, tg_user_id),
            )
        if vars_update is not None:
            async with db.execute(
                "SELECT vars FROM subscriber WHERE bot = ? AND tg_user_id = ?",
                (bot, tg_user_id),
            ) as cur:
                row = await cur.fetchone()
            existing = _json.loads(row["vars"]) if row and row["vars"] else {}
            existing.update(vars_update)
            await db.execute(
                "UPDATE subscriber SET vars = ? WHERE bot = ? AND tg_user_id = ?",
                (_json.dumps(existing), bot, tg_user_id),
            )
        if blocked is not None:
            await db.execute(
                "UPDATE subscriber SET blocked = ? WHERE bot = ? AND tg_user_id = ?",
                (1 if blocked else 0, bot, tg_user_id),
            )
        if subscribed is not None:
            await db.execute(
                "UPDATE subscriber SET subscribed = ? WHERE bot = ? AND tg_user_id = ?",
                (1 if subscribed else 0, bot, tg_user_id),
            )

        await db.commit()
        async with db.execute(
            "SELECT * FROM subscriber WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        ) as cur:
            row = await cur.fetchone()
        return _row_to_dict(row)


async def get_active_subscribers(bot: Optional[str] = None) -> list[dict]:
    async with _conn() as db:
        if bot:
            async with db.execute(
                "SELECT * FROM subscriber WHERE bot = ? AND blocked = 0",
                (bot,),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM subscriber WHERE blocked = 0"
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def mark_subscriber_blocked(bot: str, tg_user_id: int) -> None:
    async with _conn() as db:
        await db.execute(
            "UPDATE subscriber SET blocked = 1 WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        )
        await db.commit()


# ---------------------------------------------------------------------------
# Scheduled steps
# ---------------------------------------------------------------------------

async def add_pending_step(bot: str, tg_user_id: int, block_id: int, delay_seconds: int) -> None:
    async with _conn() as db:
        async with db.execute(
            "SELECT id FROM subscriber WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            logger.warning("add_pending_step: subscriber not found bot=%s tg=%s", bot, tg_user_id)
            return
        await db.execute(
            """
            INSERT INTO scheduled_step (subscriber_id, block_id, perform_at)
            VALUES (?, ?, datetime('now', ? || ' seconds'))
            """,
            (row["id"], block_id, str(delay_seconds)),
        )
        await db.commit()


async def get_due_steps() -> list[dict]:
    async with _conn() as db:
        async with db.execute(
            """
            SELECT ss.id, ss.subscriber_id, ss.block_id, s.bot, s.tg_user_id
            FROM scheduled_step ss
            JOIN subscriber s ON s.id = ss.subscriber_id
            WHERE ss.state = 'pending'
              AND ss.perform_at <= datetime('now')
              AND s.blocked = 0
            ORDER BY ss.perform_at
            LIMIT 200
            """
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def mark_step_done(step_id: int) -> None:
    async with _conn() as db:
        await db.execute(
            "UPDATE scheduled_step SET state = 'done' WHERE id = ?",
            (step_id,),
        )
        await db.commit()


async def cancel_pending_steps(bot: str, tg_user_id: int) -> None:
    async with _conn() as db:
        async with db.execute(
            "SELECT id FROM subscriber WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        ) as cur:
            row = await cur.fetchone()
        if row:
            await db.execute(
                "UPDATE scheduled_step SET state = 'cancelled' WHERE subscriber_id = ? AND state = 'pending'",
                (row["id"],),
            )
            await db.commit()


# ---------------------------------------------------------------------------
# Delivery log
# ---------------------------------------------------------------------------

async def log_delivery(bot: str, tg_user_id: int, block_id: int, tg_message_id: Optional[int] = None) -> None:
    async with _conn() as db:
        async with db.execute(
            "SELECT id FROM subscriber WHERE bot = ? AND tg_user_id = ?",
            (bot, tg_user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return
        await db.execute(
            "INSERT INTO delivery_log (subscriber_id, block_id, tg_message_id) VALUES (?, ?, ?)",
            (row["id"], block_id, tg_message_id),
        )
        await db.commit()


async def was_delivered(bot: str, tg_user_id: int, block_id: int) -> bool:
    async with _conn() as db:
        async with db.execute(
            """
            SELECT 1 FROM delivery_log dl
            JOIN subscriber s ON s.id = dl.subscriber_id
            WHERE s.bot = ? AND s.tg_user_id = ? AND dl.block_id = ?
            LIMIT 1
            """,
            (bot, tg_user_id, block_id),
        ) as cur:
            row = await cur.fetchone()
    return row is not None
