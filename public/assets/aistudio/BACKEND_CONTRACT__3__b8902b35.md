# BACKEND_CONTRACT.md — Контракт взаимодействия Android TV APK («Домашний ТВ») и сервера Beacon

Версия контракта: `1.0`  
Целевой бэкенд: **Beacon** (ARM64 Linux, Python FastAPI + SQLite, локальная сеть)  
Целевой клиент: **Android TV APK** (MT5867 / `armeabi-v7a` / 1 ГБ ОЗУ / Media3 ExoPlayer / Local-First SQLite)

---

## 1. Общие правила протокола

### 1.1. Базовые параметры и сеть
- **Префикс REST API:** `/api/v1/` (например, `http://192.168.1.50:8080/api/v1/home`).
- **WebSocket URL:** `ws://<host>:<port>/ws/v1/device/{device_id}`.
- **Cleartext HTTP в локальной сети:** сервер Beacon работает по HTTP в домашней LAN (`http://192.168.x.x:8080`, `http://10.x.x.x`, `http://beacon.local`). APK обязан включать `res/xml/network_security_config.xml` с разрешением cleartext-трафика для локальных адресов/Beacon, чтобы Android 9+ (API 28+) не блокировал запросы.
- **Относительные и абсолютные URL медиа-ассетов:** для всех ресурсов самого Beacon (`poster_url`, `backdrop_url`, `stream_url`, `fallback_url`) сервер возвращает **относительные пути**, начинающиеся с `/` (например, `"/media/posters/ttl_1042_240x360.webp"`, `"/proxy/hls/str_991823/1080p.m3u8"`). APK сам резолвит их относительно настроенного `beacon_base_url` (убирая дублирующиеся `/`), при этом сохраняя поддержку полных абсолютных `http://`/`https://` URL для внешних прямых ссылок.
- **Формат данных:** JSON (`Content-Type: application/json; charset=utf-8`).
- **Временные метки:** строго ISO-8601 в UTC (например, `"2026-11-26T18:30:00Z"`).
- **Таймауты клиента:**
  - Connect timeout: `2 000 ms`
  - Read timeout: `3 000 ms` (для `/playback/resolve` допускается до `5 000 ms`, если сервер парсит/проксирует поток на лету)
  - Write timeout: `3 000 ms`
- **Кэширование ответов:** сервер поддерживает `ETag` (или поле `snapshot_version`) и HTTP `304 Not Modified` для `/home` и `/catalog/config`, чтобы минимизировать парсинг JSON и аллокации памяти на слабом ТВ.

### 1.2. Обязательные HTTP-заголовки
Все запросы (кроме `GET /api/v1/health`, `GET /api/v1/profiles` и `POST /api/v1/devices/register`) должны передавать заголовки:

| Заголовок | Обязательность | Пример | Назначение |
|---|---|---|---|
| `X-Device-Id` | Да | `tv-livingroom-7f3a9c` | Уникальный стабильный идентификатор ТВ (генерируется APK при первом запуске). |
| `X-Device-Token` | Да (после привязки) | `bcn_dev_9a8f...` | Секретный токен, выданный при `POST /api/v1/devices/register`. |
| `X-Profile-Id` | Да | `prof_grandma_01` | Активный профиль пользователя (сервер фильтрует каталог/рекомендации строго по нему). |
| `X-Client-Version` | Да | `1.0.0` | Версия APK (для мягкой совместимости). |
| `X-Client-Capabilities` | Опционально | `codec=avc;max_h=1080;webp=1;audio=aac2` | Возможности декодера ТВ (`MS_OMX`), чтобы сервер не присылал 4K/HEVC/10-bit/DTS. |
| `If-None-Match` | Опционально | `"v-1732645800"` | Для получения `304 Not Modified` на `/home`. |

> **Замечание по безопасности локальной сети:** на этапе первичной привязки в LAN сервер может принимать `pairing_pin` (если включена защита в админке Beacon) или работать в доверенной локальной подсети без PIN (`pairing_pin: null`).

### 1.3. Forward Compatibility (Устойчивость JSON)
1. **Клиент обязан:**
   - Игнорировать любые незнакомые поля в JSON-объектах.
   - Обрабатывать отсутствующие или `null` опциональные поля без падений (используя безопасные значения по умолчанию).
   - Обрабатывать незнакомые значения enum-строк (например, новый тип события или статуса) через ветку `UNKNOWN`.
2. **Сервер обязан:**
   - Не менять типы существующих полей в рамках `/api/v1/`.
   - Новые поля добавлять только как опциональные.
   - Никогда не отдавать `NaN`/`Infinity` в числах и пустые строки вместо `null` для опциональных URL.
   - **Строгое правило `episode_id` (без `null`):** во всех JSON-контрактах и в локальной SQLite поле `episode_id` **всегда** является непустой строкой (`NOT NULL`). Для фильмов (`type: "MOVIE"`) строго используется детерминированный формат **`ep_<title_id>_movie`** (например, `"ep_ttl_5501_movie"`). Это полностью исключает расхождения между клиентом и сервером и проблемы с `NULL` в составном Primary Key `(title_id, episode_id)` в SQLite.

### 1.4. Формат ошибок API
Клиент **никогда** не показывает тексты ошибок бэкенда пожилому пользователю — он переходит на локальный кэш или показывает дружелюбную русскую фразу, а код ошибки сохраняет в локальный лог куратора.

```json
{
  "error": {
    "code": "STREAM_EXPIRED",
    "message": "Upstream HLS URL expired, request refresh=true",
    "retryable": true,
    "retry_after_sec": 3
  }
}
```

| HTTP-код | Значение | Реакция APK |
|---|---|---|
| `200 OK` | Успешно | Обновить локальный кэш SQLite и UI (без сбивания фокуса). |
| `304 Not Modified` | Данные не изменились | Ничего не перерисовывать, обновить `last_sync_at`. |
| `400 / 422` | Ошибка валидации | Не ретраить бесконечно; для Outbox пометить событие `rejected`. |
| `401 Unauthorized` | Невалидный `X-Device-Token` | Пометить статус привязки в настройках куратора; UI продолжает работать из локального кэша. |
| `404 Not Found` | Тайтл/серия удалены | Удалить из локального кэша; при попытке воспроизведения мягко вернуть назад. |
| `410 Gone` | Ссылка на поток устарела | Повторно вызвать `POST /api/v1/playback/resolve` с `force_refresh: true`. |
| `500 / 502 / 503` | Сбой / перезагрузка Beacon | Молча оставить локальные данные; Outbox повторит отправку позже. |

---

## 2. REST API Эндпоинты и JSON-схемы

