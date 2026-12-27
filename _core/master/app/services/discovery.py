"""Обнаружение сервисов и загрузка манифестов service.yml.

Конвейер загрузки манифеста Master (ADR-008 §3):

    raw YAML (+ service.local.yml deep-merge)
      → layout visibility из раскладки каталога (services/public → public,
        services/internal → internal, _core → internal-эквивалент)
      → routing_contract.normalize_manifest (до Pydantic): legacy
        auto_subdomain только без type, unknown-type skip, дефолты,
        полный cross-field набор (domain/subfolder/port/path/auto_subdomain,
        дубли, path-композиция, internal+path, routing: none, path-shadow)
      → ServiceManifest (visibility = effective)
      → публикация манифеста; невалидная routing-запись отбрасывается с
        диагностикой, остальные записи и сервис сохраняются.
"""
from pathlib import Path
from typing import Dict, Optional, Literal
import yaml
from pydantic import BaseModel, root_validator, validator
from datetime import datetime
import asyncio
import aiofiles
import logging
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from app.core.events import event_bus
from app.core.paths import resolve_core_root
from app.services.backup_models import BackupConfig

# Настройка логирования
logger = logging.getLogger(__name__)

_SERVICE_CONFIG_FILES = ('service.yml', 'service.local.yml', 'docker-compose.yml')

# Routing-контракт вынесен в routing_contract.py (T3.2, ADR-008 §1–§4);
# имена реэкспортируются для совместимости импортов discovery.
from app.services.routing_contract import (  # noqa: E402
    DEFAULT_AUTO_SUBDOMAIN_BASE,
    DIAG_LEGACY_AUTO_SUBDOMAIN_FALSE,
    DIAG_LEGACY_FIELD_IGNORED,
    DIAG_NAME_MISMATCH,
    DIAG_PATH_FOR_INTERNAL,
    DIAG_PATH_SHADOW,
    DIAG_ROUTING_ENTRY,
    DIAG_UNKNOWN_ROUTE_TYPE,
    DIAG_VISIBILITY_DIR,
    INTERNAL_VISIBILITIES,
    KNOWN_ROUTE_TYPES,
    SERVICE_NAME_RE,
    VALID_VISIBILITIES,
    Diagnostic,
    ManifestRejected,
    is_internal_visibility,
    normalize_manifest,
    normalize_routing,
    normalize_routing_entries,
)
from app.services.routing_contract import validate_routing_entries as _validate_routing_entries


def _visibility_class(visibility: Optional[str]) -> str:
    """Нормализует видимость до класса для сравнения YAML↔каталог."""
    if visibility is None:
        return "internal"
    return "internal" if visibility in INTERNAL_VISIBILITIES else visibility


def _log_diagnostics(diagnostics, service_name: Optional[str]) -> None:
    """Логирует диагностики routing-контракта (M6/M7: код + сервис + деталь)."""
    for diag in diagnostics:
        level = getattr(diag, "level", "warning")
        if level == "note":
            logger.info("%s service=%s: %s", diag.code, service_name or "<unknown>", diag.detail)
        elif level == "error":
            logger.error("%s service=%s: %s", diag.code, service_name or "<unknown>", diag.detail)
        else:
            logger.warning("%s service=%s: %s", diag.code, service_name or "<unknown>", diag.detail)


def normalize_manifest_data(
    data: dict,
    *,
    layout_visibility: str,
    service_ref: str = "<unknown>",
) -> dict:
    """Нормализует сырой YAML манифеста до конструирования ``ServiceManifest``.

    Effective visibility определяется только раскладкой каталога и
    записывается в данные модели до валидации. ``visibility`` из service.yml —
    декларация: расхождение с раскладкой фиксируется диагностикой
    ``manifest/visibility-dir`` (``core`` и ``internal`` не расходятся).
    Полный cross-field набор и path-shadow выполняет ``routing_contract``.
    """
    diagnostics: list[Diagnostic] = []
    result = normalize_manifest(
        data,
        layout_visibility=layout_visibility,
        service_ref=service_ref,
        diagnostics=diagnostics,
    )
    _log_diagnostics(result.diagnostics, data.get("name") if isinstance(data, dict) else None)
    if result.issue_code is not None:
        raise ManifestRejected(result.issue_code, result.issue_detail or "invalid manifest")
    return result.data


