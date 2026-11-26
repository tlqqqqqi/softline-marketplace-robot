# mprobot - робот по работе с маркетплейсами ПО

Сервис мониторит площадки малых закупок, находит запросы на программное обеспечение, квалифицирует
их (оценка x/5 по условиям оплаты, договора, ТЗ, сроку и наличию в каталоге), подбирает позиции
в каталоге магазина, считает оценку маржи и готовит КП (DOCX + PDF). Менеджер видит ранжированный
список сделок, утренний e-mail с Excel и КП и Telegram-уведомления о сделках 5/5.

Статус: каркас (Wave 0) - контракты, схема БД, транспорт, сборщик, LLM-слой. Площадки, каталог,
оценка, КП, интерфейс и доставка добавляются параллельными ветками.

## Устройство

```
mprobot/config.py        настройки из окружения (.env), секреты только через env
mprobot/core/            модели (LotCandidate), стадии конвейера, сборщик (runner), поисковые слова
mprobot/sources/         HTTP-транспорт (direct / ru / gov), контракт плагина, реестр, platforms/<id>.py
mprobot/llm/             OpenRouter: цепочка моделей с fallback, журнал вызовов llm_calls, санитайзер
mprobot/db/              модели SQLAlchemy 2 (async), сессия; migrations/ - alembic
mprobot/web/             FastAPI; schemas.py - контракт JSON для интерфейса
mprobot/worker.py        один процесс, ведёт лоты по стадиям
```

Конвейер: collect -> prefilter -> classify -> read_docs -> match -> score -> kp -> notify
(`mprobot/core/stages.py`). Факты и арифметика - в скриптах, LLM только для суждений.

## Запуск для разработки

Нужны Docker, [uv](https://docs.astral.sh/uv/) и Python 3.12.

```bash
cp .env.example .env          # заполнить нужные ключи; пустое значение = значение по умолчанию
scripts/bootstrap.sh          # Postgres 17 на 127.0.0.1:5433, своя БД для чекаута, uv sync, миграции
uv run pytest -q              # тесты (БД-тесты пересоздают схему своей базы)
uv run ruff check mprobot tests
uv run uvicorn mprobot.web.app:app --reload   # API, /api/health
uv run python -m mprobot.worker               # воркер
```

Каждый git worktree получает на общем dev-сервере две базы: рабочую и отдельную `<имя>_test`
(`scripts/bootstrap.sh` в корне worktree). Тесты работают только с `TEST_DATABASE_URL` и
отказываются чистить базу, имя которой не оканчивается на `_test`. Перед удалением worktree:
`scripts/bootstrap.sh --drop`. В `.env` скрипт только дописывает недостающие `DATABASE_URL` и
`TEST_DATABASE_URL`; существующие строки (в том числе секреты) никогда не меняются.

Проверка каркаса целиком (свежий worktree, установка из lock-файла, миграция с нуля, двойной сбор
тестовой площадки): `scripts/exit_test.sh`.

## Новая площадка

Файл `mprobot/sources/platforms/<id>.py` с классом-наследником `BaseSource` и `DESCRIPTOR =
SourceDescriptor(id=..., title=..., transport="direct"|"ru"|"gov", allowlist=frozenset({...}),
factory=lambda settings, client: MySource(client))`. Реестр находит модуль сам; общий файл
регистрации не нужен. Пример - `platforms/fixture.py`.