### 2.1. Проверка связи и привязка устройства (Настройки куратора)

#### `GET /api/v1/health` (и опциональный алиас `GET /health`)
Проверка доступности Beacon и синхронизация часов (защита от рассинхрона часов ТВ после отключения электричества). Бэкенд может дублировать этот эндпоинт на корневом пути `GET /health` для системного мониторинга и возвращать канонический путь в поле `healthcheck_url`.

**Ответ `200 OK`:**
```json
{
  "status": "ok",
  "service": "beacon",
  "api_version": "1.0",
  "healthcheck_url": "/api/v1/health",
  "server_time": "2026-11-26T18:30:00Z",
  "pairing_required": false
}
```

#### `GET /api/v1/profiles`
Список профилей для выбора в защищённых настройках куратора.

**Ответ `200 OK`:**
```json
{
  "profiles": [
    {
      "profile_id": "prof_grandma_01",
      "display_name": "Бабушка (Гостиная)",
      "ui_mode": "senior_tv",
      "onboarding_completed": true,
      "content_filters_summary": "Фильмы и сериалы, без аниме и ужасов"
    },
    {
      "profile_id": "prof_main_web",
      "display_name": "Основной (ПК)",
      "ui_mode": "web_full",
      "onboarding_completed": true,
      "content_filters_summary": "Все категории, включая аниме и дорамы"
    }
  ]
}
```

#### `POST /api/v1/devices/register`
Привязка телевизора к выбранному профилю.

**Запрос:**
```json
{
  "device_id": "tv-livingroom-7f3a9c",
  "device_name": "Телевизор в гостиной",
  "profile_id": "prof_grandma_01",
  "pairing_pin": null,
  "hardware": {
    "model": "MT5867_TV",
    "abi": "armeabi-v7a",
    "ram_mb": 1024,
    "android_sdk": 29
  }
}
```

**Ответ `200 OK`:**
```json
{
  "device_id": "tv-livingroom-7f3a9c",
  "device_token": "bcn_dev_9a8f12c4e7b043d2",
  "profile_id": "prof_grandma_01",
  "profile_name": "Бабушка (Гостиная)",
  "server_time": "2026-11-26T18:30:05Z",
  "remote_config": {
    "completion_threshold_percent": 93,
    "progress_save_interval_sec": 15,
    "binge_prompt_before_end_sec": 35,
    "binge_countdown_sec": 10,
    "binge_max_unattended_episodes": 3,
    "default_max_height": 1080
  }
}
```

---

### 2.2. Главный экран («Анти-свалка»)

#### `GET /api/v1/home`
Единый агрегированный запрос витрины главного экрана. Сервер гарантирует:
- все просмотренные и скрытые/стоп-темы исключены из полок рекомендаций;
- в каждой полке не более **7 карточек** (`5–7` оптимально);
- если у ранее досмотренного сериала вышла новая серия, он автоматически поднимается в `continue_watching` с `badge_type: "NEW_EPISODE"`.

**Ответ `200 OK`:**
```json
{
  "snapshot_version": "v-1732645800",
  "server_time": "2026-11-26T18:30:10Z",
  "onboarding_required": false,
  "remote_config": {
    "completion_threshold_percent": 93,
    "binge_prompt_before_end_sec": 35,
    "binge_countdown_sec": 10,
    "binge_max_unattended_episodes": 3
  },
  "pinned_item": {
    "pin_id": "pin_901",
    "badge_text": "Совет от семьи",
    "expires_at": "2026-11-27T18:30:00Z",
    "card": {
      "title_id": "ttl_5501",
      "type": "MOVIE",
      "title": "Любовь и голуби",
      "year": 1984,
      "duration_minutes": 107,
      "poster_url": "/media/posters/ttl_5501_240x360.webp",
      "short_tagline": "Добрая семейная комедия на вечер",
      "badge_type": "CURATOR_PIN",
      "badge_text": "Совет от семьи"
    }
  },
  "continue_watching": [
    {
      "title_id": "ttl_1042",
      "type": "SERIES",
      "title": "Тайны следствия",
      "year": 2023,
      "poster_url": "/media/posters/ttl_1042_240x360.webp",
      "backdrop_url": "/media/backdrops/ttl_1042_640x360.webp",
      "episode_id": "ep_1042_s02_e04",
      "season_number": 2,
      "episode_number": 4,
      "episode_label": "Сезон 2 • Серия 4",
      "position_sec": 1425,
      "duration_sec": 2880,
      "progress_percent": 49,
      "cta_label": "Продолжить с 23:45",
      "badge_type": "NONE",
      "badge_text": null,
      "updated_at": "2026-11-25T20:14:00Z"
    },
    {
      "title_id": "ttl_2088",
      "type": "SERIES",
      "title": "Склифосовский",
      "year": 2024,
      "poster_url": "/media/posters/ttl_2088_240x360.webp",
      "backdrop_url": "/media/backdrops/ttl_2088_640x360.webp",
      "episode_id": "ep_2088_s11_e01",
      "season_number": 11,
      "episode_number": 1,
      "episode_label": "Сезон 11 • Серия 1",
      "position_sec": 0,
      "duration_sec": 3000,
      "progress_percent": 0,
      "cta_label": "Смотреть новую серию",
      "badge_type": "NEW_EPISODE",
      "badge_text": "Новая серия",
      "updated_at": "2026-11-26T09:00:00Z"
    }
  ],
  "shelves": [
    {
      "shelf_id": "shelf_for_evening",
      "title": "Подобрано для вас",
      "items": [
        {
          "title_id": "ttl_3011",
          "type": "SERIES",
          "title": "Мисс Марпл",
          "year": 2004,
          "duration_minutes": 90,
          "seasons_count": 6,
          "poster_url": "/media/posters/ttl_3011_240x360.webp",
          "short_tagline": "Спокойный английский детектив",
          "badge_type": "NONE",
          "badge_text": null
        }
      ]
    },
    {
      "shelf_id": "shelf_cozy_detectives",
      "title": "Детективы и расследования",
      "items": []
    },
    {
      "shelf_id": "shelf_warm_cinema",
      "title": "Душевные фильмы",
      "items": []
    }
  ],
  "watched_count": 18,
  "survey_policy": {
    "profile_confidence": 0.42,
    "ask_on_movie_end": true,
    "ask_on_season_end": true,
    "ask_on_series_end": true,
    "ask_step2": true,
    "cooldown_completed_titles": 1,
    "auto_dismiss_sec": 15,
    "step2_templates": {
      "LIKED": {
        "question": "Что особенно понравилось?",
        "options": [
          { "code": "GREAT_PLOT", "label": "Интересный сюжет" },
          { "code": "GREAT_ACTORS", "label": "Хорошие актёры" },
          { "code": "WARM_MOOD", "label": "Добрая атмосфера" }
        ]
      },
      "DISLIKED": {
        "question": "Почему не подошло?",
        "options": [
          { "code": "TOO_BORING", "label": "Скучно или затянуто" },
          { "code": "TOO_HEAVY", "label": "Тяжёлое или мрачное" },
          { "code": "BAD_VOICEOVER", "label": "Не понравился перевод" }
        ]
      }
    }
  }
}
```

