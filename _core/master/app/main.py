import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from nicegui import ui

from app.config import settings
from app.core.access import (
    AccessGuard,
    AuthMode,
    authorized_page,
    install_socket_auth,
)
from app.core.audit import AuditSink
from app.core.middleware import MasterAccessMiddleware
from app.core.security import KeycloakAuthProvider, BuiltInAuthProvider, set_auth_provider
from app.core.database import get_async_db, AsyncSessionLocal
from app.services.backup_scheduler import ScheduledBackupRunner, backup_scheduler
from app.services import ServiceDiscovery
from app.services.discovery import _is_service_config_file
from app.services.config_catalog import ServiceConfigCatalog
from app.repositories.config_projection import ConfigProjection
from app.services.health_checker import HealthChecker
from app.services.caddy_manager import CaddyManager
from app.services.notifier import TelegramNotifier, AppriseNotifier
from app.services.docker_manager import DockerManager
from app.services.log_manager import LogManager
from app.api.routes import services, deployments, logs, backups, health, users, tls
from app.ui.theme import apply_theme

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# ГЛОБАЛЬНЫЕ ОБЪЕКТЫ
# ──────────────────────────────────────────────

_background_tasks: list[asyncio.Task] = []

# Таймаут graceful shutdown: 10 секунд на остановку всех воркеров,
# после чего незавершённые задачи форс-канселятся.
SHUTDOWN_TIMEOUT_SECONDS = 10.0
# Ограниченный timeout отмены per-service задач планировщика (kill процессов).
SCHEDULER_CANCEL_TIMEOUT_SECONDS = 5.0


# ──────────────────────────────────────────────
# LIFESPAN УПРАВЛЕНИЕ
# ──────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Инициализация и очистка ресурсов при старте/остановке приложения."""
    await startup_tasks(app)
    yield
    await shutdown_tasks(app)


