# Airbnb Villa Outreach

Pipeline для автоматического поиска вилл на Airbnb, фильтрации по рейтингу/цене/наличию бассейна, проверки доступности дат через Airbnb Calendar API, генерации персонализированных сообщений хостам через LLM (Ollama Cloud / OpenAI-compatible) и отправки этих сообщений через Airbnb GraphQL API. Отчёты приходят в Telegram.

Создан для бартер-оутрича блогера (travel/fitness/beauty): 2 ночи в вилле на Бали в обмен на Reels + Stories с тегами.

## Возможности

### Поиск и фильтрация
- Поиск вилл через `pyairbnb` по bounding box (Бали) с фильтром по amenity «Pool»
- Жёсткая фильтрация: rating ≥ 4.8, reviews ≥ 10, price ≤ $1500/ночь, исключение zero-review
- Сортировка: Guest Favorite → rating × review_count (social proof)
- Кеширование результатов поиска (`last_search_results.json`) — повторный запуск без нового API-запроса

### Обогащение листингов
- GraphQL-запрос `GPStaysInitialSections` к Airbnb API — извлекает имя хоста, статус Superhost, response rate/time, удобства
- Fallback на `pyairbnb.get_details()` если GraphQL-токены недоступны
- Rate-limited (1с между запросами)

### Проверка доступности
- Запрос Calendar API (`homes_pdp_availability_calendar`) для каждого листинга
- Поиск 2-ночных окон в диапазоне Aug 20–31 с учётом min_nights
- Сортировка по близости к целевой дате (Aug 23 — день рождения)
- Листинги без доступных дат пропускаются автоматически

### LLM-генерация сообщений
- Персонализированное сообщение для каждого листинга через Ollama Cloud (OpenAI-compatible endpoint)
- Few-shot prompt с референс-примером — модель адаптирует тон, структуру и контент
- Контекст: имя хоста, название виллы, локация, цена, рейтинг, удобства, даты
- Fallback на template-based сообщение если LLM недоступен
- Температура 0.7, длина 150–200 слов

### Отправка хостам
- GraphQL-мутация `StaysContactHostInquiry` — нативный Airbnb API
- Авторизация через persisted query hash + OAuth token + API key + device ID
- Обработка ответов: успех (thread_id), пропуск (даты недоступны / min nights), ошибка
- Rate limit: 20 секунд между сообщениями (anti-airlock)
- Логирование отправленных сообщений в JSONL

### Telegram-отчёты
- HTML-форматированный отчёт после каждого запуска
- Статус по каждому листингу: отправлено ✅ / ошибка ❌ / пропущено ⏭
- Ссылки на листинги, цена, рейтинг, количество отзывов

## Технологии

| Технология | Назначение |
|---|---|
| **Python 3.10+** | Основной язык |
| **pyairbnb** | Поиск листингов через Airbnb API |
| **requests** | HTTP-запросы к Airbnb GraphQL API, LLM API, Telegram Bot API |
| **python-dotenv** | Загрузка переменных окружения (`.env`) |
| **Ollama Cloud** | LLM-генерация сообщений (OpenAI-compatible endpoint) |

## Архитектура

Pipeline состоит из 6 последовательных шагов, выполняемых в одном процессе:

```
airbnb_villa_search.py  (точка входа — CLI)

┌─────────────────────────────────────────────────────────────────────────┐
│  Step 1: search_villas()                                                │
│  ├── pyairbnb.search_all()                                              │
│  │   └── Bounding box: Bali, amenity=Pool, price_min=$500               │
│  └── → raw results list (cached to last_search_results.json)            │
│                                                                         │
│  Step 2: filter_results()                                               │
│  ├── Price ≤ $1500, Rating ≥ 4.8, Reviews ≥ 10                          │
│  ├── Exclude zero-review listings                                       │
│  ├── Sort: Guest Favorite → rating × review_count                       │
│  └── → top N listings                                                   │
│                                                                         │
│  Step 3: enrich_listings()                                              │
│  ├── fetch_host_name_via_graphql()                                      │
│  │   └── GPStaysInitialSections → host name, Superhost, amenities       │
│  ├── Fallback: pyairbnb.get_details()                                   │
│  └── → listings with host_name, amenities_str, city                     │
│                                                                         │
│  Step 4: Check availability + Generate messages                         │
│  ├── fetch_availability_calendar() → 2-night windows in Aug 20-31       │
│  ├── Skip listings with no available dates                              │
│  ├── generate_message()                                                 │
│  │   ├── try_llm_generation() → Ollama Cloud API                        │
│  │   │   └── build_llm_prompt() with few-shot example + listing context │
│  │   └── build_template_message() → fallback if LLM unavailable        │
│  └── → personalized messages with actual available dates                │
│                                                                         │
│  Step 5: send_host_message() (skip in --dry-run)                        │
│  ├── GraphQL mutation: StaysContactHostInquiry                          │
│  ├── Auth: API key + OAuth token + device ID (persisted query)          │
│  ├── Parse response: success / skip (unavailable) / error               │
│  ├── Rate limit: 20s between sends                                      │
│  └── log_sent_message() → sent_messages.jsonl                           │
│                                                                         │
│  Step 6: send_telegram()                                                │
│  └── HTML report: found / sent / failed / per-listing status            │
└─────────────────────────────────────────────────────────────────────────┘
```

### Поток данных

1. **Поиск** — `pyairbnb.search_all()` опрашивает Airbnb Search API по bounding box Бали с фильтром Pool, ценой от $500, датами Aug 23–25
2. **Фильтрация** — жёсткие пороги (rating, reviews, price), сортировка по social proof, лимит top-N
3. **Обогащение** — для каждого листинга: GraphQL `GPStaysInitialSections` → имя хоста, Superhost, response rate, удобства. Fallback на `pyairbnb.get_details()`
4. **Доступность + Сообщения** — Calendar API ищет 2-ночные окна в Aug 20–31; для доступных листингов LLM генерирует персонализированное сообщение с actual dates; недоступные пропускаются
5. **Отправка** — GraphQL-мутация `StaysContactHostInquiry` отправляет сообщение хосту; 20с rate limit между отправками; лог в JSONL
6. **Отчёт** — Telegram-сообщение со статусом по каждому листингу

## Требования

- **Python 3.10+**
- **Airbnb API tokens** — `api_key`, `oauth_token`, `device_id` (см. ниже)
- **LLM API** — Ollama Cloud или любой OpenAI-compatible endpoint (опционально, есть template fallback)
- **Telegram bot token** — для отчётов (опционально)

## Установка

```bash
# 1. Клонировать репозиторий
git clone https://github.com/Asmadey/airbnb-villa-outreach.git
cd airbnb-villa-outreach

# 2. Создать виртуальное окружение
python3 -m venv .venv
source .venv/bin/activate

# 3. Установить зависимости
pip install -r requirements.txt

# 4. Создать .env из примера
cp .env.example .env
# Заполнить TELEGRAM_BOT_TOKEN, OLLAMA_API_KEY
```

### Airbnb API Tokens

Скрипт ожидает файл `airbnb_tokens.json` (путь по умолчанию: `~/.hermes/secrets/airbnb_tokens.json`, можно переопределить через переменную `AIRBNB_TOKENS_PATH`):

```json
{
  "api_key": "your_airbnb_api_key",
  "oauth_token": "your_oauth_token",
  "device_id": "your_device_id"
}
```

**Получение токенов:**

Токены извлекаются из запросов Airbnb мобильного приложения (iOS) или web-версии через MITM-прокси (Charles, mitmproxy):

1. Перехватить любой GraphQL-запрос к `api.airbnb.com`
2. Извлечь заголовки:
   - `X-Airbnb-API-Key` → `api_key`
   - `X-Airbnb-OAuth-Token` → `oauth_token`
   - `X-Airbnb-Device-ID` → `device_id`

### Переменные окружения (`.env`)

