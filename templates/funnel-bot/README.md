# funnel-bot — движок воронки SaleBot для Telegram

MVP движка-интерпретатора воронки #528032. Запускает два бота (`tg_prs_1bot`, `ai_prs_bot`) параллельно через asyncio + aiogram 3.x.

## Зависимости

```bash
cd /home/office/multi2/apps/funnel-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Конфиг

Бот читает `.env` из `/home/office/multi2/orchestrator/.claude/funnels-work/.env`.
Переопределить путь: `export FUNNEL_ENV_FILE=/другой/путь/.env`

Обязательные переменные в `.env`:
```
BOT_TOKEN_1=...
BOT_TOKEN_2=...
DATABASE_URL=postgresql://user:pass@localhost:5432/dbname
ADMIN_TELEGRAM_ID=<ваш_telegram_id>
```

Опциональные:
```
FUNNEL_JSON_PATH=/home/office/multi2/orchestrator/.claude/funnels-work/funnel-528032.json
BROADCAST_RATE=29
SCHEDULER_INTERVAL=30
LOG_LEVEL=INFO
```

## Запуск

```bash
# Активировать venv
source /home/office/multi2/apps/funnel-bot/venv/bin/activate

# Запуск (оба бота + scheduler)
python /home/office/multi2/apps/funnel-bot/bot.py
```

## Импорт подписчиков

```bash
# Dry-run (проверить CSV без записи в БД)
python import_subscribers.py /path/to/subscribers.csv --dry-run

# Реальный импорт
python import_subscribers.py /path/to/subscribers.csv
```

После импорта: каждый подписчик появится в таблице `subscriber` со своими тегами, текущим блоком и статусом.

## Структура

| Файл | Назначение |
|------|-----------|
| `bot.py` | Точка входа, aiogram handlers, запуск двух ботов |
| `config.py` | Загрузка конфига из .env через pydantic-settings |
| `engine.py` | FSM-интерпретатор воронки (исполняет блоки) |
| `scheduler.py` | Дрип-планировщик (asyncio + Postgres) |
| `broadcast.py` | Рассылка от администратора всем подписчикам |
| `db.py` | asyncpg pool + хелперы |
| `import_subscribers.py` | Импорт базы из CSV-экспорта SaleBot |

## Как работает engine

1. Загружает `funnel-528032.json` через `model.py` → граф блоков и триггеров
2. `/start` → ищет блок с `condition="/start"` → исполняет цепочку
3. Кнопка → `callback_data` точно совпадает с `condition` целевого блока → `handle_callback()`
4. Текстовый триггер (кодовое слово) → `execute_trigger()`
5. Задержанные переходы (`delay_seconds > 0`) → `scheduled_step` в БД → scheduler исполняет
6. Подписка на канал (`tg_get_chat_member`) → реальный Bot API запрос → ветвление по `status`

## Broadcast

Любое сообщение/форвард от `ADMIN_TELEGRAM_ID` → рассылка всем незаблокированным подписчикам.
Лимит 29 сообщений/сек. После завершения: ответное сообщение со статистикой.

## БД

Схема применяется автоматически при старте (`db.py → _apply_schema`).
Таблицы: `subscriber`, `scheduled_step`, `delivery_log`.

Ручное применение схемы:
```bash
psql $DATABASE_URL < /home/office/multi2/orchestrator/.claude/funnels-work/engine/schema.sql
```