def _is_service_config_file(path: str) -> bool:
    """Проверка, является ли файл конфигурацией сервиса."""
    import os
    return os.path.basename(path) in _SERVICE_CONFIG_FILES


def _deep_merge(base: dict, override: dict) -> dict:
    """Глубокое слияние словарей. override приоритетнее.

    Списки заменяются целиком (не мержатся), словари рекурсивно мержатся.
    """
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class RoutingConfigModel(BaseModel):
    """Модель конфигурации маршрутизации

    type == "path": дополнительный маршрут `handle <path>/*` внутри site-блока
    домена `domain` (например, мосты /bridges/* на домене helpdesk).
    В манифесте сервиса обязателен domain-маршрут на тот же домен —
    «осиротевших» site без fallback не генерируем (проверка в ServiceManifest).
    """
    type: Literal["domain", "subfolder", "port", "auto_subdomain", "path"]
    domain: Optional[str] = None
    base_domain: Optional[str] = None
    path: Optional[str] = None
    port: Optional[int] = None
    strip_prefix: bool = True
    internal_port: int = 8000
    container_name: Optional[str] = None  # Имя контейнера для прямого проксирования

    @validator("base_domain", pre=True, always=True)
    def set_default_base_domain(cls, v, values):
        """Устанавливает apps.urfu.online по умолчанию для auto_subdomain, если не задано."""
        if values.get("type") == "auto_subdomain" and v is None:
            return "apps.urfu.online"
        return v

    @root_validator(pre=True)
    def migrate_legacy_auto_subdomain(cls, values):
        """Низкоуровневая legacy-совместимость для прямого RoutingConfigModel.

        Основная нормализация выполняется в ``normalize_routing_entries`` до
        Pydantic. Здесь миграция ``auto_subdomain: true`` без ``type`` (или с
        ``type: auto_subdomain``) не переопределяет явный другой ``type``;
        ``auto_subdomain_base`` → ``base_domain`` — только для auto_subdomain.
        """
        if isinstance(values, dict) and values.get("auto_subdomain") is True:
            values = dict(values)
            if values.get("type") in (None, "auto_subdomain"):
                if values.get("type") is None:
                    values["type"] = "auto_subdomain"
                if values.get("base_domain") is None and "auto_subdomain_base" in values:
                    values["base_domain"] = values["auto_subdomain_base"]
        return values

    class Config:
        extra = "ignore"  # Игнорировать auto_subdomain и auto_subdomain_base при создании


class HealthConfigModel(BaseModel):
    """Модель конфигурации проверки здоровья"""
    enabled: bool = True
    endpoint: str = "/health"
    interval: str = "30s"
    timeout: str = "10s"
    retries: int = 3