async def startup_tasks(app: FastAPI):
    """Задачи при запуске приложения."""
    # Uvicorn настраивает только свои логгеры; root-логгер без handler'а
    # отбрасывает INFO-записи, включая структурный аудит `master.audit`.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info(
        f"SECRET_KEY loaded, length={len(settings.SECRET_KEY)}, "
        f"source={'env' if os.getenv('SECRET_KEY') else 'default'}, env={settings.ENV}"
    )
    from app.core.database import db_manager
    db_manager.create_tables()

    # Аутентификация. Ошибка инициализации провайдера не валит старт:
    # фактический UI-режим становится read_only (fail-closed), а API-запросы
    # без валидируемого токена отклоняются middleware.
    auth_provider = None
    try:
        auth_provider = (
            BuiltInAuthProvider()
            if settings.AUTH_PROVIDER == "builtin"
            else KeycloakAuthProvider()
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed, не блокируем старт
        logger.error(
            "Auth provider initialization failed; fail-closed read_only mode: %s",
            type(exc).__name__,
        )
    app.state.auth_provider = auth_provider
    set_auth_provider(auth_provider)

    app.state.audit_sink = AuditSink()
    access_guard = AccessGuard(
        auth_provider=auth_provider,
        auth_mode=AuthMode.from_value(settings.MASTER_UI_AUTH_MODE),
    )
    app.state.access_guard = access_guard
    app.state.ui_auth_mode = access_guard.effective_mode
    if access_guard.effective_mode is AuthMode.READ_ONLY:
        logger.warning(
            "Master UI auth mode is read_only (configured=%s, provider_available=%s): "
            "mutations are forbidden",
            settings.MASTER_UI_AUTH_MODE,
            access_guard.is_provider_available(),
        )

    # Инициализация сервисов; core_root — единый резолвер (B4: sibling _core
    # рядом с services/ или явный CORE_PATH из Settings).
    from app.core.paths import resolve_core_root

    app.state.discovery = ServiceDiscovery(
        settings.SERVICES_PATH,
        core_root=str(resolve_core_root(settings.SERVICES_PATH, settings)),
    )

    # SQL-проекция декларативного конфига (T2.1, ADR-005): FS-манифест —
    # authority; каждый scan_all() (startup/watch/rescan) синхронизирует
    # проекцию через зарегистрированный хук до перегенерации Caddy.
    app.state.config_catalog = ServiceConfigCatalog(
        ConfigProjection(db_manager.SessionLocal)
    )
    app.state.discovery.set_config_sync(app.state.config_catalog.sync)

    app.state.health_checker = HealthChecker()
    app.state.caddy = CaddyManager(settings.CADDY_CONFIG_PATH)
    
    # Два отдельных notifier: Telegram для общих уведомлений, Apprise для бэкапов
    app.state.telegram_notifier = TelegramNotifier(
        bot_token=settings.TELEGRAM_BOT_TOKEN,
        chat_ids=settings.TELEGRAM_CHAT_IDS
    )
    app.state.apprise_notifier = AppriseNotifier(urls=settings.NOTIFY_URLS)
    
    # Для обратной совместимости оставляем app.state.notifier = TelegramNotifier
    app.state.notifier = app.state.telegram_notifier
    
    app.state.docker = DockerManager(notifier=app.state.telegram_notifier)

    # Прикладной фасад сервисных операций (ADR-004 §2/§6, T4.2): UI/API
    # вызывают deploy/restart/stop только через него (Principal,
    # require_mutation, AuditEvent service.mutation).
    from app.application.service_operations import ServiceOperations

    app.state.service_operations = ServiceOperations(
        discovery=app.state.discovery,
        docker=app.state.docker,
        audit_sink=app.state.audit_sink,
        caddy=app.state.caddy,
    )
    app.state.log_manager = LogManager(
        docker_manager=app.state.docker,
        cache_ttl=settings.LOG_CACHE_TTL,
        cache_size=settings.LOG_CACHE_SIZE,
        safe_export_path=Path(settings.DATA_DIR) / "log_exports"
    )

    # Прикладной фасад логов (T1.4): UI/API обращаются к нему, а не к
    # app.state.log_manager напрямую; экспорт пишет AuditEvent(logs.export).
    from app.application.log_operations import LogOperations

    app.state.log_operations = LogOperations(
        log_manager=app.state.log_manager,
        discovery=app.state.discovery,
        audit_sink=app.state.audit_sink,
    )

    # Kopia-интеграция (ADR-006, T2.4): connection config, resolver, CLI
    # gateway, locks и фасад собираются один раз в composition root.
    from app.application.backup_operations import BackupOperations
    from app.repositories.backup_repository import BackupRepository
    from app.services.kopia import (
        KopiaCliGateway,
        KopiaConnectionConfig,
        OperationLocks,
        ServicePathResolver,
    )

    kopia_config = KopiaConnectionConfig.from_settings(
        settings,
        dry_run=bool(getattr(settings, "DRY_RUN_BACKUP", False)),
    )
    backup_resolver = ServicePathResolver.from_config(kopia_config)
    backup_gateway = KopiaCliGateway(kopia_config, path_resolver=backup_resolver)
    backup_locks = OperationLocks(
        default_timeout_s=kopia_config.timeouts.lock_timeout_s
    )
    app.state.kopia_config = kopia_config
    app.state.backup_locks = backup_locks

    # Прикладной фасад бэкапов (T1.5/T2.4) — единственный вход UI/API к
    # бэкапам; репозиторий открывает короткоживущую сессию на операцию через
    # AsyncSessionLocal (session factory), без общего AsyncSession.
    backup_repository = (
        BackupRepository(AsyncSessionLocal)
        if AsyncSessionLocal is not None
        else None
    )
    app.state.backup_operations = BackupOperations(
        repository=backup_repository,
        gateway=backup_gateway,
        catalog=app.state.config_catalog,
        resolver=backup_resolver,
        locks=backup_locks,
        audit_sink=app.state.audit_sink,
        lock_timeout_s=kopia_config.timeouts.lock_timeout_s,
    )

    if AsyncSessionLocal is None:
        logger.warning(
            "AsyncSessionLocal not configured; BackupRepository unavailable "
            "(scheduled operations will return typed errors)"
        )
    
    # Проверка legacy таблиц (старый BackupManager)
    if AsyncSessionLocal:
        try:
            from sqlalchemy import inspect, text
            from sqlalchemy.ext.asyncio import AsyncSession
            async with AsyncSessionLocal() as session:
                # Проверяем существование таблиц старого BackupManager
                inspector = inspect(session.get_bind())
                legacy_tables = ['backups', 'backup_schedules', 'restore_jobs']
                existing = [t for t in legacy_tables if inspector.has_table(t)]
                if existing:
                    logger.warning(
                        f"Legacy backup tables detected: {existing}. "
                        "These tables are no longer used by the backup subsystem. "
                        "Consider migrating data or dropping tables."
                    )
        except Exception as e:
            logger.debug(f"Could not check legacy tables: {e}")

    # Первоначальная настройка: scan_all() → catalog.sync(manifests) (хук
    # discovery + явный идемпотентный sync) → caddy.regenerate_all → фоновые
    # задачи. Планировщик стартует только после синхронизации каталога и DI
    # фасада/gateway (T2.1/T2.6, ADR-005/ADR-006).
    await app.state.discovery.scan_all()
    app.state.config_catalog.sync(app.state.discovery.services)
    await app.state.caddy.regenerate_all(app.state.discovery.services)

    app.state.backup_scheduler = ScheduledBackupRunner(
        catalog=app.state.config_catalog,
        operations=app.state.backup_operations,
        notifier=app.state.apprise_notifier,
        poll_interval_s=settings.BACKUP_SCHEDULER_POLL_INTERVAL_S,
        max_concurrency=settings.BACKUP_SCHEDULER_MAX_CONCURRENCY,
        backoff_base_s=settings.BACKUP_SCHEDULER_BACKOFF_BASE_S,
        backoff_max_s=settings.BACKUP_SCHEDULER_BACKOFF_MAX_S,
        cancel_timeout_s=SCHEDULER_CANCEL_TIMEOUT_SECONDS,
    )

    # Запуск фоновых задач
    background_tasks = [
        health_check_loop(app),
        watch_services_changes(app),
        backup_schedule_loop(app),
    ]
    _background_tasks.extend(asyncio.create_task(task) for task in background_tasks)

    await app.state.telegram_notifier.send("🚀 Platform Master Service started")


async def shutdown_tasks(app: FastAPI):
    """Корректная остановка приложения.

    Шаги (каждый обёрнут в try/except, чтобы один сбойный ресурс не блокировал
    остальные):
      1. Уведомление в Telegram.
      2. Отмена и ожидание фоновых задач с таймаутом ``SHUTDOWN_TIMEOUT_SECONDS``.
      3. Остановка watchdog-обозревателя discovery.
      4. Закрытие health-checker.
      5. Закрытие async backup session (если есть).
      6. Закрытие Docker-клиента (если есть метод).
      7. Очистка кэша логов.
    """
    started_at = time.monotonic()

    async def _safe(coro_fn, name: str) -> None:
        try:
            await coro_fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("shutdown step %s failed: %s", name, exc)

    try:
        await app.state.telegram_notifier.send("🛑 Platform Master Service stopping")
    except Exception as exc:  # noqa: BLE001 — best-effort, не блокируем shutdown
        logger.warning("Telegram notify on shutdown failed: %s", exc)

    # 2. Фоновые задачи — отменяем и ждём с таймаутом
    for task in _background_tasks:
        if not task.done():
            task.cancel()
    if _background_tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*_background_tasks, return_exceptions=True),
                timeout=SHUTDOWN_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Background tasks did not finish within %.1fs; force-cancelling",
                SHUTDOWN_TIMEOUT_SECONDS,
            )
            for task in _background_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*_background_tasks, return_exceptions=True)
    _background_tasks.clear()

    # 2a. Планировщик бэкапов: отмена per-service задач (cancel_event убивает
    # дочерние процессы через gateway) с ограниченным timeout.
    scheduler = getattr(app.state, "backup_scheduler", None)
    if scheduler is not None:
        await _safe(
            lambda: scheduler.cancel_all(
                timeout_s=SCHEDULER_CANCEL_TIMEOUT_SECONDS
            ),
            "backup_scheduler.cancel_all",
        )

    # 3. Watcher — вызываем отдельной попыткой (внутри свой try/except)

    if hasattr(app.state, "discovery") and app.state.discovery is not None:
        # stop_watcher в discovery — синхронный, обернём в to_thread
        try:
            await asyncio.to_thread(app.state.discovery.stop_watcher)
        except Exception as exc:  # noqa: BLE001
            logger.warning("discovery.stop_watcher failed: %s", exc)

    # 4. HealthChecker
    if hasattr(app.state, "health_checker") and app.state.health_checker is not None:
        await _safe(app.state.health_checker.close(), "health_checker.close")

    # 5. Kopia: общий AsyncSession процесса не используется — операции
    # открывают короткоживущие сессии через BackupRepository/фабрику.

    # 6. Docker manager — закрываем, если есть соответствующий метод
    if hasattr(app.state, "docker") and app.state.docker is not None:
        close = getattr(app.state.docker, "close", None)
        if callable(close):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:  # noqa: BLE001
                logger.warning("docker.close failed: %s", exc)

    # 7. LogManager — сбрасываем кэш, если есть метод
    if hasattr(app.state, "log_manager") and app.state.log_manager is not None:
        flush = getattr(app.state.log_manager, "flush", None) or getattr(
            app.state.log_manager, "close", None
        )
        if callable(flush):
            try:
                result = flush()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:  # noqa: BLE001
                logger.warning("log_manager.flush/close failed: %s", exc)

    duration_ms = int((time.monotonic() - started_at) * 1000)
    logger.info(
        "shutdown_complete",
        extra={"duration_ms": duration_ms, "timeout_s": SHUTDOWN_TIMEOUT_SECONDS},
    )


