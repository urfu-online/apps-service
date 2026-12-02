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

from app.models.service import Service
from app.core.database import db_manager
from app.core.events import event_bus
from app.services.backup_models import BackupConfig

# Настройка логирования
logger = logging.getLogger(__name__)

_SERVICE_CONFIG_FILES = ('service.yml', 'service.local.yml', 'docker-compose.yml')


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
        """Обратная совместимость с legacy-форматом манифестов:

        ``auto_subdomain: true`` -> ``type: auto_subdomain``,
        ``auto_subdomain_base`` -> ``base_domain``.

        Реализовано как root_validator(pre): extra-поля (auto_subdomain,
        auto_subdomain_base) видны в values field-валидаторов только после
        обработки declared-полей, поэтому field-валидатор ``type`` legacy-флаг
        увидеть не мог и маршрут отбрасывался целиком.
        """
        if isinstance(values, dict) and values.get("auto_subdomain") is True:
            values = dict(values)
            values.setdefault("type", "auto_subdomain")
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
    
    @validator("backup", pre=True)
    def migrate_backup_config(cls, v, values):
        """Мигрирует старый формат backup конфигурации к новому."""
        if v is None:
            return v
        if isinstance(v, dict):
            # Старый формат — только поле retention (переименовано в retention_days).
            # paths/databases — валидные поля текущей схемы, их "старыми" не считаем.
            if "retention" in v:
                logger.warning(
                    "Обнаружен старый формат backup конфигурации (retention) — "
                    "переименовано в retention_days. Обновите service.yml в документации."
                )
                v["retention_days"] = v.pop("retention")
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

    @validator("routing", pre=True)
    def filter_unknown_route_types(cls, v, values):
        """Устойчивость rollout'а: неизвестный type маршрута — warning + skip,
        а не падение всего манифеста (иначе неизвестный тип, закоммиченный
        до деплоя кода, выбрасывал бы сервис из discovery целиком)."""
        if not v:
            return v
        known = {"domain", "subfolder", "port", "auto_subdomain", "path"}
        kept = []
        for item in v:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            # Legacy-формат (auto_subdomain: true без type) — пропуская,
            # миграцию делает root_validator в RoutingConfigModel.
            if item.get("auto_subdomain") is True:
                kept.append(item)
                continue
            rtype = item.get("type")
            if rtype in known:
                kept.append(item)
            else:
                logger.warning(
                    f"routing: неизвестный type маршрута {rtype!r} "
                    f"для сервиса {values.get('name')} — маршрут пропущен"
                )
        return kept

    @validator("routing", always=True)
    def validate_path_routes(cls, v, values):
        """Перекрёстная проверка path-маршрутов в манифесте сервиса.

        - path-маршрут обязан указывать domain и path;
        - path начинается с / и не заканчивается им;
        - в манифесте должен быть domain-маршрут на тот же домен
          (path — только дополнение к существующему site);
        - дубли (domain, path) в пределах манифеста запрещены;
        - path для visibility: internal запрещён — handle-маршруты Caddy
          исполняются до IP-ограничений (respond @blocked 403), и бэкенд
          моста был бы доступен извне (см. 13-path-routing.md).
        """
        if not v:
            return v
        if values.get("visibility") == "internal" and any(r.type == "path" for r in v):
            raise ValueError(
                "routing: type: path не поддерживается для internal-сервисов "
                "(handle-маршруты обходят IP-ограничения internal_only)"
            )
        domain_routes = {r.domain for r in v if r.type == "domain" and r.domain}
        seen: set = set()
        for route in v:
            if route.type != "path":
                continue
            if not route.domain:
                raise ValueError("routing: path-маршрут должен указывать domain")
            if route.domain not in domain_routes:
                raise ValueError(
                    f"routing: path-маршрут {route.path!r} — домен {route.domain} "
                    f"не имеет domain-маршрута в этом манифесте"
                )
            if not route.path or not route.path.startswith("/") or route.path.endswith("/"):
                raise ValueError(
                    f"routing: path в path-маршруте должен начинаться с / "
                    f"и не заканчиваться им (получено {route.path!r})"
                )
            key = (route.domain, route.path)
            if key in seen:
                raise ValueError(
                    f"routing: дублирующийся path-маршрут {route.path} для домена {route.domain}"
                )
            seen.add(key)
        return v


