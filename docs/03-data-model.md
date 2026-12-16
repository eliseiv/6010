# 03 — Data Model (обзор)

Детальный источник истины по модели данных модуля — [modules/ai-chat/04-data-model.md](modules/ai-chat/04-data-model.md). Здесь — сводный обзор и общая DDL.

## Сущности

```mermaid
erDiagram
    transcriptions ||--o{ summaries : has
    transcriptions ||--o{ chat_messages : has
    summaries ||--o{ chat_messages : "referenced by (nullable)"

    transcriptions {
        uuid id PK
        text full_text
        text language
        timestamptz created_at
    }
    summaries {
        uuid id PK
        uuid transcription_id FK
        text summary_text
        timestamptz created_at
    }
    chat_messages {
        uuid id PK
        uuid transcription_id FK
        uuid summary_id FK "nullable"
        text role
        text content
        text selected_text "nullable"
        text quick_command_type "nullable"
        jsonb structured_blocks "nullable"
        timestamptz created_at
    }
```

## Решения по модели

- **summaries** — отдельная сущность от transcriptions, т.к. ТЗ различает `transcription_id` и `summary_id`, и у транскрибации может быть несколько summary (например, исходная и сгенерированная командой `make_summary`). Для построения контекста по умолчанию используется последняя summary транскрибации, либо явно переданная `summary_id`.
- **chat_messages** — единый тред на транскрибацию (v1): фильтр по `transcription_id`, упорядочивание по `created_at`/`id`. Один тред на транскрибацию — см. [Q-AICHAT-1](modules/ai-chat/99-open-questions.md).
- **provider_usage**, **runtime_settings**, **crm_credentials** (миграция `0002_crm_admin`) — учёт стоимости вызовов OpenAI, переопределения настроек и зашифрованные ключи из CRM; описание — [crm-admin](modules/crm-admin/README.md). `provider_usage.transcription_id` — FK на `transcriptions` с `ON DELETE SET NULL`.
- **crm_site**, **crm_site_pages** (миграция `0003_crm_site`) — сайт сервиса, опубликованный из CRM (admin API v1.12): одна строка настроек и страницы по языкам; описание — [crm-admin](modules/crm-admin/README.md#сайт-сервиса-v112).
- **role** — `user` | `assistant`. Системный prompt в БД не хранится (константа в коде).
- **structured_blocks** — JSONB, заполняется только для assistant-сообщений списочных команд.
- **PK** — UUID (генерация на стороне БД, `gen_random_uuid()`), чтобы id были непредсказуемыми и пригодными для внешних ссылок.

## DDL (PostgreSQL 16)

Канонический DDL и индексы — в [modules/ai-chat/04-data-model.md](modules/ai-chat/04-data-model.md). Применяется через Alembic-миграции (см. 02-tech-stack).

## Миграции

- Инструмент: **Alembic** (autogenerate + ручная правка).
- Первая миграция создаёт все три таблицы, расширение `pgcrypto` (для `gen_random_uuid()`), индексы и FK.