# ──────────────────────────────────────────────
# ИНИЦИАЛИЗАЦИЯ ПРИЛОЖЕНИЯ
# ──────────────────────────────────────────────

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.PROJECT_VERSION,
    lifespan=lifespan,
)

# Единая граница доступа (ADR-004): middleware проверяет /api/* и Socket.IO
# handshake до роутов. Guard/audit переинициализируются в startup_tasks после
# создания провайдера.
app.state.audit_sink = AuditSink()
app.state.access_guard = AccessGuard(
    auth_mode=AuthMode.from_value(settings.MASTER_UI_AUTH_MODE)
)
app.add_middleware(MasterAccessMiddleware)

# Socket.IO (NiceGUI): анонимный handshake отклоняется, principal соединения
# сохраняется, каждое мутирующее событие повторно проверяет require_mutation.
try:
    from nicegui import core as nicegui_core

    app.state.socket_auth = install_socket_auth(
        nicegui_core.sio,
        lambda: getattr(app.state, "access_guard", None),
    )
except Exception as exc:  # noqa: BLE001 — fail-closed не блокирует импорт в unit-тестах
    logger.warning("Socket.IO auth installation failed: %s", type(exc).__name__)
    app.state.socket_auth = None

# CORS — безопасная конфигурация с учётом ENV и credentials
origins = list(settings.ALLOWED_ORIGINS)
if "*" in origins:
    if settings.ENV == "production":
        # В production нельзя молча подменять '*' на сконструированный origin:
        # если PLATFORM_DOMAIN пуст или равен дефолтному "localhost", fallback
        # даст нерабочий/обманчивый origin. Явно падаем, чтобы оператор заметил.
        domain = (settings.PLATFORM_DOMAIN or "").strip().lower()
        if not domain or domain == "localhost":
            raise RuntimeError(
                "ALLOWED_ORIGINS=* is forbidden in production without a real "
                "PLATFORM_DOMAIN. Set ALLOWED_ORIGINS explicitly or configure "
                "PLATFORM_DOMAIN to a real domain."
            )
        origins = [f"https://{domain}"]
        logger.warning(
            "ALLOWED_ORIGINS=* in production, falling back to PLATFORM_DOMAIN "
            f"({settings.PLATFORM_DOMAIN})"
        )
    # в dev оставляем "*", но credentials=False (wildcard несовместим с credentials)