> **Логика приоритета верхней карточки (Hero) на клиенте:**
> 1. Если есть активный `pinned_item` (не просрочен `expires_at`) — он может отображаться либо первой Hero-карточкой, либо сразу после активной незавершённой серии (при `PIN_TO_TOP` — ставится строго первым).
> 2. Иначе — `continue_watching[0]` (сервер сортирует: сперва незавершённая серия или вышедшая «Новая серия» по свежести).
> 3. Если `continue_watching` пуст — в Hero автоматически подставляется `shelves[0].items[0]`.

---

### 2.3. Скрытый верхний этаж («Просмотренное»)

#### `GET /api/v1/watched?cursor=<string>&limit=20`
Список полностью просмотренных фильмов и сериалов.

**Ответ `200 OK`:**
```json
{
  "items": [
    {
      "title_id": "ttl_0912",
      "type": "SERIES",
      "title": "Пуаро Агаты Кристи",
      "year": 1989,
      "poster_url": "/media/posters/ttl_0912_240x360.webp",
      "watched_status": "WATCHED",
      "status_label": "Просмотрено",
      "completed_at": "2026-11-10T19:45:00Z",
      "user_rating": "LIKED",
      "can_rewatch": true
    },
    {
      "title_id": "ttl_1190",
      "type": "SERIES",
      "title": "Метод Михайлова",
      "year": 2024,
      "poster_url": "/media/posters/ttl_1190_240x360.webp",
      "watched_status": "WAITING_NEW_SEASON",
      "status_label": "Ждём новый сезон",
      "completed_at": "2026-11-20T21:10:00Z",
      "user_rating": "LIKED",
      "can_rewatch": true
    }
  ],
  "next_cursor": "eyJvZmZzZXQiOjIwfQ==",
  "has_more": false
}
```

Допустимые значения `watched_status`:
- `WATCHED` — «Просмотрено»
- `WAITING_NEW_SEASON` — «Ждём новый сезон» (сериал ещё выходит, Beacon отслеживает новые серии)
- `NEW_EPISODE_AVAILABLE` — «Вышла новая серия» (дублируется в «Продолжить просмотр»)

---

### 2.4. Карточка тайтла и список серий

#### `GET /api/v1/titles/{title_id}`
Единственная остановка до запуска видео.

**Ответ `200 OK`:**
```json
{
  "title_id": "ttl_1042",
  "type": "SERIES",
  "title": "Тайны следствия",
  "year": 2023,
  "duration_label": "Серия ~48 мин",
  "country_label": "Россия",
  "genres_label": "Детектив • Драма",
  "rating_label": "7.8",
  "short_description": "Следователь Мария Швецова распутывает самые сложные дела в Санкт-Петербурге. Спокойный ритм, живые герои и неожиданные развязки в каждой истории.",
  "poster_url": "/media/posters/ttl_1042_240x360.webp",
  "backdrop_url": "/media/backdrops/ttl_1042_640x360.webp",
  "series_status": "ONGOING",
  "watch_state": "IN_PROGRESS",
  "primary_action": {
    "mode": "CONTINUE",
    "button_label": "Продолжить: Сезон 2, Серия 4",
    "sub_label": "Остановились на 23:45",
    "episode_id": "ep_1042_s02_e04",
    "season_number": 2,
    "episode_number": 4,
    "position_sec": 1425,
    "duration_sec": 2880
  },
  "seasons": [
    { "season_number": 1, "label": "Сезон 1", "episodes_count": 12, "is_watched": true },
    { "season_number": 2, "label": "Сезон 2", "episodes_count": 12, "is_watched": false }
  ],
  "survey_override": {
    "should_ask_on_finish": true,
    "ask_step2": true
  }
}
```

Для фильма (`type: "MOVIE"`): `seasons: []`, `episode_id` **всегда** непустая строка строго в формате `"ep_<title_id>_movie"` (например, `"ep_ttl_5501_movie"`), `season_number: 0`, `episode_number: 0`, `primary_action.button_label`: `"Смотреть"` или `"Продолжить с 41:10"`.

#### `GET /api/v1/titles/{title_id}/seasons/{season_number}/episodes`
Используется для редкой кнопки **«Выбрать серию»** и быстрой шторки серий (`Вверх/Вниз`) в плеере.

**Ответ `200 OK`:**
```json
{
  "title_id": "ttl_1042",
  "season_number": 2,
  "total_seasons": 2,
  "episodes": [
    {
      "episode_id": "ep_1042_s02_e01",
      "season_number": 2,
      "episode_number": 1,
      "title": "Серия 1",
      "subtitle": "Загадка старого дома",
      "duration_sec": 2860,
      "position_sec": 2860,
      "is_watched": true,
      "credits_start_sec": 2790
    },
    {
      "episode_id": "ep_1042_s02_e04",
      "season_number": 2,
      "episode_number": 4,
      "title": "Серия 4",
      "subtitle": "Ночной звонок",
      "duration_sec": 2880,
      "position_sec": 1425,
      "is_watched": false,
      "credits_start_sec": 2810
    }
  ]
}
```

---

### 2.5. Получение потока для плеера (`Media3 / ExoPlayer`)

#### `POST /api/v1/playback/resolve`
Запрашивается непосредственно перед стартом видео, при переходе на следующую серию и при восстановлении после `410 Gone` / обрыва сети. Сервер **сам** выбирает озвучку профиля и отдаёт поток, совместимый с `MS_OMX`.

**Запрос:**
```json
{
  "title_id": "ttl_1042",
  "episode_id": "ep_1042_s02_e04",
  "max_height": 1080,
  "preferred_format": "HLS",
  "force_refresh": false,
  "is_rewatch": false
}
```

