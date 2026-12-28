"""SQL-проекция декларативной конфигурации сервисов (T2.1, ADR-005).

``ConfigProjection`` — репозиторий таблиц проекции ``services`` /
``routing_configs`` / ``health_configs`` / ``backup_configs``. FS-манифест —
authority; SQL — производная проекция для запросов/UI/API и существующего
рантайма.

Маппинг (спека §3.2):

- ``manifest.name`` → PK-ключ upsert ``services.name``;
  ``display_name``/``version``/``description``/``type``/``tags``/
  ``visibility`` (effective) перезаписываются значениями из FS;
- ``routing[]`` → ``routing_configs`` (дочерние строки заменяются целиком;
  ``container_name`` в SQL не проецируется);
- ``health.*`` → ``health_configs`` (заменяется целиком);
- ``backup.enabled``/``schedule``/``paths``/``databases`` → ``backup_configs``;
- ``backup.retention_days`` → ``backup_configs.retention`` (значение
  ``1..3650``);
- ``backup.kopia_policy`` в SQL не пишется (deprecated/ignored, warning);
- ``ServiceRef.path`` в SQL не хранится и вычисляется каталогом из
  ``services_root``/``core_root`` + visibility + name;
- ``backup_records`` и legacy-таблицы (``backups``, ``backup_schedules``,
  ``restore_jobs``) синхронизацией не затрагиваются.

Синхронизация выполняется одной транзакцией: при ошибке — ``rollback``,
прежняя проекция сохраняется. Схема SQLite не расширяется.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.models.service import (
    BackupConfig as BackupConfigRow,
    HealthConfig as HealthConfigRow,
    RoutingConfig as RoutingConfigRow,
    RoutingType,
    Service,
    ServiceStatus,
    ServiceType,
    ServiceVisibility,
)

if TYPE_CHECKING:  # pragma: no cover - только для типизации
    from app.services.config_catalog import ServiceConfig, SyncReport

logger = logging.getLogger(__name__)

RETENTION_MIN_DAYS = 1
RETENTION_MAX_DAYS = 3650
DEFAULT_RETENTION_DAYS = 7
DEFAULT_SCHEDULE = "0 2 * * *"


# ──────────────────────────────────────────────
# Внутреннее желаемое состояние из манифеста
# ──────────────────────────────────────────────


@dataclass(frozen=True)
class _DesiredRoute:
    type: RoutingType
    domain: str | None
    base_domain: str | None
    path: str | None
    port: int | None
    strip_prefix: bool
    internal_port: int


@dataclass(frozen=True)
class _DesiredHealth:
    enabled: bool = True
    endpoint: str = "/health"
    interval: str = "30s"
    timeout: str = "10s"
    retries: int = 3


@dataclass(frozen=True)
class _DesiredBackup:
    enabled: bool = False
    schedule: str = DEFAULT_SCHEDULE
    retention_days: int = DEFAULT_RETENTION_DAYS
    paths: tuple[str, ...] = ()
    databases: tuple[str, ...] = ()


@dataclass(frozen=True)
class _DesiredService:
    name: str
    display_name: str | None
    version: str
    description: str
    service_type: ServiceType
    visibility: ServiceVisibility
    tags: tuple[str, ...]
    routing: tuple[_DesiredRoute, ...]
    health: _DesiredHealth
    backup: _DesiredBackup


def _enum_value(value: Any) -> Any:
    """Вернуть ``value`` Enum-поля (или исходное значение)."""
    return value.value if isinstance(value, Enum) else value


def _coerce_service_type(raw: Any, service_name: str) -> ServiceType:
    if isinstance(raw, ServiceType):
        return raw
    try:
        return ServiceType(str(raw))
    except ValueError:
        logger.warning(
            "config sync: service=%s неизвестный type=%r — проецируется %s",
            service_name,
            raw,
            ServiceType.DOCKER_COMPOSE.value,
        )
        return ServiceType.DOCKER_COMPOSE


def _coerce_visibility(raw: Any, service_name: str) -> ServiceVisibility:
    if isinstance(raw, ServiceVisibility):
        return raw
    try:
        return ServiceVisibility(str(raw))
    except ValueError:
        logger.warning(
            "config sync: service=%s неизвестная visibility=%r — проецируется %s",
            service_name,
            raw,
            ServiceVisibility.INTERNAL.value,
        )
        return ServiceVisibility.INTERNAL


def _coerce_route_type(raw: Any, service_name: str, index: int) -> RoutingType | None:
    if isinstance(raw, RoutingType):
        return raw
    try:
        return RoutingType(str(raw))
    except ValueError:
        logger.warning(
            "config sync: service=%s routing[%d] неизвестный type=%r — маршрут "
            "не проецируется",
            service_name,
            index,
            raw,
        )
        return None


def _coerce_databases(raw: Any, service_name: str) -> tuple[str, ...]:
    result: list[str] = []
    for item in raw or ():
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, Mapping):
            url = item.get("url")
            if isinstance(url, str) and url:
                result.append(url)
            else:
                logger.warning(
                    "config sync: service=%s databases-запись без url пропущена",
                    service_name,
                )
        elif item is not None:
            result.append(str(item))
    return tuple(result)


def _desired_from_manifest(manifest: Any) -> _DesiredService:
    """Преобразовать нормализованный ``ServiceManifest`` в желаемое состояние."""
    name = getattr(manifest, "name", None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("manifest must have a non-empty name")
    name = name.strip()

    service_type = _coerce_service_type(
        getattr(manifest, "type", ServiceType.DOCKER_COMPOSE.value), name
    )
    visibility = _coerce_visibility(getattr(manifest, "visibility", "internal"), name)

    routing: list[_DesiredRoute] = []
    for index, route in enumerate(getattr(manifest, "routing", None) or ()):
        route_type = _coerce_route_type(getattr(route, "type", None), name, index)
        if route_type is None:
            continue
        strip_prefix_raw = getattr(route, "strip_prefix", True)
        internal_port_raw = getattr(route, "internal_port", 8000)
        routing.append(
            _DesiredRoute(
                type=route_type,
                domain=getattr(route, "domain", None),
                base_domain=getattr(route, "base_domain", None),
                path=getattr(route, "path", None),
                port=getattr(route, "port", None),
                strip_prefix=True if strip_prefix_raw is None else bool(strip_prefix_raw),
                internal_port=8000 if internal_port_raw is None else int(internal_port_raw),
            )
        )

    health_obj = getattr(manifest, "health", None)
    if health_obj is None:
        health = _DesiredHealth()
    else:
        health = _DesiredHealth(
            enabled=bool(getattr(health_obj, "enabled", True)),
            endpoint=str(getattr(health_obj, "endpoint", "/health")),
            interval=str(getattr(health_obj, "interval", "30s")),
            timeout=str(getattr(health_obj, "timeout", "10s")),
            retries=int(getattr(health_obj, "retries", 3)),
        )

    backup_obj = getattr(manifest, "backup", None)
    if backup_obj is None:
        backup = _DesiredBackup()
    else:
        # Deprecated-поле: принимается моделью, но в проекцию не пишется.
        if getattr(backup_obj, "kopia_policy", None) is not None:
            logger.warning("backup.kopia_policy is deprecated and ignored")
        raw_retention = getattr(backup_obj, "retention_days", DEFAULT_RETENTION_DAYS)
        try:
            retention_days = int(raw_retention)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"service={name}: backup.retention_days must be an integer"
            ) from exc
        if not RETENTION_MIN_DAYS <= retention_days <= RETENTION_MAX_DAYS:
            raise ValueError(
                f"service={name}: backup.retention_days={retention_days} вне "
                f"диапазона {RETENTION_MIN_DAYS}..{RETENTION_MAX_DAYS}"
            )
        backup = _DesiredBackup(
            enabled=bool(getattr(backup_obj, "enabled", False)),
            schedule=str(getattr(backup_obj, "schedule", DEFAULT_SCHEDULE)),
            retention_days=retention_days,
            paths=tuple(str(p) for p in (getattr(backup_obj, "paths", None) or ())),
            databases=_coerce_databases(
                getattr(backup_obj, "databases", None), name
            ),
        )

    tags = tuple(str(t) for t in (getattr(manifest, "tags", None) or ()))
    return _DesiredService(
        name=name,
        display_name=getattr(manifest, "display_name", None),
        version=str(getattr(manifest, "version", "1.0.0") or "1.0.0"),
        description=str(getattr(manifest, "description", "") or ""),
        service_type=service_type,
        visibility=visibility,
        tags=tags,
        routing=tuple(routing),
        health=health,
        backup=backup,
    )


# ──────────────────────────────────────────────
# ConfigProjection
# ──────────────────────────────────────────────


class ConfigProjection:
    """Транзакционная SQL-проекция декларативного конфигурационного состояния.

    Parameters
    ----------
    session_factory:
        Вызываемый объект без аргументов, возвращающий новый синхронный
        ``Session`` (например, ``SessionLocal``); сессия используется как
        контекст-менеджер и закрывается по завершении операции.
    """

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        if session_factory is None or not callable(session_factory):
            raise ValueError("ConfigProjection requires a callable session_factory")
        self._session_factory = session_factory

    # ── чтение ──────────────────────────────────────────────────────────

    def _load_options(self):
        return (
            selectinload(Service.routing_configs),
            selectinload(Service.health_config),
            selectinload(Service.backup_config),
        )

    def list_services(self) -> list["ServiceConfig"]:
        """Вернуть все сервисы проекции, отсортированные по ``name``."""
        with self._session_factory() as session:
            stmt = (
                select(Service)
                .options(*self._load_options())
                .order_by(Service.name)
            )
            rows = session.execute(stmt).scalars().all()
            return [self._row_to_config(row) for row in rows]

    def get_service(self, name: str) -> "ServiceConfig | None":
        """Вернуть сервис проекции по имени или ``None``."""
        with self._session_factory() as session:
            stmt = (
                select(Service)
                .options(*self._load_options())
                .where(Service.name == name)
            )
            row = session.execute(stmt).scalar_one_or_none()
            if row is None:
                return None
            return self._row_to_config(row)

    # ── синхронизация ───────────────────────────────────────────────────

    def sync(
        self,
        manifests: Mapping[str, Any] | Iterable[Any],
    ) -> "SyncReport":
        """Одной транзакцией синхронизировать проекцию с FS-манифестами.

        Ошибка любого шага → ``rollback`` и проброс исключения (каталог
        логирует и превращает её в ``SyncReport(error=...)``); прежняя
        проекция сохраняется.
        """
        from app.services.config_catalog import SyncReport

        items = self._coerce_manifests(manifests)
        with self._session_factory() as session:
            try:
                report = self._sync_in_session(session, items)
                session.commit()
                return report
            except Exception:
                session.rollback()
                raise

    def replace_manifest(self, manifest: Any) -> str:
        """Upsert одного манифеста в отдельной транзакции.

        Возвращает ``"created"``, ``"updated"`` или ``"unchanged"``.
        Отсутствующие в переданном манифесте сервисы не удаляются (для
        полного reconcile используйте ``sync``).
        """
        desired = _desired_from_manifest(manifest)
        with self._session_factory() as session:
            try:
                row = session.execute(
                    select(Service).where(Service.name == desired.name)
                ).scalar_one_or_none()
                if row is None:
                    self._create_service(session, desired)
                    status = "created"
                else:
                    changed = self._diff_service(session, row, desired)
                    if changed:
                        logger.warning(
                            "config sync: service=%s projection differs from FS "
                            "manifest fields=%s — overwriting with FS values",
                            desired.name,
                            ",".join(changed),
                        )
                        self._update_service(session, row, desired)
                        status = "updated"
                    else:
                        status = "unchanged"
                session.commit()
                return status
            except Exception:
                session.rollback()
                raise

    def delete_missing(self, present_names: Iterable[str]) -> list[str]:
        """Удалить из проекции сервисы, которых нет в ``present_names``.

        Возвращает список удалённых имён. ``backup_records`` и legacy-таблицы
        не затрагиваются.
        """
        present = {str(name) for name in present_names}
        with self._session_factory() as session:
            try:
                rows = session.execute(select(Service).order_by(Service.name)).scalars().all()
                deleted: list[str] = []
                for row in rows:
                    if row.name in present:
                        continue
                    logger.warning(
                        "config sync: service=%s отсутствует в FS-каталоге — "
                        "удаляется из проекции",
                        row.name,
                    )
                    self._delete_service(session, row)
                    deleted.append(row.name)
                session.commit()
                return deleted
            except Exception:
                session.rollback()
                raise

    # ── внутренние шаги синхронизации ───────────────────────────────────

    @staticmethod
    def _coerce_manifests(
        manifests: Mapping[str, Any] | Iterable[Any],
    ) -> list[Any]:
        if isinstance(manifests, Mapping):
            raw_items = list(manifests.values())
        else:
            raw_items = list(manifests)
        by_name: dict[str, Any] = {}
        for manifest in raw_items:
            name = getattr(manifest, "name", None)
            if not isinstance(name, str) or not name.strip():
                raise ValueError("manifest must have a non-empty name")
            key = name.strip()
            if key in by_name:
                logger.warning(
                    "config sync: дублирующийся manifest name=%s — используется последний",
                    key,
                )
            by_name[key] = manifest
        return [by_name[name] for name in sorted(by_name)]

    def _sync_in_session(self, session: Session, manifests: list[Any]) -> "SyncReport":
        from app.services.config_catalog import SyncReport

        existing_rows = session.execute(select(Service)).scalars().all()
        existing = {row.name: row for row in existing_rows}

        created = updated = deleted = unchanged = 0
        present: set[str] = set()

        for manifest in manifests:
            desired = _desired_from_manifest(manifest)
            present.add(desired.name)
            row = existing.get(desired.name)
            if row is None:
                self._create_service(session, desired)
                created += 1
                continue
            changed = self._diff_service(session, row, desired)
            if changed:
                logger.warning(
                    "config sync: service=%s projection differs from FS manifest "
                    "fields=%s — overwriting with FS values",
                    desired.name,
                    ",".join(changed),
                )
                self._update_service(session, row, desired)
                updated += 1
            else:
                unchanged += 1

        stale_names = sorted(set(existing) - present)
        for name in stale_names:
            logger.warning(
                "config sync: service=%s отсутствует в FS-каталоге — удаляется "
                "из проекции",
                name,
            )
            self._delete_service(session, existing[name])
            deleted += 1

        session.flush()
        return SyncReport(
            created=created,
            updated=updated,
            deleted=deleted,
            unchanged=unchanged,
        )

    def _create_service(self, session: Session, desired: _DesiredService) -> None:
        row = Service(
            name=desired.name,
            display_name=desired.display_name,
            version=desired.version,
            description=desired.description,
            type=desired.service_type,
            visibility=desired.visibility,
            status=ServiceStatus.UNKNOWN,
            tags=list(desired.tags),
        )
        session.add(row)
        session.flush()
        self._replace_children(session, row.id, desired)

    def _update_service(
        self, session: Session, row: Service, desired: _DesiredService
    ) -> None:
        # status — runtime-состояние, не декларативный конфиг: не перезаписываем.
        row.display_name = desired.display_name
        row.version = desired.version
        row.description = desired.description
        row.type = desired.service_type
        row.visibility = desired.visibility
        row.tags = list(desired.tags)
        session.flush()
        self._replace_children(session, row.id, desired)

    def _delete_service(self, session: Session, row: Service) -> None:
        self._delete_children(session, row.id)
        session.execute(
            delete(Service)
            .where(Service.id == row.id)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    def _delete_children(session: Session, service_id: int) -> None:
        for model in (RoutingConfigRow, HealthConfigRow, BackupConfigRow):
            session.execute(
                delete(model)
                .where(model.service_id == service_id)
                .execution_options(synchronize_session=False)
            )

    def _replace_children(
        self, session: Session, service_id: int, desired: _DesiredService
    ) -> None:
        """Заменить дочерние конфиги сервиса целиком (delete + insert)."""
        self._delete_children(session, service_id)
        for route in desired.routing:
            session.add(
                RoutingConfigRow(
                    service_id=service_id,
                    type=route.type,
                    domain=route.domain,
                    base_domain=route.base_domain,
                    path=route.path,
                    port=route.port,
                    strip_prefix=route.strip_prefix,
                    internal_port=route.internal_port,
                    headers=None,
                )
            )
        health = desired.health
        session.add(
            HealthConfigRow(
                service_id=service_id,
                enabled=health.enabled,
                endpoint=health.endpoint,
                interval=health.interval,
                timeout=health.timeout,
                retries=health.retries,
            )
        )
        backup = desired.backup
        session.add(
            BackupConfigRow(
                service_id=service_id,
                enabled=backup.enabled,
                schedule=backup.schedule,
                retention=backup.retention_days,
                paths=list(backup.paths),
                databases=list(backup.databases),
            )
        )
        session.flush()

    # ── diff существующей строки с манифестом ───────────────────────────

    @staticmethod
    def _route_tuple(route: RoutingConfigRow) -> tuple:
        strip_prefix = route.strip_prefix
        internal_port = route.internal_port
        return (
            _enum_value(route.type),
            route.domain,
            route.base_domain,
            route.path,
            route.port,
            True if strip_prefix is None else bool(strip_prefix),
            8000 if internal_port is None else int(internal_port),
        )

    @staticmethod
    def _desired_route_tuple(route: _DesiredRoute) -> tuple:
        return (
            route.type.value,
            route.domain,
            route.base_domain,
            route.path,
            route.port,
            bool(route.strip_prefix),
            int(route.internal_port),
        )

    def _diff_service(
        self, session: Session, row: Service, desired: _DesiredService
    ) -> list[str]:
        changed: list[str] = []

        if row.display_name != desired.display_name:
            changed.append("display_name")
        if (row.version or "1.0.0") != desired.version:
            changed.append("version")
        if (row.description or "") != desired.description:
            changed.append("description")
        if _enum_value(row.type) != desired.service_type.value:
            changed.append("type")
        if _enum_value(row.visibility) != desired.visibility.value:
            changed.append("visibility")
        if list(row.tags or []) != list(desired.tags):
            changed.append("tags")

        routes = session.execute(
            select(RoutingConfigRow)
            .where(RoutingConfigRow.service_id == row.id)
            .order_by(RoutingConfigRow.id)
        ).scalars().all()
        if [self._route_tuple(route) for route in routes] != [
            self._desired_route_tuple(route) for route in desired.routing
        ]:
            changed.append("routing")

        health_rows = session.execute(
            select(HealthConfigRow).where(HealthConfigRow.service_id == row.id)
        ).scalars().all()
        health = desired.health
        if len(health_rows) != 1 or (
            bool(health_rows[0].enabled),
            health_rows[0].endpoint,
            health_rows[0].interval,
            health_rows[0].timeout,
            int(health_rows[0].retries or 0),
        ) != (
            bool(health.enabled),
            health.endpoint,
            health.interval,
            health.timeout,
            int(health.retries),
        ):
            changed.append("health")

        backup_rows = session.execute(
            select(BackupConfigRow).where(BackupConfigRow.service_id == row.id)
        ).scalars().all()
        backup = desired.backup
        if len(backup_rows) != 1 or (
            bool(backup_rows[0].enabled),
            backup_rows[0].schedule,
            int(backup_rows[0].retention or 0),
            list(backup_rows[0].paths or []),
            list(backup_rows[0].databases or []),
        ) != (
            bool(backup.enabled),
            backup.schedule,
            int(backup.retention_days),
            list(backup.paths),
            list(backup.databases),
        ):
            changed.append("backup")

        return changed

    # ── ORM → доменный тип каталога ─────────────────────────────────────

    @staticmethod
    def _row_to_config(row: Service) -> "ServiceConfig":
        from app.services.config_catalog import (
            BackupServiceConfig,
            HealthConfigView,
            RoutingConfigView,
            ServiceConfig,
        )

        routing_rows = sorted(
            row.routing_configs or [],
            key=lambda route: (route.id is None, route.id or 0),
        )
        routing = tuple(
            RoutingConfigView(
                type=str(_enum_value(route.type)),
                domain=route.domain,
                base_domain=route.base_domain,
                path=route.path,
                port=route.port,
                strip_prefix=True
                if route.strip_prefix is None
                else bool(route.strip_prefix),
                internal_port=8000
                if route.internal_port is None
                else int(route.internal_port),
            )
            for route in routing_rows
        )

        health_row = row.health_config
        health = (
            None
            if health_row is None
            else HealthConfigView(
                enabled=bool(health_row.enabled),
                endpoint=health_row.endpoint or "/health",
                interval=health_row.interval or "30s",
                timeout=health_row.timeout or "10s",
                retries=3 if health_row.retries is None else int(health_row.retries),
            )
        )

        backup_row = row.backup_config
        backup = (
            None
            if backup_row is None
            else BackupServiceConfig(
                enabled=bool(backup_row.enabled),
                schedule=backup_row.schedule or DEFAULT_SCHEDULE,
                retention_days=(
                    DEFAULT_RETENTION_DAYS
                    if backup_row.retention is None
                    else int(backup_row.retention)
                ),
                paths=tuple(str(p) for p in (backup_row.paths or [])),
                databases=tuple(str(d) for d in (backup_row.databases or [])),
            )
        )

        return ServiceConfig(
            name=row.name,
            display_name=row.display_name,
            version=row.version or "1.0.0",
            description=row.description or "",
            type=str(_enum_value(row.type)),
            visibility=str(_enum_value(row.visibility)),
            status=str(_enum_value(row.status) or "unknown"),
            tags=tuple(str(t) for t in (row.tags or [])),
            routing=routing,
            health=health,
            backup=backup,
        )


__all__ = ["ConfigProjection"]