allow_credentials = "*" not in origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)
logger.info(
    f"CORS configured: origins={origins}, allow_credentials={allow_credentials}, env={settings.ENV}"
)

# Публичный маршрут
@app.get("/healthz")
def health_check():
    return {"status": "ok"}


# ──────────────────────────────────────────────
# READYZ — readiness probe (Шаг 13)
# ──────────────────────────────────────────────

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse


def _check_db() -> tuple[bool, str]:
    """Проверка доступности БД через SELECT 1."""
    try:
        from sqlalchemy import text

        from app.core.database import db_manager

        engine = getattr(db_manager, "engine", None) or getattr(db_manager, "async_engine", None)
        if engine is None:
            return False, "no engine"
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


@app.get("/readyz", tags=["health"])
def readyz_handler(request: Request):
    """Readiness probe — 200, если все зависимости готовы.

    Проверяет:
      - БД доступна (SELECT 1);
      - Discovery watcher активен (``observer.is_alive()``);
      - Caddy инициализирован.
    Возвращает 503, если хотя бы одна проверка провалилась.
    """
    state = request.app.state
    checks: dict[str, dict[str, str]] = {}
    overall_ok = True

    db_ok, db_msg = _check_db()
    checks["database"] = {"status": "ok" if db_ok else "fail", "detail": db_msg}
    overall_ok = overall_ok and db_ok

    discovery = getattr(state, "discovery", None)
    disc_ok = False
    disc_msg = "not initialized"
    if discovery is not None:
        observer = getattr(discovery, "observer", None)
        if observer is not None:
            is_alive_fn = getattr(observer, "is_alive", None)
            if callable(is_alive_fn):
                disc_ok = bool(is_alive_fn())
                disc_msg = "ok" if disc_ok else "watcher not running"
            else:
                disc_ok = True
                disc_msg = "ok (no is_alive)"
        else:
            disc_msg = "no observer"
    checks["discovery"] = {"status": "ok" if disc_ok else "fail", "detail": disc_msg}
    overall_ok = overall_ok and disc_ok

    caddy_ok = getattr(state, "caddy", None) is not None
    caddy_msg = "ok" if caddy_ok else "caddy not initialized"
    checks["caddy"] = {"status": "ok" if caddy_ok else "fail", "detail": caddy_msg}
    overall_ok = overall_ok and caddy_ok

    # Синхронизация SQL-проекции (ADR-005): ошибка sync сохраняет прежнюю
    # проекцию, но отражается в readiness.
    catalog = getattr(state, "config_catalog", None)
    if catalog is not None:
        sync_error = getattr(catalog, "last_sync_error", None)
        sync_ok = not sync_error
        checks["config_sync"] = {
            "status": "ok" if sync_ok else "fail",
            "detail": "ok" if sync_ok else str(sync_error),
        }
        overall_ok = overall_ok and sync_ok

    body = {
        "status": "ok" if overall_ok else "fail",
        "checks": checks,
        "env": settings.ENV,
        "version": settings.PROJECT_VERSION,
    }
    return JSONResponse(status_code=200 if overall_ok else 503, content=body)