**Ответ `200 OK`:**
```json
{
  "stream_id": "str_991823",
  "title_id": "ttl_1042",
  "episode_id": "ep_1042_s02_e04",
  "display_title": "Тайны следствия",
  "display_subtitle": "Сезон 2 • Серия 4",
  "stream_url": "/proxy/hls/str_991823/1080p.m3u8",
  "fallback_url": "/proxy/hls/str_991823/720p.m3u8",
  "format": "HLS",
  "resolution_height": 1080,
  "audio_label": "Русская озвучка",
  "http_headers": {
    "User-Agent": "BeaconTV/1.0"
  },
  "expires_at": "2026-11-26T22:30:00Z",
  "duration_sec": 2880,
  "resume_position_sec": 1425,
  "credits_start_sec": 2810,
  "is_season_finale": false,
  "is_series_finale": false,
  "next_episode": {
    "episode_id": "ep_1042_s02_e05",
    "season_number": 2,
    "episode_number": 5,
    "display_subtitle": "Сезон 2 • Серия 5",
    "is_new_season_transition": false
  }
}
```

> **Заголовки плеера и резолвинг URL:** APK резолвит относительные `stream_url` и `fallback_url` относительно `beacon_base_url` (поддерживая и полные `http://`/`https://` ссылки) и **обязательно** передаёт все пары из `http_headers` в `DefaultHttpDataSource.Factory.setDefaultRequestProperties(...)` Media3.
>
> **Сквозной переход между сезонами и возврат после финала:** если `ep_1042_s01_e12` — последняя серия 1-го сезона, а 2-й сезон существует, сервер возвращает:
> - `is_season_finale: true`
> - `is_series_finale: false`
> - `next_episode: { "episode_id": "ep_1042_s02_e01", "season_number": 2, "episode_number": 1, "display_subtitle": "Сезон 2 • Серия 1", "is_new_season_transition": true }`
>
> Клиент при завершении `S1E12` покажет короткий микро-опрос конца сезона (если разрешено `survey_policy`), а затем предложит перейти к `Сезон 2 • Серия 1`. После завершения фильма или финала всего сериала (`is_series_finale: true`, после закрытия микро-опроса) APK очищает стек экранов до главного экрана (`MainActivity`), чтобы не возвращать пользователя на устаревшую карточку досмотренного тайтла.

---

### 2.6. Компактный каталог (без клавиатуры)

#### `GET /api/v1/catalog/config`
Возвращает максимум 5–6 вкладок и 3–4 переключателя-фильтра.

**Ответ `200 OK`:**
```json
{
  "version": "cat-cfg-3",
  "tabs": [
    { "tab_id": "new", "label": "Новинки" },
    { "tab_id": "series", "label": "Сериалы" },
    { "tab_id": "movies", "label": "Фильмы" },
    { "tab_id": "detectives", "label": "Детективы и тайны" },
    { "tab_id": "warm_comedy", "label": "Душевное и комедии" }
  ],
  "toggles": [
    { "key": "completed_only", "label": "Только завершённые", "default_value": false },
    { "key": "fresh", "label": "Свежие", "default_value": false },
    { "key": "high_rating", "label": "Высокий рейтинг", "default_value": false }
  ]
}
```

#### `GET /api/v1/catalog/items`
Query-параметры:
- `tab_id` (строка, обязательный)
- `completed_only` (`true` | `false`, по умолчанию `false`)
- `fresh` (`true` | `false`, по умолчанию `false`)
- `high_rating` (`true` | `false`, по умолчанию `false`)
- `cursor` (строка, опционально)
- `limit` (число `20..30`, по умолчанию `24`)

**Ответ `200 OK`:**
```json
{
  "tab_id": "detectives",
  "items": [
    {
      "title_id": "ttl_3011",
      "type": "SERIES",
      "title": "Мисс Марпл",
      "year": 2004,
      "duration_minutes": 90,
      "seasons_count": 6,
      "poster_url": "/media/posters/ttl_3011_240x360.webp",
      "short_tagline": "Спокойный английский детектив",
      "badge_type": "NONE",
      "badge_text": null
    }
  ],
  "next_cursor": "eyJwYWdlIjoyfQ==",
  "has_more": true,
  "total_estimated": 94
}
```

#### `GET /api/v1/search`
Поиск фильмов и сериалов по названию, актёрам или короткому описанию. Сервер обязан применять все фильтры активного профиля (`X-Profile-Id`) и исключать стоп-темы, указанные в опроснике.

Query-параметры:
- `q` (строка, обязательный, минимум 2 символа, регистронезависимый поиск на кириллице и латинице)
- `cursor` (строка, опционально)
- `limit` (число `10..30`, по умолчанию `24`)

**Ответ `200 OK`:**
```json
{
  "query": "следствия",
  "items": [
    {
      "title_id": "ttl_1042",
      "type": "SERIES",
      "title": "Тайны следствия",
      "year": 2023,
      "duration_minutes": 48,
      "seasons_count": 2,
      "poster_url": "/media/posters/ttl_1042_240x360.webp",
      "short_tagline": "Спокойный петербургский детектив",
      "badge_type": "NONE",
      "badge_text": null
    }
  ],
  "next_cursor": null,
  "has_more": false,
  "total_estimated": 1
}
```

> **Local-First поведение поиска на клиенте:** при вводе текста (дебаунс `400 мс` с отменой предыдущего запроса) APK мгновенно выдаёт совпадения из локальной SQLite (`media_titles`, `watched_items` и кэш витрины) с регистронезависимым поиском по кириллице, а при доступности Beacon бесшовно дополняет/заменяет список результатами `GET /api/v1/search`.

---

### 2.7. Первоначальный опросник вкусов (5 шагов, без клавиатуры)

#### `GET /api/v1/onboarding/quiz`
Возвращает структуру всех 5 шагов и калибровочный блиц из 8–10 тайтлов.