class ServiceManifest(BaseModel):
    """Модель манифеста сервиса"""
    name: str
    display_name: Optional[str] = None
    version: str = "1.0.0"
    description: str = ""
    type: str = "docker-compose"
    visibility: str = "internal"
    routing: list[RoutingConfigModel] = []
    health: HealthConfigModel = HealthConfigModel()
    backup: BackupConfig = BackupConfig()
    tags: list[str] = []
    
    # Runtime info
    path: Optional[Path] = None
    status: str = "unknown"
    last_deployed: Optional[datetime] = None
    container_ids: list[str] = []

    @validator("name")
    def validate_service_name(cls, v):
        """Имя сервиса проходит regex контракта (Приложение B)."""
        if not isinstance(v, str) or not SERVICE_NAME_RE.fullmatch(v):
            raise ValueError(
                "поле name отсутствует или не проходит правила имени "
                f"[a-z0-9][a-z0-9_-]{{0,62}} (получено {v!r})"
            )
        return v

    @validator("visibility")
    def validate_service_visibility(cls, v):
        """visibility — закрытый набор public|internal|core (core = internal)."""
        if not isinstance(v, str) or v not in VALID_VISIBILITIES:
            raise ValueError(
                "поле visibility отсутствует или вне закрытого набора "
                f"public|internal|core (получено {v!r})"
            )
        return v
    
    @validator("backup", pre=True)
    def migrate_backup_config(cls, v, values):
        """Нормализует legacy-форму секции backup до ``BackupConfig``.

        Legacy-ключ ``retention`` и deprecated ``kopia_policy`` обрабатывает
        сам ``BackupConfig`` (warning + миграция/игнорирование, ADR-005 §4).
        Здесь — только ``databases``: список dict с ``url`` → список строк.
        """
        if v is None:
            return v
        if isinstance(v, dict):
            # databases list[dict] -> list[str] (если возможно)
            if "databases" in v and isinstance(v["databases"], list):
                new_dbs = []
                for db in v["databases"]:
                    if isinstance(db, dict) and "url" in db:
                        new_dbs.append(db["url"])
                    elif isinstance(db, str):
                        new_dbs.append(db)
                    else:
                        continue
                v["databases"] = new_dbs
        return v

    @root_validator(pre=True)
    def normalize_manifest(cls, values):
        """Нормализует и валидирует routing до Pydantic-модели (ADR-008 §2–§3).

        Discovery вызывает ``normalize_manifest_data`` до конструирования
        модели; этот root_validator сохраняет то же поведение для прямого
        ``ServiceManifest(...)``: legacy auto_subdomain, unknown-type skip,
        полный cross-field набор против effective visibility, path-shadow.
        Невалидная запись отбрасывается с диагностикой, остальные сохраняются.
        """
        if not isinstance(values, dict) or "routing" not in values:
            return values
        raw_routing = values.get("routing")
        if raw_routing is None or raw_routing == "" or raw_routing == []:
            return values
        values = dict(values)
        effective_visibility = values.get("visibility") or "internal"
        diagnostics: list[Diagnostic] = []
        entries, _present, _none = normalize_routing(
            raw_routing,
            effective_visibility=effective_visibility,
            service_name=values.get("name"),
            diagnostics=diagnostics,
        )
        _log_diagnostics(diagnostics, values.get("name"))
        values["routing"] = entries
        return values