# ──────────────────────────────────────────────
# METRICS — Prometheus-совместимый endpoint (Шаг 13)
# ──────────────────────────────────────────────

_metrics: dict[str, float] = {
    "deploy_total": 0,
    "backup_total": 0,
    "restore_total": 0,
    "services_count": 0,
    "unhealthy_services": 0,
}


def incr_metric(name: str, delta: int = 1) -> None:
    """Увеличивает счётчик метрики (вызывается из background tasks)."""
    if name in _metrics:
        _metrics[name] += delta


def set_gauge(name: str, value: int) -> None:
    """Устанавливает значение gauge (вызывается из background tasks)."""
    if name in _metrics:
        _metrics[name] = value


def _render_prometheus() -> str:
    """Рендерит текущие метрики в формате text/plain Prometheus exposition."""
    lines: list[str] = []
    for name, value in _metrics.items():
        metric_type = "counter" if name.endswith("_total") else "gauge"
        lines.append(f"# TYPE master_{name} {metric_type}")
        lines.append(f"master_{name} {value}")
    return "\n".join(lines) + "\n"


@app.get("/metrics", tags=["health"])
def metrics_endpoint():
    """Prometheus-совместимый endpoint.

    Реализован без зависимости ``prometheus_client`` (минимизация deps).
    Метрики обновляются вручную через ``incr_metric``/``set_gauge``
    и при каждом scrape — gauge ``services_count`` синхронизируется с discovery.
    """
    try:
        state = app.state
        discovery = getattr(state, "discovery", None)
        if discovery is not None:
            services = getattr(discovery, "services", {}) or {}
            set_gauge("services_count", len(services))
    except Exception:  # noqa: BLE001
        # Метрика best-effort — не ломаем /metrics при сбое
        pass

    return PlainTextResponse(
        content=_render_prometheus(),
        media_type="text/plain; version=0.0.4",
    )