**Ответ `200 OK`:**
```json
{
  "quiz_version": "onb-v1",
  "steps": [
    {
      "step_number": 1,
      "step_key": "format_and_pace",
      "title": "Что вам удобнее смотреть?",
      "subtitle": "Можно выбрать несколько вариантов",
      "selection_mode": "MULTI_GROUPED",
      "groups": [
        {
          "group_key": "format",
          "group_title": "Длительность",
          "options": [
            { "code": "MOVIES_EVENING", "label": "Фильмы на вечер" },
            { "code": "SHORT_SERIES", "label": "Короткие сериалы (4–8 серий)" },
            { "code": "LONG_SERIES", "label": "Длинные сериалы" }
          ]
        },
        {
          "group_key": "pace",
          "group_title": "Настроение и ритм",
          "options": [
            { "code": "DYNAMIC", "label": "Подинамичнее" },
            { "code": "CALM", "label": "Спокойный сюжет" }
          ]
        }
      ]
    },
    {
      "step_number": 2,
      "step_key": "favorite_topics",
      "title": "Какие темы вам интересны?",
      "subtitle": "Выберите всё, что нравится",
      "selection_mode": "MULTI",
      "options": [
        { "code": "DETECTIVE_MYSTERY", "label": "Расследования и тайны" },
        { "code": "FAMILY_STORIES", "label": "Семейные истории" },
        { "code": "HISTORY", "label": "История и эпохи" },
        { "code": "LIGHT_COMEDY", "label": "Лёгкий юмор и комедии" },
        { "code": "DOCTORS_FATES", "label": "Про врачей и судьбы" },
        { "code": "NATURE_TRAVEL", "label": "Путешествия и природа" }
      ]
    },
    {
      "step_number": 3,
      "step_key": "stop_filters",
      "title": "Что точно НЕ показывать?",
      "subtitle": "Мы полностью уберём это с экрана",
      "selection_mode": "MULTI",
      "options": [
        { "code": "GORE_VIOLENCE", "label": "Жестокость и кровь" },
        { "code": "HORROR_MYSTIC", "label": "Ужасы и мистика" },
        { "code": "HOPELESS_DRAMA", "label": "Тяжёлая безысходная драма" },
        { "code": "VULGAR_HUMOR", "label": "Пошлый юмор" },
        { "code": "OLD_BW", "label": "Старое чёрно-белое кино" }
      ]
    },
    {
      "step_number": 4,
      "step_key": "origin_and_era",
      "title": "Какие страны и годы ближе?",
      "subtitle": "Выберите подходящие варианты",
      "selection_mode": "MULTI_GROUPED",
      "groups": [
        {
          "group_key": "origin",
          "group_title": "Страны",
          "options": [
            { "code": "RUSSIAN", "label": "Отечественные" },
            { "code": "WESTERN", "label": "Западные и европейские" },
            { "code": "TURKISH", "label": "Турецкие" },
            { "code": "ASIAN", "label": "Азиатские" }
          ]
        },
        {
          "group_key": "era",
          "group_title": "Эпоха",
          "options": [
            { "code": "MODERN", "label": "Современные" },
            { "code": "CLASSIC", "label": "Классика" },
            { "code": "ANY", "label": "Не важно" }
          ]
        }
      ]
    },
    {
      "step_number": 5,
      "step_key": "calibration_blitz",
      "title": "Знакомы ли вам эти фильмы и сериалы?",
      "subtitle": "Это поможет сразу подобрать лучшие рекомендации",
      "selection_mode": "BLITZ",
      "blitz_items": [
        {
          "title_id": "ttl_5501",
          "title": "Любовь и голуби",
          "year": 1984,
          "short_line": "Тёплая советская комедия о семье и любви.",
          "poster_url": "/media/posters/ttl_5501_240x360.webp"
        }
      ]
    }
  ]
}
```

#### `POST /api/v1/onboarding/submit`
Отправка результатов опросника (также может уходить через Outbox, если в момент завершения пропал Wi-Fi).

**Запрос:**
```json
{
  "submission_id": "sub_6c8f10a2-41e4-4c9d-9a21-0f4f5f01a001",
  "quiz_version": "onb-v1",
  "client_timestamp": "2026-11-26T18:35:00Z",
  "answers": {
    "format": ["MOVIES_EVENING", "SHORT_SERIES"],
    "pace": ["CALM"],
    "favorite_topics": ["DETECTIVE_MYSTERY", "FAMILY_STORIES", "DOCTORS_FATES"],
    "stop_filters": ["GORE_VIOLENCE", "HORROR_MYSTIC", "VULGAR_HUMOR"],
    "origin": ["RUSSIAN", "WESTERN"],
    "era": ["MODERN", "CLASSIC"],
    "blitz": [
      { "title_id": "ttl_5501", "reaction": "LIKED_OR_WATCHED" },
      { "title_id": "ttl_3011", "reaction": "WANT_TO_WATCH" },
      { "title_id": "ttl_8801", "reaction": "NOT_FOR_ME" }
    ]
  }
}
```

Допустимые значения `blitz[].reaction`:
- `LIKED_OR_WATCHED` — «Нравится / Смотрел(а)» (повышает веса похожих, при необходимости переносит тайтл в «Просмотренное»)
- `WANT_TO_WATCH` — «Интересно, буду смотреть» (поднимает на витрину)
- `NOT_FOR_ME` — «Не моё» (скрывает тайтл и мягко штрафует схожие теги)

**Ответ `200 OK`:**
```json
{
  "status": "accepted",
  "snapshot_version": "v-1732646100",
  "should_refresh_home": true
}
```

---

### 2.8. Пакетная офлайн-синхронизация (Outbox)

#### `POST /api/v1/sync/events`
Единый канал доставки всех событий с ТВ: прогресс воспроизведения, завершения, ответы микро-опросов, неявные поведенческие сигналы и диагностика плеера.

**Запрос:**
```json
{
  "batch_id": "bat_9d2f18a0-12a3-4a9b-8822-b44012345678",
  "sent_at": "2026-11-26T19:02:15Z",
  "events": [
    {
      "event_id": "evt_0001-uuid",
      "event_type": "PLAYBACK_PROGRESS",
      "client_timestamp": "2026-11-26T19:01:45Z",
      "payload": {
        "title_id": "ttl_1042",
        "episode_id": "ep_1042_s02_e04",
        "season_number": 2,
        "episode_number": 4,
        "position_sec": 2710,
        "duration_sec": 2880,
        "is_rewatch": false
      }
    },
    {
      "event_id": "evt_0002-uuid",
      "event_type": "EPISODE_COMPLETED",
      "client_timestamp": "2026-11-26T19:02:00Z",
      "payload": {
        "title_id": "ttl_1042",
        "episode_id": "ep_1042_s02_e04",
        "season_number": 2,
        "episode_number": 4,
        "watched_percent": 94.1,
        "next_episode_id": "ep_1042_s02_e05",
        "is_season_finale": false,
        "is_series_finale": false
      }
    },
    {
      "event_id": "evt_0003-uuid",
      "event_type": "BINGE_CONTINUED",
      "client_timestamp": "2026-11-26T19:02:08Z",
      "payload": {
        "title_id": "ttl_1042",
        "from_episode_id": "ep_1042_s02_e04",
        "to_episode_id": "ep_1042_s02_e05",
        "trigger": "AUTO_TIMER"
      }
    },
    {
      "event_id": "evt_0004-uuid",
      "event_type": "SURVEY_ANSWERED",
      "client_timestamp": "2026-11-26T19:02:10Z",
      "payload": {
        "title_id": "ttl_5501",
        "trigger": "MOVIE_END",
        "step1_choice": "LIKED",
        "step2_reason_code": "WARM_MOOD",
        "auto_dismissed": false
      }
    }
  ]
}
```