class ServiceDiscovery:
    """Обнаружение и управление сервисами"""
    
    def __init__(self, services_path: str, core_root: Optional[str] = None):
        self.services_path = Path(services_path)
        # Единый резолвер core_root (B4): sibling ``_core`` рядом с ``services/``
        # (или явный CORE_PATH); services_path.parent.parent — неверно для
        # реальной раскладки ``/projects/apps-service-opus/services``.
        self.core_root = (
            Path(core_root) if core_root is not None else resolve_core_root(self.services_path)
        )
        self.services: Dict[str, ServiceManifest] = {}
        self.observer = Observer()
        self.loop = asyncio.get_event_loop_policy().get_event_loop()
        self._config_sync_callback = None
        self._setup_watcher()

    def set_config_sync(self, callback) -> None:
        """Зарегистрировать синхронизацию SQL-проекции (T2.1, ADR-005).

        ``callback`` вызывается после каждого ``scan_all()`` (startup, watch и
        явный rescan) с текущим словарём нормализованных манифестов. Обычно это
        ``ServiceConfigCatalog.sync``; ошибки синхронизации логируются
        каталогом и не прерывают discovery.
        """
        self._config_sync_callback = callback

    def _run_config_sync(self):
        """Вызвать зарегистрированный хук синхронизации проекции (если есть)."""
        callback = self._config_sync_callback
        if callback is None:
            return None
        try:
            return callback(self.services)
        except Exception:  # noqa: BLE001 — discovery/маршруты не должны падать
            logger.error("Config projection sync hook failed", exc_info=True)
            return None
    
    def _setup_watcher(self):
        """Настройка наблюдателя за изменениями в директориях сервисов"""
        event_handler = ServiceChangeHandler(self)
        self.observer.schedule(event_handler, str(self.services_path), recursive=True)
        self.observer.start()
        logger.info(f"Started watching {self.services_path} for service changes")

    def stop_watcher(self):
        """Остановка наблюдателя"""
        if self.observer.is_alive():
            self.observer.stop()
            self.observer.join(timeout=5)
            logger.info(f"Stopped watching {self.services_path}")
    
    async def scan_all(self) -> Dict[str, ServiceManifest]:
        """Сканирование всех директорий сервисов.

        Effective visibility задаётся раскладкой каталога:
        ``services/public`` → ``public``, ``services/internal`` → ``internal``,
        ``_core`` → ``core`` (internal-эквивалент для Master; путь сервиса
        вычисляется из ``core_root/name``). Она попадает в манифест до
        валидации cross-field правил.
        """
        self.services = {}

        # 1. Сканировать core-сервисы (в _core/) — effective visibility ``core``
        # (internal-эквивалент; путь вычисляется из core_root/name).
        core_path = self.core_root
        if core_path.exists():
            for core_dir in core_path.iterdir():
                if core_dir.is_dir():
                    service_yml = core_dir / "service.yml"
                    if service_yml.exists():
                        manifest = await self._load_service(core_dir, "core")
                        if manifest:
                            self.services[manifest.name] = manifest

        # 2. Сканировать обычные сервисы (public/internal)
        for layout_visibility in ['public', 'internal']:
            visibility_path = self.services_path / layout_visibility
            if not visibility_path.exists():
                continue

            for service_dir in visibility_path.iterdir():
                if service_dir.is_dir():
                    manifest = await self._load_service(
                        service_dir, layout_visibility
                    )
                    if manifest:
                        self.services[manifest.name] = manifest

        # Синхронизация SQL-проекции синхронно с scan_all (startup/watch/rescan).
        self._run_config_sync()
        return self.services

    async def _load_service(
        self,
        service_dir: Path,
        layout_visibility: str
    ) -> Optional[ServiceManifest]:
        """Загрузка манифеста сервиса с поддержкой local override.

        ``layout_visibility`` вычисляется по каталогу сервиса и передаётся в
        нормализатор и в модель до валидации: ``manifest.visibility`` всегда
        равен effective visibility, даже если YAML объявляет другую.
        """
        manifest_path = service_dir / "service.yml"
        local_override_path = service_dir / "service.local.yml"

        # Если нет service.yml, пробуем создать минимальный из docker-compose
        if not manifest_path.exists():
            compose_path = service_dir / "docker-compose.yml"
            if compose_path.exists():
                return await self._create_minimal_manifest(
                    service_dir, layout_visibility
                )
            return None

        try:
            # Загружаем основной манифест
            async with aiofiles.open(manifest_path, 'r') as f:
                content = await f.read()
                data = yaml.safe_load(content)

            if data is None:
                logger.warning(f"Empty service.yml at {manifest_path}")
                return None

            # Merge local override если существует
            if local_override_path.exists():
                async with aiofiles.open(local_override_path, 'r') as f:
                    local_content = await f.read()
                    local_data = yaml.safe_load(local_content)
                if local_data and isinstance(local_data, dict):
                    data = _deep_merge(data, local_data)
                    logger.info(f"Applied local override for {service_dir.name}")
                elif local_data is not None:
                    logger.warning(f"service.local.yml at {local_override_path} is not a mapping, skipping")

            # Effective visibility и нормализация routing — ДО конструирования
            # и валидации ServiceManifest (H1/M2, ADR-008 §2–3).
            data = normalize_manifest_data(
                data,
                layout_visibility=layout_visibility,
                service_ref=str(service_dir),
            )
            manifest = ServiceManifest(**data)
            manifest.path = service_dir
            manifest.visibility = layout_visibility

            if manifest.name != service_dir.name:
                _log_diagnostics(
                    [
                        Diagnostic(
                            code=DIAG_NAME_MISMATCH,
                            detail=(
                                f"name: {manifest.name!r} не совпадает с именем каталога "
                                f"{service_dir.name!r}"
                            ),
                            level="error",
                        )
                    ],
                    manifest.name,
                )

            # Получить статус из Docker
            manifest.status = await self._get_docker_status(manifest)

            return manifest

        except ManifestRejected as e:
            logger.error(
                "%s service=%s: %s",
                e.issue_code,
                service_dir.name,
                e.detail,
            )
            return None
        except Exception as e:
            logger.error(f"Error loading {manifest_path}: {e}")
            return None
    
    async def _create_minimal_manifest(
        self, 
        service_dir: Path, 
        visibility: str
    ) -> ServiceManifest:
        """Создание минимального манифеста для сервиса без service.yml"""
        return ServiceManifest(
            name=service_dir.name,
            display_name=service_dir.name.replace('-', ' ').title(),
            type="docker-compose",
            visibility=visibility,
            path=service_dir,
            routing=[RoutingConfigModel(
                type="subfolder",
                base_domain="apps.urfu.online",
                path=f"/{service_dir.name}"
            )]
        )
    
    async def _get_docker_status(self, manifest: ServiceManifest) -> str:
        """Получение статуса Docker контейнеров сервиса"""
        # В упрощенной версии возвращаем неизвестный статус
        # В реальной реализации здесь будет взаимодействие с Docker API
        return "unknown"
    
    def get_service(self, name: str) -> Optional[ServiceManifest]:
        """Получение сервиса по имени"""
        return self.services.get(name)
    
    def get_services_by_visibility(
        self,
        visibility: str
    ) -> Dict[str, ServiceManifest]:
        """Получение сервисов по видимости"""
        return {
            name: svc for name, svc in self.services.items()
            if svc.visibility == visibility
        }

    def get_allowed_domains(self) -> set[str]:
        """Получение множества разрешённых доменов для TLS валидации"""
        allowed = set()
        for service in self.services.values():
            for route in service.routing:
                # Явно указанный домен
                if route.domain:
                    allowed.add(route.domain)
                # Автоматический поддомен
                if route.type == "auto_subdomain":
                    allowed.add(f"{service.name}.{route.base_domain}")
        return allowed

    def validate_domain(self, domain: str) -> tuple[bool, Optional[str]]:
        """
        Валидация домена для on_demand_tls.

        Returns:
            (is_valid, service_name) — валиден ли домен и имя сервиса
        """
        # Проверка по явным доменам
        for service in self.services.values():
            for route in service.routing:
                if route.domain == domain:
                    return (True, service.name)
                if route.type == "auto_subdomain":
                    expected = f"{service.name}.{route.base_domain}"
                    if domain == expected:
                        return (True, service.name)
        return (False, None)
    
    def sync_with_database(self):
        """Deprecated-обёртка над хуком ``ServiceConfigCatalog.sync`` (ADR-005).

        Исторический метод не синхронизировал routing/health/backup и нигде не
        вызывался; оставлен только как совместимый вход в зарегистрированный
        хук синхронизации проекции.
        """
        logger.warning(
            "sync_with_database is deprecated; use ServiceConfigCatalog.sync"
        )
        callback = self._config_sync_callback
        if callback is None:
            raise RuntimeError("Config sync hook is not configured")
        return callback(self.services)


