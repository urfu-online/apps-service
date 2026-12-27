# CLI и UI

Платформа предоставляет терминальный CLI (`platform`) и веб-интерфейс (NiceGUI).

## Platform CLI

Python CLI на Typer. Установка:

```bash
cd _core/platform-cli && ./install.sh
```

| Команда | Описание |
|---|---|
| `platform list` | Сервисы со статусом (Rich-таблица) |
| `platform new <name> [public\|internal]` | Создать сервис из шаблона |
| `platform deploy <svc> [--build] [--pull]` | Деплой |
| `platform stop <svc>` | Остановка |
| `platform restart <svc>` | Перезапуск |
| `platform logs <svc> [-f] [-n N]` | Логи |
| `platform status [<svc>]` | Статус + метрики Docker |
| `platform backup <svc>` | Запустить бэкап (через Master API) |
| `platform reload` | Перезагрузить Caddy |
| `platform info` | Общая информация о платформе |

### CLI → Master (`master_url`)

Команды, ходящие в Master API (`info`, `status`, `backup`), берут адрес из
`master_url` (`.ops-config.yml` / `.ops-config.local.yml`); дефолт —
`http://localhost:8001`.

В production порт Master на хост **не публикуется**, поэтому адрес идёт
через Caddy `/admin`:

```yaml
# .ops-config.local.yml (gitignored; CLI deep-merge'ит его поверх .ops-config.yml)
master_url: https://<PLATFORM_DOMAIN>/admin
```

`install-server.sh` (и `update-platform.sh`) прописывают это значение
идемпотентно в `.ops-config.local.yml`; тот же `MASTER_URL` фиксируется в
`.platform-credentials` (внутренний адрес `http://platform-master:8000`
доступен внутри `platform_network` и указан там комментарием). Caddy-роут
subfolder снимает префикс (`uri strip_prefix /admin`), так что
`https://<domain>/admin/api/...` приходит в Master как `/api/...`; action
формы логина строится из `X-Forwarded-Prefix`.

!!! note "Self-signed сертификат (стенды)"
    На стендах с внутренним CA Caddy / self-signed TLS верификация
    отключается переменной окружения `PLATFORM_SSL_VERIFY=false`
    (в `PLATFORM_ENV=production` верификация принудительна).

## Веб-интерфейс (NiceGUI)

Master Service запускает UI внутри контейнера на порту **8000**; в production порт на хост не публикуется.

- **Production:** UI доступен только через Caddy — `https://<PLATFORM_DOMAIN>/admin` (логин обязателен).
- **Dev-профиль** (`docker-compose.dev.yml`): порт проброшен только на loopback — `http://127.0.0.1:8001`.

```bash
# production (через Caddy)
https://<PLATFORM_DOMAIN>/admin

# локальная разработка (dev compose)
http://127.0.0.1:8001
```

### Страницы

| Страница | Что показывает |
|---|---|
| **Главная** (`/`) | Сводка: кол-во сервисов, статус, типы |
| **Сервисы** (`/services`) | Таблица с фильтрами |
| **Логи** (`/logs`) | Фильтрация по сервису, времени, поиск |
| **Бэкапы** (`/backups`) | Список бэкапов; restore/delete — заглушки |

Детальная страница сервиса (`/services/{name}`) — редирект на `/services`.

### Аутентификация

| Режим | Как войти |
|---|---|
| **Builtin** | Логин/пароль из SQLite (по умолчанию в docker-compose) |
| **Keycloak** | OAuth2 redirect (нужен внешний Keycloak) |

## API

FastAPI API слушает порт **8000** внутри контейнера Master (в production напрямую на хосте не публикуется — доступ через Caddy `/admin` или `docker exec platform-master curl ...`; в dev-профиле — `http://127.0.0.1:8001`):

- **Swagger UI** → `/docs`
- **ReDoc** → `/redoc`
- **Базовый путь API** → `/api/`

!!! warning "Аутентификация в API"
    Все эндпоинты требуют Bearer-токен. Endpoints для login/token issuance **нет** — токен нужно получать externally (Keycloak напрямую или через builtin auth напрямую).