# Подключение маршрутов API
routers = [
    (services.router, "/api/services", ["services"]),
    (deployments.router, "/api/deployments", ["deployments"]),
    (logs.router, "/api/logs", ["logs"]),
    (backups.router, "/api/backups", ["backups"]),
    (health.router, "/api/health", ["health"]),
    (users.router, "/api/users", ["users"]),
    (tls.router, "/api/tls", ["tls"]),
]

for router, prefix, tags in routers:
    app.include_router(router, prefix=prefix, tags=tags)


# ──────────────────────────────────────────────
# ФОНОВЫЕ ЗАДАЧИ
# ──────────────────────────────────────────────

async def health_check_loop(app: FastAPI):
    """Проверка здоровья сервисов каждые 30 секунд."""
    while True:
        try:
            for service in app.state.discovery.services.values():
                status = await app.state.health_checker.check(service)
                if status.changed:
                    msg = (
                        f"🟢 Service {service.name} recovered"
                        if status.is_healthy else
                        f"🔴 Service {service.name} is unhealthy!\n"
                        f"Endpoint: {service.health.endpoint}\nError: {status.error}"
                    )
                    await app.state.telegram_notifier.send(msg)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Health check error: {e}")
        await asyncio.sleep(30)


def _silence_watchfiles_loggers() -> None:
    """Приглушить INFO-спам watchfiles (``N change detected`` каждые ~100 мс
    от записи сервисов в data/logs): WARNING+ (полезные ошибки) сохраняются.
    """
    logging.getLogger("watchfiles").setLevel(logging.WARNING)
    logging.getLogger("watchfiles.main").setLevel(logging.WARNING)


