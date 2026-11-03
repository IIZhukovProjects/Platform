# Platform

Монорепозиторий Python-платформы сборки и деплоя из бизнес-кода и YAML.
Сейчас доступны модели предметных областей, mock API для всего фронта и первый
управляющий контур VPS: PostgreSQL, отдельный worker, SSH onboarding, WireGuard
и VPS-агент с управлением конфигурацией, lifecycle и HTTP ingress.
Автоматический CD/codegen ещё предстоит реализовать. Для SPA добавлен пустой
React/TypeScript-каркас и nginx, без страниц и бизнес-функций.

## Структура монорепозитория

```text
frontend/                         React/TypeScript-каркас и nginx
backend/
  app.py                          сборка приложения, mock/control
  api/                            HTTP-разделы: routers, requests, mock
    common/                       пагинация, ответы, fixtures, HTTP helpers
    projects/, applications/, vps/, deployments/, data/, ...
  modules/                        предметные модели и бизнес-логика
    projects/, vps/, delivery/, data/
    identity/, secrets/, observability/, system/
  common/                         общие типы и ошибки
  unsorted/                       ещё не разобранные адаптеры
  workers/vps/                    VPS task executor и observations
  Dockerfile                      targets api и vps_worker
agent/                            самостоятельный агент VPS
deploy/mesh/                      общая инфраструктура WireGuard
compose*.yaml                     точки запуска платформы
scripts/, tests/, docs/           общие инструменты и документация
```

Зависимости: `api → modules → common`. Входные HTTP-модели находятся в requests.py,
предметные сущности — в восьми modules. Пустые service/repository удалены.
Реальный VPS HTTP-слой сохранён, остальные разделы подключают синтетические ответы.
`PLATFORM_MODE=mock|control` выбирает режим; control сохраняет приоритет VPS-маршрутов.
Контекстные ресурсы проектов/приложений используют общий сервис проверки принадлежности.

Будущие worker types будут соседями `backend/workers/vps`; таблицы задач пока
не разделяются. `.ruff_cache/` — удаляемый кеш Ruff, исключённый из Git/Docker.

**Текущий этап — рефакторинг без запуска приложения и тестов.** Тесты не менялись;
предыдущие отчёты о проверках относятся к структуре до этого переноса.
Подробности — [Backend README](backend/README.md).

## Каркас frontend

При обычном `docker compose up` nginx отдаёт собранный React на
`http://127.0.0.1:8080` и проксирует `/api` (включая WebSocket), `/docs` и
`/openapi.json` к API. Deep links получают `index.html`; API404 остаётся API404.
Порт можно задать через `PLATFORM_FRONTEND_PORT`. Приложение намеренно пустое.

Для frontend-разработки нужен Node22.12+ (в Docker используется Node24):

```sh
cd frontend
npm ci
npm run dev
# production build:
npm run build
```

Vite dev server проксирует `/api` к локальному API на8000. Production bundle
раздаёт nginx, Node в итоговом frontend-контейнере отсутствует.

## Запуск управляющего контура

Нужны Python 3.12+, Docker с Compose и поддержка Linux TUN/WireGuard в среде Docker.
Контейнер `mesh` использует `/dev/net/tun` и `NET_ADMIN`; API и worker работают
в его сетевом namespace. На Docker Desktop соответствующие возможности должны
быть доступны в Linux VM.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python scripts/init_local.py
docker compose --env-file "$HOME/.config/platform/local/config.env" up -d --build
```

`init_local.py` создаёт приватные `~/.config/platform/local/config.env` и каталог
состояния вне репозитория, не выводит секреты и не перезаписывает существующие
ключи. Сохраняйте encryption key: без него credentials в БД не расшифровать.
Каталог можно выбрать через `PLATFORM_CONFIG_DIR`.

Прямой API доступен только локально: `http://127.0.0.1:8000`, health — `/healthz`,
Swagger — `/docs`, OpenAPI — `/openapi.json`. Реальные VPS-ручки требуют
`Authorization: Bearer <PLATFORM_CONTROL_TOKEN>`; значение берётся из приватного
`config.env`, не вставляется в URL. Это начальная operator-аутентификация, не готовый
пользовательский вход/ACL. Часть оставшихся доменов пока обслуживается mock API;
их демонстрационная аутентификация не даёт доступа к реальным VPS-командам.