**Ответ `200 OK`:**
```json
{
  "server_time": "2026-11-26T19:02:16Z",
  "accepted_event_ids": ["evt_0001-uuid", "evt_0002-uuid", "evt_0003-uuid", "evt_0004-uuid"],
  "duplicate_event_ids": [],
  "rejected_events": [],
  "should_refresh_home": true,
  "snapshot_version": "v-1732647736",
  "progress_overrides": [
    {
      "title_id": "ttl_2088",
      "episode_id": "ep_2088_s11_e01",
      "position_sec": 600,
      "updated_at": "2026-11-26T19:01:55Z",
      "source": "CURATOR_ADMIN"
    }
  ]
}
```

---

### 2.9. ТВ-каналы (Эфир)

#### `GET /api/v1/tv/channels`
Возвращает список категорий и эфирных ТВ-каналов для встроенного раздела «ТВ-каналы» (управление без цифровых кнопок пульта: `Вверх/Вниз` для переключения, `ОК` для горизонтальной ленты).

- Поддерживает `ETag` / `If-None-Match`.
- Относительные пути в `logo_url`, `stream_url`, `fallback_url` (например, `"/media/channels/pervy.webp"`, `"/proxy/tv/ch_01/index.m3u8"`) резолвятся клиентом относительно `beacon_base_url`; внешние абсолютные `http://`/`https://` ссылки также поддерживаются.

**Ответ `200 OK`:**
```json
{
  "version": "tv-2026-11-26",
  "categories": [
    { "category_id": "federal", "label": "Федеральные" },
    { "category_id": "movies", "label": "Фильмы" },
    { "category_id": "series", "label": "Сериалы" },
    { "category_id": "educational", "label": "Познавательные" }
  ],
  "channels": [
    {
      "channel_id": "ch_01",
      "number": 1,
      "name": "Первый канал",
      "category_id": "federal",
      "logo_url": "/media/channels/ch_01.webp",
      "stream_url": "/proxy/tv/ch_01/index.m3u8",
      "fallback_url": "/proxy/tv/ch_01/fallback.m3u8",
      "http_headers": {
        "User-Agent": "BeaconTV/1.0"
      },
      "current_program": "Время новостей"
    },
    {
      "channel_id": "ch_05",
      "number": 5,
      "name": "Мосфильм. Золотая коллекция",
      "category_id": "movies",
      "logo_url": "/media/channels/ch_05.webp",
      "stream_url": "/proxy/tv/ch_05/index.m3u8",
      "fallback_url": null,
      "http_headers": {},
      "current_program": "Любовь и голуби"
    }
  ]
}
```

> Вкладка **«Частые»** формируется на клиенте автоматически из локальной таблицы `tv_channel_stats` (по суммарному времени просмотра и времени последнего запуска), чтобы 4–5 любимых каналов всегда находились в самом начале горизонтальной ленты.

---

## 3. Протокол WebSocket (`/ws/v1/device/{device_id}`)

### 3.1. Подключение и жизненный цикл
- **URL:** `ws://<host>:<port>/ws/v1/device/{device_id}?profile_id={profile_id}`
- **Заголовок авторизации:** `X-Device-Token: <device_token>` (дополнительно допускается query `?token=...` для простоты отладки).
- **Активность:** соединение открыто только пока ТВ находится в лаунчере или нативном плеере. При уходе в фон (`onStop`, например, запуск VK Видео / Иви) клиент корректно шлёт `DEVICE_STATE: EXTERNAL_APP` и закрывает сокет (`1000 Normal Closure`), освобождая память. При возврате (`onStart`) немедленно переподключается.
- **Heartbeat:** клиент шлёт `{"type":"PING","ts":"..."}` каждые **25 сек**; сервер отвечает `{"type":"PONG","ts":"..."}`. Если ответа нет **10 сек**, клиент разрывает сокет и переподключается.
- **Reconnect backoff:** `2s → 4s → 8s → 15s → 30s` (максимум 30 сек, +0..1000ms случайного джиттера).
- **Доставка отложенных команд:** если куратор нажал `PIN_TO_TOP` или `SYNC_NOW`, пока ТВ был офлайн или в другом приложении, сервер хранит актуальный стейт и отдаёт его в `/api/v1/home` при следующем `onStart()` (для `REMOTE_PLAY` с TTL 60 сек — куратор сразу видит статус ТВ, что он офлайн или во внешнем приложении).

### 3.2. Входящие команды от сервера («Пульт куратора» → ТВ)

#### `REMOTE_PLAY` — немедленно открыть и запустить видео
```json
{
  "type": "REMOTE_PLAY",
  "command_id": "cmd_7741",
  "issued_at": "2026-11-26T19:10:00Z",
  "expires_at": "2026-11-26T19:11:00Z",
  "payload": {
    "title_id": "ttl_5501",
    "title_name": "Любовь и голуби",
    "episode_id": "ep_ttl_5501_movie",
    "position_sec": 0,
    "force_interrupt": true
  }
}
```
*Поведение ТВ:* если `expires_at` не истёк, ТВ сохраняет текущий прогресс (если что-то шло), шлёт `COMMAND_ACK (EXECUTED)`, показывает спокойное уведомление на **2 секунды** (*«Включаем: Любовь и голуби...»*), параллельно вызывает `/api/v1/playback/resolve` и запускает плеер. Для фильмов `episode_id` всегда передаётся в формате `ep_<title_id>_movie`.

#### `PIN_TO_TOP` — закрепить карточку первой на главном экране
```json
{
  "type": "PIN_TO_TOP",
  "command_id": "cmd_7742",
  "issued_at": "2026-11-26T19:12:00Z",
  "payload": {
    "title_id": "ttl_3011",
    "badge_text": "Посмотри сегодня",
    "expires_at": "2026-11-27T19:12:00Z"
  }
}
```
*Поведение ТВ:* шлёт `COMMAND_ACK (EXECUTED)` и в фоне обновляет `/api/v1/home`, ставя закреплённую карточку наверх.

#### `SYNC_NOW` — принудительно обновить витрину
```json
{
  "type": "SYNC_NOW",
  "command_id": "cmd_7743",
  "issued_at": "2026-11-26T19:15:00Z",
  "payload": {
    "scopes": ["HOME", "WATCHED", "CATALOG"]
  }
}
```
*Поведение ТВ:* сбрасывает `ETag` указанных разделов, тихо перезапрашивает данные и обновляет локальную SQLite (не сбивая текущий фокус пульта).

### 3.3. Исходящие сообщения от ТВ (ТВ → Beacon / смартфон куратора)

