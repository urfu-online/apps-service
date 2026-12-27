"""Каталог декларативной конфигурации сервисов (T2.1, ADR-005).

FS-манифест (``service.yml`` + ``service.local.yml``) — единственный владелец
декларативной конфигурации. ``ServiceConfigCatalog`` читает конфигурацию из
SQL-проекции (``ConfigProjection``), обновляемой идемпотентной транзакционной
синхронизацией ``sync(manifests)`` на startup/rescan/watch:

- upsert ``Service`` по ``name`` (FS побеждает расходящиеся строки с warning);
- дочерние ``RoutingConfig``/``HealthConfig``/``BackupConfig`` заменяются
  целиком;
- сервисы, отсутствующие в FS-каталоге, удаляются из проекции с warning;
- ``BackupRecord`` и legacy-таблицы синхронизацией не затрагиваются;
- ошибка транзакции откатывается: прежняя проекция сохраняется, ошибка
  логируется и доступна через ``last_sync_error`` (readiness).

Типы ``ServiceConfig``/``RoutingConfigView``/``HealthConfigView``/
``BackupServiceConfig`` — декларативное представление сервиса для рантайма
(фасад операций, планировщик). ``backup.retention_days`` (``1..3650``) —
единственная семантика retention; ``backup.kopia_policy`` deprecated и
игнорируется (warning логируется на уровне модели ``BackupConfig``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from app.core.paths import resolve_service_roots

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - только для типизации
    from app.repositories.config_projection import ConfigProjection


# ──────────────────────────────────────────────
# Декларативные типы каталога
# ──────────────────────────────────────────────


@dataclass(frozen=True)
class RoutingConfigView:
    """Проекция routing-записи сервиса (``container_name`` в SQL не хранится)."""

    type: str
    domain: str | None = None
    base_domain: str | None = None
    path: str | None = None
    port: int | None = None
    strip_prefix: bool = True
    internal_port: int = 8000


@dataclass(frozen=True)
class HealthConfigView:
    """Проекция ``health.*`` сервиса."""

    enabled: bool = True
    endpoint: str = "/health"
    interval: str = "30s"
    timeout: str = "10s"
    retries: int = 3


@dataclass(frozen=True)
class BackupServiceConfig:
    """Декларативная конфигурация бэкапа сервиса.

    ``kopia_policy`` отсутствует в модели: поле deprecated и игнорируется.
    Единственная семантика хранения — ``retention_days`` (``1..3650``).
    """

    enabled: bool = False
    schedule: str = "0 2 * * *"
    retention_days: int = 7
    paths: tuple[str, ...] = ()
    databases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceConfig:
    """Декларативная конфигурация сервиса из каталога (FS-проекция).

    ``path`` вычисляется из ``services_root``/``core_root`` + visibility +
    name (в SQL не хранится, см. спеку §3.2).
    """

    name: str
    display_name: str | None = None
    version: str = "1.0.0"
    description: str = ""
    type: str = "docker-compose"
    visibility: str = "internal"
    status: str = "unknown"
    tags: tuple[str, ...] = ()
    routing: tuple[RoutingConfigView, ...] = ()
    health: HealthConfigView | None = None
    backup: BackupServiceConfig | None = None
    path: Path | None = None

    @property
    def backup_config(self) -> BackupServiceConfig | None:
        """Совместимый alias для ``backup`` (как у SQL-модели ``Service``)."""
        return self.backup


@dataclass(frozen=True)
class SyncReport:
    """Итог синхронизации проекции с FS-манифестами.

    ``created``/``updated``/``deleted``/``unchanged`` считаются по сервисам.
    При ошибке транзакции (rollback) выставлен ``error``, прежняя проекция
    сохранена.
    """

    created: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True, если синхронизация завершилась без ошибки."""
        return self.error is None


# ──────────────────────────────────────────────
# ServiceConfigCatalog
# ──────────────────────────────────────────────


