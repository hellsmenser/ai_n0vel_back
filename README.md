# Оркестратор для генерации сцен визуальной новеллы

Python-оркестратор принимает задачи из MongoDB, формирует метаданные истории и JSON-сцены строгого контракта v1, а затем атомарно публикует их для Ren'Py-клиента. По умолчанию используется полностью локальный детерминированный provider; опционально доступен ограниченный OpenAI-compatible JSON adapter для локальной или внешней модели.

Связанный Ren'Py-клиент: [hellsmenser/ai_n0vel](https://github.com/hellsmenser/ai_n0vel).

## Структура
- `main.py` — точка входа.
- `core/scene_generator.py` — demo-генератор v1; принимает task id как `scene_id` и использует только ресурсы текущего Ren'Py-клиента.
- `core/scene_contract.py` — dependency-free проверка v1 перед публикацией.
- `core/story_contract.py` — строгие контракты `story_request`, `story_metadata` и сохраняемого story context.
- `core/gateway.py` — граница provider и детерминированная offline-реализация.
- `core/openai_provider.py` — ограниченный OpenAI-compatible JSON adapter.
- `core/task_repository.py` — атомарные claim/lease/retry/recovery операции.
- `core/task_manager.py` — polling, двухфазная генерация metadata → scene и атомарная публикация `temp → fsync → replace → reread`.
- `core/logger.py` — логирование.
- `config/env.py` — загрузка переменных окружения (`python-dotenv`).
- `logs/` — ротационные логи (создаются при запуске).
- `Novel/game/scenes/` — целевые JSON-файлы сцен (создаётся автоматически).
- `docker-compose.yml` — локальная MongoDB replica set и оркестратор.
- `PROJECT_STATUS.md` и `docs/` — общий статус и журнал архитектурных решений.

Контракт допускает необязательный объект `ui` с `theme_id`, `palette_id` и `font_pack_id`. Канонический источник рекомендаций — `task.payload.ui`; временно поддерживается fallback из `task.ui`. Отсутствие `ui` сохраняет legacy/default поведение, а неизвестный корректный ID принимает контракт и безопасно обрабатывает fallback клиента.

## Переменные окружения
Приложению нужны:
- `MONGO_URI` — строка подключения к MongoDB (например: `mongodb://user:pass@host:27017/?authSource=admin`).
- `MONGO_DB_NAME` — имя базы данных (опционально, по умолчанию `default_db`).
- `AI_PROVIDER` — `deterministic` (по умолчанию, без сети) или `openai_compatible`.
- `AI_BASE_URL` и `AI_MODEL` — обязательны только для `openai_compatible`.
- `AI_API_KEY` — необязательный Bearer token; локальные OpenAI-compatible endpoints могут работать без него.
- `AI_TIMEOUT_SECONDS` — timeout одного provider-вызова, больше 0 и меньше 120 секунд.

Перед запуском контейнера задайте как минимум `MONGO_URI`.

## Полный локальный запуск

Расположите client и backend рядом:

```text
workspace/
├── ai_n0vel/
└── ai_n0vel_back/
```

Из каталога `ai_n0vel_back`:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Compose поднимает MongoDB 7 с replica set, инициализирует его и запускает оркестратор. Каталог клиента монтируется по `NOVEL_CLIENT_PATH`; по умолчанию это `../ai_n0vel`. MongoDB публикует порт `27017` для локального Ren'Py-клиента и не предназначена для недоверенной сети.

Проверка конфигурации без запуска контейнеров:

```powershell
docker compose config --quiet
```

Остановка с сохранением именованного volume базы:

```powershell
docker compose down
```

## Локальный запуск (без контейнера)
```cmd
pip install -r requirements.txt
set MONGO_URI=mongodb://localhost:27017
set MONGO_DB_NAME=mydb
python main.py
```
(На PowerShell используйте `$env:MONGO_URI=...`.)

## Dockerfile
`Dockerfile` создан на базе `python:3.12-slim`:
- Кеширование зависимостей через отдельную копию `requirements.txt`.
- Непривилегированный пользователь `appuser`.
- Автоматическое создание директорий `logs` и `Novel/game/scenes`.
- Стартовая команда: `python main.py`.

## .dockerignore
Исключает: логи, кеши, VCS, IDE-файлы, виртуальные окружения.

## Сборка образа
Из корня проекта (`orchestrator`):
```cmd
docker build -t orchestrator:latest .
```

## Запуск контейнера
Минимально (только обязательная переменная):
```cmd
docker run --rm -e MONGO_URI=mongodb://host:27017 orchestrator:latest
```
С указанием имени базы:
```cmd
docker run --rm ^
  -e MONGO_URI=mongodb://host:27017 ^
  -e MONGO_DB_NAME=mydb ^
  orchestrator:latest
```
(В Windows `cmd` символ `^` переносит команды на новую строку.)

Запуск с маунтом локальной директории для логов и сцен:
```cmd
mkdir data_logs
mkdir data_scenes
docker run --rm ^
  -e MONGO_URI=mongodb://host:27017 ^
  -v %cd%\data_logs:/app/logs ^
  -v %cd%\data_scenes:/app/Novel/game/scenes ^
  orchestrator:latest
```

## Тест генератора сцен отдельно
Можно выполнить генерацию без подключения к MongoDB:
```cmd
docker run --rm orchestrator:latest python -m core.scene_generator > scene_sample.json
```
Это вызовет модуль напрямую, не стартуя основной цикл.

Полная локальная проверка генератора, валидатора и публикации:

```cmd
python -m py_compile core\gateway.py core\story_contract.py core\openai_provider.py core\task_repository.py core\task_manager.py
python -m unittest discover -v
```

Текущий suite: `82/82`; он покрывает story/scene contracts, двухфазный Gateway, bounded JSON adapter, atomic claim/lease/recovery, capped retry, безопасную публикацию, optional UI, фиксированные слоты персонажей и terminal `choice`. Клиент создаёт successor только после выбора; predecessor хранит полный `choice_resolution`, а backend проверяет историю и канонизирует текст выбранного варианта из валидированной предыдущей сцены. Unit suite не выполняет сетевых запросов.

Невалидный/отсутствующий результат и ошибка записи переводят задачу в `error` со структурированным кодом. Статус `done` устанавливается только после проверки контракта, атомарной записи, повторного чтения и проверки `scene_id == task_id`. Действие `music` намеренно не генерируется до появления handler и аудиоресурсов в клиенте.

## Завершение работы
Контейнер завершается при остановке процесса. Для длительной работы используйте перезапуск:
```cmd
docker run -d --restart=unless-stopped -e MONGO_URI=mongodb://host:27017 orchestrator:latest
```

## Типичные проблемы
1. Ошибка подключения: проверьте корректность `MONGO_URI` и сетевую доступность БД.
2. Пустые логи: убедитесь, что директория смонтирована корректно (права записи для непривилегированного пользователя внутри контейнера).
3. Задача не обрабатывается: проверьте `status`, `retry_at`, `lease.until` и структурированное поле `error`. Worker использует polling и автоматически возвращает просроченные lease в работу.

## Обновление образа
После изменения зависимостей:
```cmd
docker build --no-cache -t orchestrator:latest .
```