#### `DEVICE_STATE`
Отправляется при подключении WS, при смене экрана, при старте/паузе/остановке плеера и раз в 60 сек во время воспроизведения.

```json
{
  "type": "DEVICE_STATE",
  "ts": "2026-11-26T19:10:05Z",
  "payload": {
    "state": "NOW_PLAYING",
    "title_id": "ttl_1042",
    "title_name": "Тайны следствия",
    "episode_id": "ep_1042_s02_e04",
    "season_number": 2,
    "episode_number": 4,
    "position_sec": 1520,
    "duration_sec": 2880,
    "external_app_package": null
  }
}
```

Допустимые значения `state`: `IDLE` (на главном/каталоге), `NOW_PLAYING`, `PAUSED`, `ONBOARDING`, `EXTERNAL_APP`.

#### `COMMAND_ACK`
```json
{
  "type": "COMMAND_ACK",
  "ts": "2026-11-26T19:10:01Z",
  "payload": {
    "command_id": "cmd_7741",
    "status": "EXECUTED",
    "reason": null
  }
}
```
Допустимые `status`: `EXECUTED`, `REJECTED` (например, истёк `expires_at` или открыты настройки куратора), `DEFERRED`.

---

## 4. Полный перечень поведенческих событий (для алгоритма рекомендаций и decay)

Все события отправляются пакетно через `POST /api/v1/sync/events`.

| `event_type` | Категория | Когда генерируется на ТВ | Ключевые поля `payload` | Рекомендуемый эффект на сервере Beacon |
|---|---|---|---|---|
| `PLAYBACK_PROGRESS` | Прогресс | Каждые 15 сек (в SQLite) и при паузе/выходе; перед отправкой схлопывается по `(title_id, episode_id)` | `title_id`, `episode_id`, `season_number`, `episode_number`, `position_sec`, `duration_sec`, `is_rewatch` | Обновление «Продолжить просмотр» (LWW). |
| `EPISODE_COMPLETED` | Прогресс + Сигнал | Просмотрено ≥ 93% (порог из `remote_config`) | `title_id`, `episode_id`, `season_number`, `episode_number`, `watched_percent`, `next_episode_id`, `is_season_finale`, `is_series_finale` | Позитивный вес (+1.0). В «Продолжить» сразу ставится `next_episode_id` с `00:00`. Если `is_series_finale` или фильм — перенос в «Просмотренное». |
| `BINGE_CONTINUED` | Неявный (сильный +) | Автопереход или нажатие «Смотреть сейчас» на следующей серии | `title_id`, `from_episode_id`, `to_episode_id`, `trigger` (`AUTO_TIMER` \| `USER_CLICK`) | Сильный позитивный сигнал вовлечённости (+1.5). |
| `BINGE_CANCELLED` | Неявный (нейтр.) | Нажатие «Остановить» / `Назад` на плашке следующей серии | `title_id`, `from_episode_id`, `to_episode_id` | Нейтрально (человек просто решил лечь спать; не штрафовать!). |
| `BINGE_SLEEP_STOPPED` | Защита от засыпания | Автопереход остановлен после N серий без нажатий пульта | `title_id`, `paused_at_episode_id`, `unattended_count` | Не штрафовать; не засчитывать серии после сна. |
| `REWATCH_STARTED` | Неявный (сильный +) | Нажатие «Смотреть заново» в «Просмотренном» | `title_id`, `episode_id` | Очень сильный позитивный сигнал (+2.5); сбрасывает локальный прогресс для нового цикла просмотра. |
| `CARD_OPENED_AND_DISMISSED` | Неявный (слабый -) | Открыл карточку тайтла и нажал `Назад` без запуска видео | `title_id`, `source` (`HOME_SHELF` \| `CATALOG`), `dwell_time_ms` | При `dwell_time_ms >= 3000`: лёгкий негативный сигнал (-0.3) + временное понижение карточки на витрине (decay), чтобы не мозолила глаза. |
| `DROPPED_EARLY` | Неявный (сильный -) | Закрыл 1-ю серию сериала или фильм, посмотрев от 60 сек до 15 мин (< 25% длительности), и не возвращался | `title_id`, `episode_id`, `watched_sec`, `duration_sec`, `watched_percent` | Сильный негативный сигнал (-2.0) для жанровой связки; убрать из «Продолжить» после подтверждения или понизить приоритет. |
| `SURVEY_ANSWERED` | Явный (макс. вес) | Ответ в микро-опросе после фильма / сезона / сериала | `title_id`, `trigger` (`MOVIE_END` \| `SEASON_END` \| `SERIES_END`), `step1_choice` (`LIKED` \| `DISLIKED` \| `SKIPPED`), `step2_reason_code` (`nullable`), `auto_dismissed` | `LIKED`: +3.0; `DISLIKED`: -3.5 (с уточнением по `step2_reason_code`, например `BAD_VOICEOVER` не штрафует жанр!). Увеличивает `profile_confidence` и постепенно затухает частоту показа опросов. |
| `PLAYBACK_RECOVERY` | Технический | Watchdog перезапустил декодер `MS_OMX` | `title_id`, `episode_id`, `reason` (`POSITION_STALL` \| `VIDEO_FRAME_STALL` \| `BUFFER_STALL`), `attempt`, `resolution_height` | Логирование в админке куратора; не влияет на вкусы. |
| `PLAYBACK_ERROR` | Технический | Воспроизведение не удалось после 3 попыток | `title_id`, `episode_id`, `error_code`, `http_status`, `resolution_height` | Алерт куратору («Битая ссылка / несовместимый поток»). |
| `TV_CHANNEL_WATCHED` | Эфирное ТВ | При переключении ТВ-канала или выходе из раздела «ТВ-каналы» (если смотрели ≥ 5 сек) | `channel_id`, `watched_sec` | Учёт любимых эфирных каналов в профиле и статистика просмотра для куратора. |

### Механизм затухания микро-опросов (`survey_policy`)
Сервер рассчитывает `profile_confidence` (`0.0 .. 1.0`) на основе количества оценок и досмотренных тайтлов:
- `0.00 – 0.35` (старт): опрос на **100%** финалов фильмов/сезонов, `ask_step2: true`.
- `0.35 – 0.70` (калибровка): опрос на **50%** финалов (`cooldown_completed_titles: 1`), `ask_step2: true` только при `DISLIKED` или низкой уверенности в жанре.
- `0.70 – 1.00` (зрелый профиль): опрос **1 раз на 4–5** завершённых тайтлов (`cooldown_completed_titles: 4`), `ask_step2: false` (кроме неожиданных `DISLIKED`).

---

## 5. Требования к медиа-ассетам со стороны сервера (под MT5867 / 1 ГБ ОЗУ)