## Добавление VPS

`POST /api/v1/vps` принимает JSON:

```json
{
  "name": "node-01",
  "ssh": {
    "host": "vps.example.com",
    "port": 22,
    "username": "root",
    "privateKey": "<PEM из приватного источника>",
    "expectedFingerprint": "SHA256:<проверенный fingerprint>"
  }
}
```

Вместо `privateKey` можно передать `password`. Передавайте credential только
в теле HTTPS-запроса либо через локальный loopback; не записывайте настоящий JSON
в Git. Нужны заголовки Bearer и уникальный `Idempotency-Key`.
API возвращает `202` и Operation; worker выполняет установку асинхронно.
Статус читается через `GET /api/v1/operations/{id}`, VPS — `/api/v1/vps/{id}`.

Первый VPS становится hub `10.77.0.1`, контроллер получает `10.77.0.2`, следующие
узлы — адреса начиная с `.3`. Одним SSH installer устанавливается минимальный Python-агент. Затем сам агент
настраивает Docker/Compose, WireGuard, private DNS и собственный nginx. Поддерживается Debian/Ubuntu с systemd и root либо
passwordless sudo. Для подключения нужны SSH и доступный UDP/51820 hub; agent
TCP/9080 слушает только private IP и не должен публиковаться в интернет.
Cloud firewall скрипт не меняет.

Без `expectedFingerprint` первое SSH-подключение использует TOFU; следующий
изменившийся ключ отклоняется. Полученный от сервера fingerprint не равнозначен
независимой проверке ключа. Подробности — [private network](docs/network.md).

После onboarding доступны observations, команды argv, их статус/logs/cancel,
Compose-проекты и действия start/stop/restart/status над сервисами. У текущего
operator token административные полномочия; не выдавайте его пользователям
приложений. Эти команды ещё не являются release/deployment/CD контрактом.

## Только mock API для разработки фронта

```sh
docker compose -f compose.mock.yaml up --build
```

Либо без Docker:

```sh
.venv/bin/uvicorn platform_backend.app:app --reload
```

Mock работает без PostgreSQL и не выполняет SSH, SQL или обращения к облаку.
Демонстрационные изменения хранятся в памяти одного процесса и сбрасываются при
рестарте. Не запускайте несколько replicas mock API и не передавайте настоящие
credentials. Для обеих Compose-конфигураций используется порт 8000: запускайте
их по отдельности.

## Проверки и документы

```sh
.venv/bin/python -m pytest
```

Unit/contract tests не заменяют проверку между реальными VPS и Linux WireGuard.
Сценарии с Docker/внешними узлами требуют отдельной доступной среды.

- [Текущая архитектура](docs/architecture.md)
- [Чеклист модулей](docs/module-checklist.md)
- [Покрытие mock API](docs/api-coverage.md)
- [Сеть и onboarding](docs/network.md)
- [Настройка VPS агентом](docs/host-config.md)
- [Управление агентами и состояние](docs/agents.md)
- [Реальный VPS API](docs/vps-api.md)
- [Несколько FQDN на одной VPS](docs/ingress.md)
- [Исходный контракт фронта](docs/frontend-api.md)
- [Целевая архитектура](docs/backend-architecture.md)

[Отчёт о проверках и границах реализации](docs/verification.md).


Проверенный двухсерверный контур работает на VPS1 (платформа) и VPS2 (агент).
Локальный pilot controller остановлен: не запускайте его одновременно с VPS1
с тем же WireGuard ключом. Действующая БД и приватная конфигурация находятся на
VPS1. Обновление, доступ к API через SSH tunnel и повторение сценария описаны
в [ручной сквозной проверке](docs/vps-e2e.md).

Не создавайте новую конфигурацию поверх существующего тома PostgreSQL: сохраняйте
исходные encryption key и DB password. Smoke-скриптам можно передать env через
`PLATFORM_ENV_FILE`; они не выводят credentials.
