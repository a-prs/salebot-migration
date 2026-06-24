"""
import_subscribers.py — импорт подписчиков из CSV-экспорта SaleBot в SQLite.

Использование:
  python import_subscribers.py [path/to/subscribers.csv] [--dry-run]
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import sys
from pathlib import Path

import aiosqlite

from config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

_DEFAULT_CSV = Path("/home/office/multi2/orchestrator/.claude/funnels-work/subscribers-528032.csv")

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
"""


def _parse_bool(v: str) -> bool:
    return v.strip().lower() in ("true", "1", "yes", "да")


def _parse_tags(v: str) -> list[str]:
    if not v.strip():
        return []
    return [t.strip() for t in v.split(",") if t.strip()]


async def import_csv(csv_path: Path, db_path: Path, dry_run: bool = False) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        # Создаём таблицу если нет
        await db.execute(_SCHEMA)
        await db.commit()

        inserted = 0
        skipped = 0
        errors = 0

        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f, delimiter=";")
            header = next(reader)
            logger.info("CSV header: %s", header)

            for row in reader:
                if len(row) < 17:
                    logger.warning("Short row: %s", row)
                    errors += 1
                    continue

                try:
                    tg_user_id_raw = row[4].strip().strip('"')
                    if not tg_user_id_raw.lstrip("-").isdigit():
                        logger.debug("Skip non-TG row: %s", row[4])
                        skipped += 1
                        continue
                    tg_user_id = int(tg_user_id_raw)

                    bot = row[3].strip().strip('"') or "tg_prs_1bot"
                    name = row[1].strip().strip('"') or None
                    first_contact = row[5].strip().strip('"') or None
                    last_contact = row[6].strip().strip('"') or None
                    current_block_raw = row[8].strip().strip('"')
                    current_block = int(current_block_raw) if current_block_raw.isdigit() else None
                    tags = _parse_tags(row[9].strip().strip('"'))
                    blocked = 1 if (_parse_bool(row[16]) if len(row) > 16 else False) else 0
                    subscribed = 0 if (_parse_bool(row[17]) if len(row) > 17 else False) else 1

                except (ValueError, IndexError) as e:
                    logger.warning("Parse error row=%s: %s", row[:5], e)
                    errors += 1
                    continue

                if dry_run:
                    logger.info(
                        "DRY: bot=%s user=%s name=%s block=%s tags=%s blocked=%s",
                        bot, tg_user_id, name, current_block, tags, blocked,
                    )
                    inserted += 1
                    continue

                try:
                    await db.execute(
                        """
                        INSERT INTO subscriber
                            (bot, tg_user_id, name, first_contact, last_contact,
                             current_block, tags, blocked, subscribed, source)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'salebot_import')
                        ON CONFLICT(bot, tg_user_id) DO UPDATE SET
                            name = excluded.name,
                            first_contact = excluded.first_contact,
                            last_contact = excluded.last_contact,
                            current_block = excluded.current_block,
                            tags = excluded.tags,
                            blocked = excluded.blocked,
                            subscribed = excluded.subscribed,
                            source = 'salebot_import'
                        """,
                        (bot, tg_user_id, name, first_contact, last_contact,
                         current_block, json.dumps(tags), blocked, subscribed),
                    )
                    inserted += 1
                except Exception as e:
                    logger.error("DB insert failed user=%s: %s", tg_user_id, e)
                    errors += 1

        await db.commit()
        logger.info(
            "Import done: inserted/updated=%d skipped=%d errors=%d",
            inserted, skipped, errors,
        )


async def main() -> None:
    csv_path = Path(sys.argv[1]) if len(sys.argv) > 1 else _DEFAULT_CSV
    if not csv_path.exists():
        logger.error("CSV file not found: %s", csv_path)
        sys.exit(1)

    dry_run = "--dry-run" in sys.argv
    settings = get_settings()
    db_path = Path(settings.SQLITE_PATH)
    logger.info("Importing %s → %s (dry_run=%s)", csv_path, db_path, dry_run)
    await import_csv(csv_path, db_path, dry_run=dry_run)


if __name__ == "__main__":
    asyncio.run(main())