class ServiceConfigCatalog:
    """Чтение декларативной конфигурации и синхронизация SQL-проекции.

    Parameters
    ----------
    projection:
        ``ConfigProjection`` (SQL-репозиторий), владеющий одной транзакцией
        синхронизации.
    services_root:
        Корень каталога сервисов; по умолчанию ``settings.SERVICES_PATH``.
    core_root:
        Корень core-сервисов; по умолчанию ``services_root.parent / "_core"``
        (или ``CORE_PATH`` из настроек) — единый резолвер
        :func:`app.core.paths.resolve_service_roots` (B4).
    """

    def __init__(
        self,
        projection: "ConfigProjection",
        *,
        services_root: str | Path | None = None,
        core_root: str | Path | None = None,
    ) -> None:
        if projection is None:
            raise ValueError("ServiceConfigCatalog requires a projection")
        self._projection = projection
        settings = None
        if services_root is None:
            from app.config import settings as app_settings

            settings = app_settings
        self._services_root, self._core_root = resolve_service_roots(
            services_root,
            core_root,
            settings=settings,
        )
        self._last_sync_error: str | None = None
        self._last_sync_report: SyncReport | None = None

    # ── свойства ────────────────────────────────────────────────────────

    @property
    def services_root(self) -> Path:
        """Корень каталога сервисов."""
        return self._services_root

    @property
    def core_root(self) -> Path:
        """Корень core-сервисов."""
        return self._core_root

    @property
    def last_sync_error(self) -> str | None:
        """Текст последней ошибки синхронизации (``None`` при успехе)."""
        return self._last_sync_error

    @property
    def last_sync_report(self) -> SyncReport | None:
        """Итог последней синхронизации (``None`` до первого вызова)."""
        return self._last_sync_report

    @property
    def services(self) -> dict[str, ServiceConfig]:
        """Словарь ``name -> ServiceConfig`` (совместимость с discovery)."""
        return {service.name: service for service in self.list_services()}

    # ── чтение ──────────────────────────────────────────────────────────

    def list_services(self) -> list[ServiceConfig]:
        """Вернуть все сервисы проекции (с вычисленным ``path``)."""
        return [self._with_path(service) for service in self._projection.list_services()]

    def get_service(self, name: str) -> ServiceConfig | None:
        """Вернуть сервис по имени или ``None``, если его нет в проекции."""
        if not isinstance(name, str) or not name:
            return None
        service = self._projection.get_service(name)
        if service is None:
            return None
        return self._with_path(service)

    # ── синхронизация ───────────────────────────────────────────────────

    def sync(
        self,
        manifests: Mapping[str, Any] | Iterable[Any],
    ) -> SyncReport:
        """Идемпотентно синхронизировать проекцию с нормализованными манифестами.

        ``manifests`` — ``dict`` из ``ServiceDiscovery.scan_all()`` либо любая
        коллекция ``ServiceManifest``. Ошибка транзакции не бросается наружу:
        проекция откатывается, ошибка логируется и сохраняется в
        ``last_sync_error``; возвращается ``SyncReport(error=...)``.
        """
        try:
            report = self._projection.sync(manifests)
        except Exception as exc:  # noqa: BLE001 — rollback уже выполнен проекцией
            error_text = str(exc) or type(exc).__name__
            self._last_sync_error = error_text
            self._last_sync_report = None
            logger.error(
                "ServiceConfigCatalog sync failed; previous projection preserved: %s",
                error_text,
                exc_info=True,
            )
            return SyncReport(error=error_text)
        self._last_sync_error = None
        self._last_sync_report = report
        logger.info(
            "ServiceConfigCatalog sync complete: created=%d updated=%d deleted=%d "
            "unchanged=%d",
            report.created,
            report.updated,
            report.deleted,
            report.unchanged,
        )
        return report

    # ── пути ────────────────────────────────────────────────────────────

    def resolve_service_path(self, visibility: str, name: str) -> Path:
        """Вычислить путь сервиса из раскладки (``_core`` или visibility/name)."""
        if visibility == "core":
            return self._core_root / name
        return self._services_root / (visibility or "internal") / name

    def _with_path(self, service: ServiceConfig) -> ServiceConfig:
        if service.path is not None:
            return service
        return replace(
            service,
            path=self.resolve_service_path(service.visibility, service.name),
        )


__all__ = [
    "BackupServiceConfig",
    "HealthConfigView",
    "RoutingConfigView",
    "ServiceConfig",
    "ServiceConfigCatalog",
    "SyncReport",
]