def _make_service_config_watch_filter():
    """``watch_filter`` для ``awatch``: только конфиги сервисов.

    Пропускает лишь ``service.yml``/``service.local.yml``/``docker-compose.yml``
    (общий предикат discovery ``_is_service_config_file``), не реагирует на
    data/logs и прочие файлы под SERVICES_PATH. Композиция с ``DefaultFilter``
    watchfiles сохраняет его штатные игноры (.git, .venv, кэши и т.п.).
    """

    from watchfiles import DefaultFilter

    default_filter = DefaultFilter()

    def watch_filter(change, path) -> bool:
        return _is_service_config_file(str(path)) and bool(
            default_filter(change, str(path))
        )

    return watch_filter


async def watch_services_changes(app: FastAPI):
    """Отслеживание изменений в конфигурации сервисов.

    ``awatch`` с ``watch_filter`` пропускает только конфиги сервисов и
    debounce'ит пачку событий; после каждого ``scan_all()`` хук discovery
    синхронно синхронизирует SQL-проекцию (``catalog.sync``) до перегенерации
    Caddy. Внутренняя ``any()``-проверка — защита в глубину на случай
    событий вне фильтра.
    """
    _silence_watchfiles_loggers()
    from watchfiles import awatch

    watch_filter = _make_service_config_watch_filter()
    async for changes in awatch(settings.SERVICES_PATH, watch_filter=watch_filter):
        if any(_is_service_config_file(str(path)) for _, path in changes):
            await app.state.discovery.scan_all()
            await app.state.caddy.regenerate_all(app.state.discovery.services)
            await app.state.telegram_notifier.send("🔄 Services configuration updated")


async def backup_schedule_loop(app: FastAPI):
    """Фоновый цикл планировщика бэкапов (T2.6, UTC cron, фасад операций).

    Legacy fallback удалён: планировщик работает только через
    ``ScheduledBackupRunner`` + ``BackupOperations`` и стартует после
    ``scan_all()`` + ``ServiceConfigCatalog.sync()``.
    """
    runner = getattr(app.state, "backup_scheduler", None)
    if runner is None:
        logger.warning(
            "Scheduled backups unavailable: backup scheduler is not initialized"
        )
        return
    logger.info(
        "Starting backup scheduler (poll_interval_s=%.1f, max_concurrency=%d)",
        runner.poll_interval_s,
        runner.max_concurrency,
    )
    try:
        await backup_scheduler(
            runner,
            cancel_timeout_s=SCHEDULER_CANCEL_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        logger.info("Backup scheduler stopped")
    except Exception as exc:  # noqa: BLE001 — цикл не должен ронять master
        logger.error("Backup scheduler loop error: %s", exc, exc_info=True)


# ──────────────────────────────────────────────
# NICEGUI UI
# ──────────────────────────────────────────────

# Применяем единую тему
apply_theme()

# Подавляем известный баг NiceGUI с prune_user_storage
logging.getLogger('nicegui.nicegui').addFilter(
    lambda record: 'Request is not set' not in record.getMessage()
)


@ui.page("/")
@authorized_page
async def main_page():
    from app.ui.main_page import render_main_page
    await render_main_page()

@ui.page("/services")
@authorized_page
async def services_page():
    from app.ui.services_page import render_services_page
    await render_services_page()

@ui.page("/services/{service_name}")
@authorized_page
async def service_detail_page(service_name: str):
    from app.ui.service_detail_page import render_service_detail_page
    await render_service_detail_page(service_name)

@ui.page("/logs")
@authorized_page
async def logs_page():
    from app.ui.logs_page import render_logs_page
    await render_logs_page()

@ui.page("/backups")
@authorized_page
async def backups_page():
    from app.ui.backups_page import render_backups_page
    await render_backups_page()

# Публичные маршруты входа/logout (allowlist middleware; подпись сессии — SECRET_KEY)
from nicegui import app as nicegui_app  # noqa: E402
from app.ui.login_page import register_login_routes  # noqa: E402

register_login_routes(nicegui_app)

# Запуск UI
ui.run_with(
    app,
    title="Platform Manager",
    favicon="🚀",
    dark=False,  # Светлая тема для более чистого вида
    storage_secret=settings.SECRET_KEY,
)