### 5.1. Изображения (Постеры и фоны)
Сервер Beacon обязан заранее (при парсинге) сжимать и ресайзить картинки. Телевизор **не должен** скачивать исходные постеры `1500×2250 JPEG` по 1.5 МБ.

| Тип ассета | Формат | Точный размер (px) | Целевой вес | HTTP-кэш |
|---|---|---|---|---|
| Постер карточки (`poster_url`) | **WebP** (lossy, q=78, без альфы) | **240 × 360** (2:3) | 15–35 КБ | `Cache-Control: public, max-age=604800, immutable` |
| Фон карточки тайтла (`backdrop_url`) | **WebP** (lossy, q=72, без альфы) | **640 × 360** (16:9) | 25–55 КБ | `Cache-Control: public, max-age=604800, immutable` |

- Не использовать анимированный WebP/GIF.
- URL должен содержать хэш/версию файла (например, `ttl_1042_v2_240x360.webp`), чтобы при смене постера кэш клиента обновлялся автоматически.

### 5.2. Видеопотоки и аудиокодеки под аппаратный декодер `MS_OMX`
| Параметр | Обязательно / Рекомендуется | Избегать на MT5867 |
|---|---|---|
| Протокол | **HLS (`.m3u8` + MPEG-TS `.ts`)** или прогрессивный **MP4 (`faststart`)** | DASH с частой сменой сегментов, MKV с нестандартными заголовками |
| Видеокодек | **H.264 (AVC)** High Profile, Level 4.0 / 4.1, **8-bit (`yuv420p`)**, SDR | HEVC 10-bit (Main10), AV1, VP9 4K, HDR10 / Dolby Vision |
| Разрешение и FPS | **1280×720** или **1920×1080**, 23.976 / 25 / 30 fps | 4K (2160p), 1080p 60 fps |
| Аудиокодек | **AAC-LC Stereo (2.0)**, 48 kHz, 128–192 kbps | DTS, TrueHD, Opus multi-channel, AC3/EAC3 5.1 (без стерео-даунмикса) |
| Качество / ABR | Отдавать **один фиксированный вариант** в `stream_url` под `max_height` (`1080p` или `720p`) + резервный `fallback_url` (`720p`) | Мастер-плейлисты с агрессивным авто-переключением 360p↔1080p (вешают `MS_OMX`) |

> **Ограничение нагрузки на сервер Beacon:** микро-сервер Beacon (ARM64) **не выполняет софтовый транскодинг видео на лету**. Сервер исключительно выбирает наиболее совместимый поток из доступных у источника (H.264 8-bit SDR + AAC 2.0, `1080p`/`720p`) и при необходимости легковесно проксирует HLS/MP4-трафик (при необходимости добавляя заголовки источника).

### 5.3. TTL ссылок на потоки и механизм обновления
1. **Предпочтительный режим (Beacon Proxy):** `stream_url` указывает на относительный локальный прокси-эндпоинт Beacon (`"/proxy/hls/{stream_id}/..."`). Если у сайта-донора истёк токен через 40 минут просмотра, Beacon **прозрачно** обновляет upstream-ссылку сам — ExoPlayer даже не замечает разрыва.
2. **Прямой режим (Direct URL):** если Beacon отдаёт прямую внешнюю ссылку (`https://...`) с ограниченным TTL, сервер обязан указать точный `expires_at` (минимум с запасом) и необходимые `http_headers`.
   - Если ExoPlayer получает HTTP `403` / `410` или `IOException` после истечения `expires_at` (или при восстановлении после нейтральной плашки *«Связь прервалась. Ждём сеть...»*), APK автоматически вызывает `POST /api/v1/playback/resolve` с `force_refresh: true`, пересоздаёт плеер и продолжает с последней сохранённой секунды.

---

## 6. Офлайн-синхронизация (Outbox) и разрешение конфликтов

### 6.1. Локальная запись и схлопывание (Coalescing)
1. Любое действие пользователя (прогресс каждые 15 сек, завершение серии, ответ на опрос, поведенческий сигнал) **сперва** атомарно пишется в локальный SQLite (`local_progress`, `outbox_events`) в режиме `WAL`.
2. Если сервер недоступен (перезагрузка Beacon, пропал Wi-Fi), события копятся в `outbox_events` со статусом `PENDING` (макс. 500 записей; старые `PLAYBACK_PROGRESS` по тому же `(title_id, episode_id)` **перезаписываются** на месте, чтобы не раздувать очередь).
3. При восстановлении связи APK отправляет очередь пачками по 30 событий через `POST /api/v1/sync/events`.
4. Удаление записи из `outbox_events` происходит **только** после того, как её `event_id` вернулся в `accepted_event_ids` или `duplicate_event_ids`.

### 6.2. Идемпотентность
- Сервер хранит таблицу обработанных `event_id` (TTL хранения — 30 дней).
- Повторная доставка того же `event_id` (например, из-за обрыва сети на получении HTTP-ответа) **не должна** повторно начислять веса рекомендаций и возвращается в `duplicate_event_ids`.

### 6.3. Коррекция рассинхрона часов (Clock Skew)
- Бюджетные Android TV без батарейки RTC после отключения электричества могут кратковременно стартовать с датой `2020-01-01` до синхронизации NTP.
- **Правило:** APK вычисляет `clock_offset_ms = server_time - System.currentTimeMillis()` при каждом `/health` и `/home` и корректирует `client_timestamp`. Если `client_timestamp` события отстаёт от времени сервера более чем на 24 часа и выглядит как дефолтная дата (`< 2025-01-01`), сервер подставляет `server_time` при приёме пакета.

### 6.4. Разрешение конфликтов прогресса
Конфликт возможен, если ТВ был офлайн, а куратор в админке отметил серии просмотренными (или тот же профиль открыли с другого устройства):
1. **Общее правило — Last-Write-Wins (LWW) по скорректированному `client_timestamp` / `updated_at`.**
2. **Исключение 1 (`EPISODE_COMPLETED` побеждает незавершённый прогресс):** если разница меток времени < 60 сек, событие завершения (`≥ 93%`) имеет приоритет над промежуточным тиком `PLAYBACK_PROGRESS`.
3. **Исключение 2 (`REWATCH_STARTED`):** событие с `is_rewatch: true` и более свежей меткой времени легитимно сбрасывает прогресс в `00:00` и выводит тайтл обратно в «Продолжить просмотр».
4. **Обратная синхронизация:** если на сервере есть более свежий прогресс, чем прислал ТВ, сервер возвращает его в `progress_overrides[]` ответа `POST /api/v1/sync/events`, и APK обновляет свою локальную БД.
