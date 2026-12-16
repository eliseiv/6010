# Модуль: crm-admin

Broad CRM Admin API сервиса: префикс `/v1/admin`, заголовок `X-Admin-Key` (env `ADMIN_API_SECRET`, сравнение за постоянное время; пустой секрет — все запросы `401`). Ошибки — `{"detail": "<строка>"}`, а не конверт публичного API. Все ответы — `Cache-Control: no-store`. Контракт закреплён на снимке схем CRM `5d0cf97b` (`tests/contract/crm_schemas/`).

Код: `app/routers/admin.py`, `app/services/{provider_costs,runtime_config,credentials}.py`, миграция `0002_crm_admin`; сайт сервиса — `app/routers/site.py`, `app/services/{site,site_render}.py`, `app/models/site.py`, миграция `0003_crm_site`.

## Чего в сервисе нет

Пользователей и устройств (единственная идентичность запроса — общий `X-API-Key` приложения), кошелька и токенов, продуктов, подписок, платёжного канала и вебхука Adapty. Эти части контракта отвечают честной пустотой; данные не выдумываются.

## Эндпоинты

| Путь | Ответ |
|---|---|
| `GET /capabilities` | `features`: `settings.write`, `credentials.read`, `service_site`, `credentials.write` (последняя — только при заданном `CREDENTIALS_ENCRYPTION_KEY`); `limits: {}` |
| `GET /users` | `{"total": 0, "items": []}` |
| `GET /stats` | `users_total`, `paid_users`, `payments_sum_usd` = 0 |
| `GET /users/{id}`, `/payments`, `/requests`; `POST /users/{id}/tokens`, `/subscription` | `404` |
| `GET /products`, `GET /pricing` | `{"items": []}` |
| `POST /products`, `PATCH`/`DELETE /products/{id}`, `PATCH /pricing/{id}` | `400` с причиной |
| `GET /settings`, `PATCH /settings/{setting_id}` | см. «Настройки» |
| `GET /credentials`, `PATCH /credentials/{credential_id}` | см. «Креденшлы» |
| `GET /costs/daily` | см. «Расход API» |
| `GET /site`, `PUT /site`, `PUT /site/settings` | см. «Сайт сервиса» |

## Настройки

Переопределения хранятся в таблице `runtime_settings` поверх `.env`; эффективные значения читаются на каждый запрос чата, поэтому правка действует на всех воркерах со следующего запроса (`effective_after_seconds: 0`). Список для CRM и значения для кода дает одна функция разрешения (`runtime_config._effective`).

| `setting_id` | env | Тип | Границы |
|---|---|---|---|
| `openai_model` | `OPENAI_MODEL` | `enum` | модели из таблицы цен + значение из `.env` |
| `max_output_tokens` | `MAX_OUTPUT_TOKENS` | `string` (целое) | 1–16384 |
| `context_token_budget` | `CONTEXT_TOKEN_BUDGET` | `string` (целое) | 1000–126000 |
| `history_message_limit` | `HISTORY_MESSAGE_LIMIT` | `string` (целое) | 1–200 |

`context_token_budget + max_output_tokens` не может превышать 128000. Неизвестный `setting_id` и значение вне границ — `400`; устаревший `if_updated_at` — `409`.

## Креденшлы

Единственный ключ — `openai.api_key` (env `OPENAI_API_KEY`). `PATCH {"value": "<строка>"}` кладет значение в `crm_credentials`, зашифрованное Fernet (`CREDENTIALS_ENCRYPTION_KEY`, несколько ключей через запятую — ротация); `""` — выключить; `null` — вернуться к `.env`. Значение не возвращается и не логируется — только `source` (`overlay`/`env`/`unset`) и `fingerprint` (первые 12 hex SHA-256). LLM-клиент берет эффективное значение на каждый запрос. Если сохраненное значение не расшифровывается, вызовы LLM отклоняются (`502`), а не уходят с ключом из `.env`. Без `CREDENTIALS_ENCRYPTION_KEY` запись — `503`.

## Расход API

Единственный платный апстрим — OpenAI Chat Completions (без стриминга; эмбеддингов и транскрибации аудио в сервисе нет). Каждая попытка вызова пишется строкой `provider_usage` в отдельной транзакции (переживает откат запроса):

| `outcome` | Когда | Токены / `cost_usd` |
|---|---|---|
| `ok` | получен ответ, включая отброшенный как пустой | из `usage` ответа; цена — по таблице цен |
| `rejected` | OpenAI ответил HTTP-ошибкой | 0 / 0 |
| `unknown` | запрос ушел, ответа нет (таймаут чтения, обрыв) | `NULL` / `NULL` |

Запрос, не дошедший до OpenAI (ошибка соединения), строкой не становится. `NULL` — «не измерено»: модель вне таблицы цен, нестандартный `service_tier`, исход `unknown`, а также сообщения ассистента, созданные до миграции (она переносит их строками с `NULL`).

Цены — только в `OPENAI_PRICES_PER_MILLION_TOKENS` (`app/services/provider_costs.py`), источник — <https://developers.openai.com/api/docs/pricing>, Standard, USD за 1M токенов:

| Модель | Input | Cached input | Output |
|---|---|---|---|
| `gpt-4.1` | 2.00 | 0.50 | 8.00 |
| `gpt-4.1-mini` | 0.40 | 0.10 | 1.60 |
| `gpt-4o` | 2.50 | 1.25 | 10.00 |
| `gpt-4o-mini` | 0.15 | 0.075 | 0.60 |

Датированный снапшот оценивается по цене алиаса, кроме `gpt-4o-2024-05-13` (цена отличалась, не опубликована — `NULL`).

`GET /costs/daily?date_from&date_to&limit&offset` → `{total, items: [{date, provider, spend_usd, requests, tokens}]}`: даты обязательны, UTC, включительно, не более 92 дней (иначе `400`); порядок `date ASC, provider ASC`; `limit` 1–1000. Сумма дня, в которой хотя бы одна строка не измерена, — `null`; дня без вызовов в ответе нет (измеренный ноль).

## Сайт сервиса (v1.12)

Контракт — ADR-252 §12 репозитория broad-crm (admin API v1.12, фича `service_site`); здесь — только особенности сервиса.

- `PUT /v1/admin/site` — полная атомарная замена сайта, тело до 4 МиБ (`site.BODY_LIMIT`, считается и у тела без `Content-Length`), больше — `413`; нарушение проверок контракта — `422`. `PUT /v1/admin/site/settings` — смена `app_name` и `support_email`; общего предела тела у сервиса нет, поэтому действует тот же предел 4 МиБ; до первого `PUT /site` — `409`. `GET /v1/admin/site` — ревизия, настройки и отпечатки страниц.
- Публичные страницы без ключа: `GET`/`HEAD` `/`, `/privacy`, `/terms`, `/support` — HTML по встроенному шаблону с заголовками контракта (`X-Site-Sha256`, `X-Site-Revision`, `Cache-Control: public, max-age=300`, CSP). Юридических документов v1.9 (`legal_documents`) в сервисе не было, поэтому до первого `PUT /site` все четыре пути — `404`.
- Канонического домена в настройках нет: `public_url` строится по хосту запроса, ссылки `hreflang` — относительные.
- Хранение — `crm_site` (одна строка: настройки, языки, `revision`) и `crm_site_pages` (страница × язык: `title`, `effective_date`, `content`, `sha256`), миграция `0003_crm_site`; откат миграции удаляет опубликованный сайт. Журнал изменений — строки лога `crm_site_updated` и `crm_site_settings_updated` с ревизиями и отпечатками, без текстов.
