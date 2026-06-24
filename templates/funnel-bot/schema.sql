-- Схема стейта движка воронок. Совместима с Postgres (наш office_postgres,
-- отдельная схема `funnel`) и SQLite (для локального теста — без CREATE SCHEMA).
-- Тип JSONB в Postgres / TEXT(JSON) в SQLite.

CREATE TABLE IF NOT EXISTS subscriber (
    id              BIGSERIAL PRIMARY KEY,
    bot             TEXT NOT NULL,            -- tg_prs_1bot | ai_prs_bot
    tg_user_id      BIGINT NOT NULL,          -- telegram id (ключ доставки)
    name            TEXT,
    first_contact   TIMESTAMPTZ,
    last_contact    TIMESTAMPTZ,
    current_block   BIGINT,                   -- где остановился в воронке (для возобновления)
    subscribed      BOOLEAN DEFAULT TRUE,     -- подписан на канал-гейт (notSubscribed -> false)
    blocked         BOOLEAN DEFAULT FALSE,    -- бот заблокирован пользователем
    tags            JSONB DEFAULT '[]',       -- ["15sposob", ...]
    lists           JSONB DEFAULT '[]',       -- [{"id":..,"name":"БАЗА"}, ...]
    vars            JSONB DEFAULT '{}',       -- переменные воронки key->value
    source          TEXT DEFAULT 'salebot_import',
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE (bot, tg_user_id)
);

-- очередь отложенных шагов (дрип): сработка perform_at -> исполнить переход в block
CREATE TABLE IF NOT EXISTS scheduled_step (
    id              BIGSERIAL PRIMARY KEY,
    subscriber_id   BIGINT NOT NULL REFERENCES subscriber(id) ON DELETE CASCADE,
    block_id        BIGINT NOT NULL,          -- блок, который надо выполнить
    perform_at      TIMESTAMPTZ NOT NULL,
    state           TEXT DEFAULT 'pending',   -- pending | done | cancelled
    created_at      TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_step_due ON scheduled_step (perform_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS idx_step_sub ON scheduled_step (subscriber_id, state);

-- журнал доставок (аудит + дедуп enter_once)
CREATE TABLE IF NOT EXISTS delivery_log (
    id              BIGSERIAL PRIMARY KEY,
    subscriber_id   BIGINT NOT NULL,
    block_id        BIGINT NOT NULL,
    tg_message_id   BIGINT,
    sent_at         TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_log_sub ON delivery_log (subscriber_id, block_id);