class ServiceDiscovery:
    """Обнаружение и управление сервисами"""
    
    def __init__(self, services_path: str):
        self.services_path = Path(services_path)
        self.services: Dict[str, ServiceManifest] = {}
        self.observer = Observer()
        self.loop = asyncio.get_event_loop_policy().get_event_loop()
        self._setup_watcher()
    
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
        """Сканирование всех директорий сервисов"""
        self.services = {}
        
        # 1. Сканировать core-сервисы (в _core/)
        core_path = self.services_path.parent.parent / "_core"
        if core_path.exists():
            for core_dir in core_path.iterdir():
                if core_dir.is_dir():
                    service_yml = core_dir / "service.yml"
                    if service_yml.exists():
                        manifest = await self._load_service(core_dir, "internal")
                        if manifest:
                            self.services[manifest.name] = manifest
        
        # 2. Сканировать обычные сервисы (public/internal)
        for visibility in ['public', 'internal']:
            visibility_path = self.services_path / visibility
            if not visibility_path.exists():
                continue
                
            for service_dir in visibility_path.iterdir():
                if service_dir.is_dir():
                    manifest = await self._load_service(service_dir, visibility)
                    if manifest:
                        self.services[manifest.name] = manifest
        
        return self.services
    
    async def _load_service(
        self,
        service_dir: Path,
        visibility: str
    ) -> Optional[ServiceManifest]:
        """Загрузка манифеста сервиса с поддержкой local override"""
        manifest_path = service_dir / "service.yml"
        local_override_path = service_dir / "service.local.yml"

        # Если нет service.yml, пробуем создать минимальный из docker-compose
        if not manifest_path.exists():
            compose_path = service_dir / "docker-compose.yml"
            if compose_path.exists():
                return await self._create_minimal_manifest(
                    service_dir, visibility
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

            manifest = ServiceManifest(**data)
            manifest.path = service_dir
            manifest.visibility = visibility

            # Получить статус из Docker
            manifest.status = await self._get_docker_status(manifest)

            return manifest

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
    
    async def sync_with_database(self):
        """Синхронизация обнаруженных сервисов с базой данных"""
        db = next(db_manager.get_db())
        
        for service_manifest in self.services.values():
            # Проверяем, существует ли сервис в базе данных
            db_service = db.query(Service).filter(Service.name == service_manifest.name).first()
            
            if not db_service:
                # Создаем новый сервис в базе данных
                db_service = Service(
                    name=service_manifest.name,
                    display_name=service_manifest.display_name,
                    version=service_manifest.version,
                    description=service_manifest.description,
                    type=service_manifest.type,
                    visibility=service_manifest.visibility,
                    status=service_manifest.status
                )
                db.add(db_service)
                db.commit()
                db.refresh(db_service)
                logger.info(f"Created new service in database: {service_manifest.name}")
            else:
                # Обновляем существующий сервис
                db_service.display_name = service_manifest.display_name
                db_service.version = service_manifest.version
                db_service.description = service_manifest.description
                db_service.type = service_manifest.type
                db_service.visibility = service_manifest.visibility
                db_service.status = service_manifest.status
                db.commit()
                logger.info(f"Updated service in database: {service_manifest.name}")
        
        # Удаляем сервисы, которые больше не существуют
        db_service_names = [s.name for s in db.query(Service).all()]
        manifest_names = list(self.services.keys())
        
        for service_name in db_service_names:
            if service_name not in manifest_names:
                db_service = db.query(Service).filter(Service.name == service_name).first()
                if db_service:
                    db.delete(db_service)
                    logger.info(f"Deleted service from database: {service_name}")
        
        db.commit()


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