class ServiceChangeHandler(FileSystemEventHandler):
    """Обработчик изменений в файлах сервисов"""
    
    def __init__(self, discovery: ServiceDiscovery):
        self.discovery = discovery
        super().__init__()
    
    def on_modified(self, event):
        """Обработка изменения файла"""
        if event.is_directory:
            return

        if _is_service_config_file(event.src_path):
            logger.info(f"Service configuration changed: {event.src_path}")
            # Безопасный вызов async из потока watchdog
            asyncio.run_coroutine_threadsafe(
                event_bus.emit("service.config.changed", {"path": event.src_path}),
                self.discovery.loop
            )

    def on_created(self, event):
        """Обработка создания файла"""
        if event.is_directory:
            return

        if _is_service_config_file(event.src_path):
            logger.info(f"New service configuration created: {event.src_path}")
            # Безопасный вызов async из потока watchdog
            asyncio.run_coroutine_threadsafe(
                event_bus.emit("service.config.created", {"path": event.src_path}),
                self.discovery.loop
            )

    def on_deleted(self, event):
        """Обработка удаления файла"""
        if event.is_directory:
            return

        if _is_service_config_file(event.src_path):
            logger.info(f"Service configuration deleted: {event.src_path}")
            # Безопасный вызов async из потока watchdog
            asyncio.run_coroutine_threadsafe(
                event_bus.emit("service.config.deleted", {"path": event.src_path}),
                self.discovery.loop
            )