| Переменная | Описание | По умолчанию |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Токен Telegram-бота от [@BotFather](https://t.me/BotFather) | — |
| `TG_CHAT_ID` | ID чата для отчётов | `128204572` |
| `OLLAMA_BASE_URL` | URL LLM API (OpenAI-compatible) | `https://ollama.com/v1` |
| `OLLAMA_API_KEY` | API ключ для LLM | — |
| `AIRBNB_LLM_MODEL` | Модель для генерации сообщений | `gpt-oss:120b` |
| `AIRBNB_TOKENS_PATH` | Путь к файлу токенов Airbnb | `~/.hermes/secrets/airbnb_tokens.json` |

## Запуск

```bash
# Полный pipeline: поиск + фильтрация + обогащение + доступность + отправка
python3 airbnb_villa_search.py

# Dry run: генерация сообщений без отправки (для проверки)
python3 airbnb_villa_search.py --dry-run

# Ограничить количество результатов
python3 airbnb_villa_search.py --max-results 5

# Использовать кешированные результаты поиска (без нового API-запроса)
python3 airbnb_villa_search.py --skip-search

# Пропустить обогащение (быстрее, меньше персонализации)
python3 airbnb_villa_search.py --no-details

# Комбинация
python3 airbnb_villa_search.py --dry-run --skip-search --max-results 10
```

### CLI аргументы

| Аргумент | Описание |
|---|---|
| `--dry-run` | Генерировать сообщения, но не отправлять хостам |
| `--max-results N` | Ограничить количество обрабатываемых листингов |
| `--skip-search` | Использовать кешированные результаты из `last_search_results.json` |
| `--no-details` | Пропустить шаг обогащения (быстрее, без имени хоста) |

## Конфигурация поиска

Все параметры поиска и фильтрации задаются в начале `airbnb_villa_search.py`:

```python
SEARCH_CONFIG = {
    "check_in": "2026-08-23",
    "check_out": "2026-08-25",   # 2 nights
    "price_min": 500,
    "price_max": 1500,
    "amenities": [7],             # 7 = Pool
    "adults": 1,
    "currency": "USD",
    # Bali bounding box
    "ne_lat": -8.15, "ne_long": 115.7,
    "sw_lat": -8.95, "sw_long": 114.4,
}

FILTER_CONFIG = {
    "min_rating": 4.8,
    "min_reviews": 10,
    "max_results": 15,
    "prefer_badges": ["GUEST_FAVORITE"],
    "exclude_zero_reviews": True,
}
```

Окно поиска доступных дат:

```python
DATE_SEARCH_WINDOW = {
    "start": "2026-08-20",
    "end": "2026-08-31",
    "nights": 2,
    "target": "2026-08-23",   # preferred check-in
}
```

## Структура проекта

| Файл | Назначение |
|---|---|
| `airbnb_villa_search.py` | Полный pipeline: поиск → фильтр → обогащение → доступность → LLM → отправка → отчёт |
| `.env.example` | Шаблон переменных окружения |
| `requirements.txt` | Python-зависимости |
| `pyproject.toml` | Метаданные пакета, ruff config |

## Runtime-артефакты

Эти файлы создаются во время работы (не входят в репозиторий):

| Артефакт | Назначение |
|---|---|
| `last_search_results.json` | Кеш результатов последнего поиска (для `--skip-search`) |
| `sent_messages.jsonl` | Лог отправленных сообщений (room_id, текст, статус, thread_id) |
| `outreach_YYYYMMDD_HHMMSS.json` | Полный дамп результатов запуска |

## Airbnb GraphQL API

Скрипт использует три endpoint'а Airbnb:

| Endpoint | Назначение |
|---|---|
| `GPStaysInitialSections` | Получение деталей листинга: имя хоста, Superhost, удобства |
| `homes_pdp_availability_calendar` | Календарь доступности по месяцам |
| `StaysContactHostInquiry` | Отправка сообщения хосту (mutation) |

Все запросы используют persisted query hash — Airbnb GraphQL работает через предзаготовленные query ID, что устраняет необходимость передавать полный query body.

## Надёжность

- **Graceful degradation**: если LLM недоступен → template fallback; если GraphQL-токены отсутствуют → `pyairbnb.get_details()`; если Telegram token не задан → print в stdout
- **Rate limiting**: 1с между запросами деталей, 20с между отправками сообщений
- **Кеширование**: результаты поиска сохраняются для повторного запуска без API-запроса
- **Dry run**: полная генерация без отправки — для проверки сообщений перед реальным оутричем
- **Логирование**: каждый шаг выводит прогресс в stderr, отправленные сообщения — в JSONL

## Лицензия

MIT