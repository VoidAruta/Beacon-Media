# AGENTS.md — Контекст проекта «Beacon-Media» (Beacon Control Panel)

Этот проект выполняется под управлением легковесного супервизора **Beacon Control Panel** без Docker.

## 1. Среда выполнения и изоляция
- **Тип проекта:** `web` (`service` — демон 24/7, `web` — HTTP/API сервер с `$PORT`, `job` — задача по расписанию/вручную).
- **Рантайм:** `python` (рабочая директория: `/root/beacon/projects/Beacon-Media`, команда: `.venv/bin/python run.py`).
- **Привязанные секреты:** TMDB_API_KEY
- **Переменные окружения (ключи):** PROJECT_GROUP
- **Изолированные каталоги:** `TMPDIR=/root/beacon/projects/Beacon-Media/.tmp`, `HOME=/root/beacon/projects/Beacon-Media/.home`, виртуальное окружение Python: `.venv/bin/python`.
- **Логирование:** весь вывод `stdout` и `stderr` пишется напрямую в файловый дескриптор лога (`buffering=0`, без `subprocess.PIPE`). Всегда используйте `flush=True` в `print()`.

## 2. Встроенный SDK (`import beacon` или `import hub`)
В Python (`PYTHONPATH`) и Node.js (`NODE_PATH`) автоматически доступен встроенный SDK:

```python
import beacon  # (также поддерживается: import hub)

# 1. Отправка уведомлений в Telegram / ntfy / Webhook
beacon.notify("Парсинг завершён успешно", level="info")  # 'info' | 'warn' | 'error'

# 2. Безопасное чтение секретов и куки (значения читаются из файлов 0600, не светятся в /proc/*/environ)
api_key = beacon.secret("MY_API_KEY")
cookies = beacon.secret("Beacon-Media_cookies")  # для типа cookie_json возвращает list[dict]

# 3. Сигнал об устаревших куки (зажигает красный баннер в UI и шлёт алерт в Telegram)
beacon.cookies_expired("Beacon-Media_cookies", note="Требуется повторный вход")

# 4. Блокирующий запрос 2FA / СМС-кода у владельца (через веб-панель или Reply в Telegram)
code = beacon.ask("Введите код подтверждения из СМС:", timeout=300)

# 5. Персистентное Key-Value состояние проекта в SQLite (переживает рестарты)
last_id = beacon.state.get("last_id", default=0)
beacon.state.set("last_id", last_id + 1)
```

## 3. Правила безопасности для ИИ-агентов
1. **Никогда не хардкодьте секреты и токены** в исходном коде — используйте `beacon.secret("<NAME>")` или переменные из `project.yaml`.
2. **Не выходите за пределы рабочей директории проекта** (`..` / абсолютные системные пути заблокированы).
3. Для установки пакетов используйте файл `requirements.txt` (Python) или `package.json` (Node.js) и инструмент `install_dependencies`.
