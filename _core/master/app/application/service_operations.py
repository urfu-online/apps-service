"""Прикладной фасад операций жизненного цикла сервисов (ADR-004 §2/§6, T4.2).

``ServiceOperations`` — единственный вход UI/API к мутациям сервисов
(``deploy``/``restart``/``stop``) и точечным чтениям каталога/статистики:

- сервис резолвится на сервере из каталога/discovery (клиент передаёт только
  имя/идентификатор);
- каждая мутация проверяет ``Principal`` через
  ``AccessGuard.require_mutation``: в ``read_only`` (включая fail-closed при
  недоступном провайдере) или без principal возвращается typed-ошибка
  ``denied``, а Docker-менеджер не вызывается;
- вызов адаптера (``DockerManager``) обёрнут в ``OperationResult`` /
  ``OperationError``; фасад не бросает на внешних сбоях;
- каждая мутация пишет ``AuditEvent(action=service.mutation)`` с principal,
  объектом и исходом в ``AuditSink`` (best-effort, без секретов).
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Generic, Mapping, TypeVar

from app.core.access import AccessDenied, Principal
from app.core.audit import AuditAction, AuditEvent, AuditOutcome, AuditSink

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Закрытый набор kind ошибок фасада сервисных операций.
KIND_SERVICE_NOT_FOUND = "service_not_found"
KIND_INVALID_VALUE = "invalid_value"
KIND_DENIED = "denied"
KIND_UNAVAILABLE = "unavailable"
KIND_FAILED = "failed"


@dataclass(frozen=True)
class OperationError:
    """Типизированная ошибка прикладной операции сервиса."""

    kind: str
    reason: str | None = None
    object_id: str | None = None


@dataclass(frozen=True)
class OperationResult(Generic[T]):
    """Результат операции фасада: либо ``ok``, либо ``error``."""

    ok: T | None = None
    error: OperationError | None = None

    @property
    def is_ok(self) -> bool:
        """Успешна ли операция (нет типизированной ошибки)."""
        return self.error is None


_AUDIT_OUTCOME_BY_KIND: Mapping[str, AuditOutcome] = {
    KIND_SERVICE_NOT_FOUND: AuditOutcome.NOT_FOUND,
    KIND_INVALID_VALUE: AuditOutcome.INVALID,
    KIND_DENIED: AuditOutcome.DENIED,
    KIND_UNAVAILABLE: AuditOutcome.UNAVAILABLE,
    KIND_FAILED: AuditOutcome.FAILED,
}


def _audit_outcome_for_kind(kind: str | None) -> AuditOutcome:
    if kind is None:
        return AuditOutcome.OK
    return _AUDIT_OUTCOME_BY_KIND.get(kind, AuditOutcome.FAILED)


def _result_is_success(payload: Mapping[str, Any]) -> bool:
    """Успешен ли результат Docker-менеджера (включая partial success)."""
    return bool(payload.get("success")) or bool(payload.get("partial_success"))


class ServiceOperations:
    """Фасад deploy/restart/stop и чтения каталога/статистики сервисов.

    Parameters
    ----------
    discovery:
        Источник сервисов (``ServiceDiscovery``/каталог) с методами
        ``get_service``/``services`` (опционально ``scan_all``).
    docker:
        Адаптер Docker-менеджера с ``deploy_service``/``restart_service``/
        ``stop_service``/``get_stats``.
    audit_sink:
        Приёмник ``AuditEvent`` для мутаций (best-effort).
    catalog:
        Совместимый alias для ``discovery``.
    guard:
        Явный ``AccessGuard`` (для тестов/DI); по умолчанию берётся активный
        guard приложения на момент операции.
    caddy:
        Опциональный менеджер Caddy для пост-деплой регенерации маршрутов.
    """

    def __init__(
        self,
        discovery: Any | None = None,
        docker: Any | None = None,
        audit_sink: AuditSink | Any | None = None,
        *,
        catalog: Any | None = None,
        docker_manager: Any | None = None,
        guard: Any | None = None,
        caddy: Any | None = None,
    ) -> None:
        self._catalog = catalog if catalog is not None else discovery
        self._docker = docker if docker is not None else docker_manager
        self._audit_sink = audit_sink
        self._guard = guard
        self._caddy = caddy

    # ── доступ / аудит ──────────────────────────────────────────────────

    def _resolve_guard(self) -> Any:
        if self._guard is not None:
            return self._guard
        from app.core import access as access_module

        return access_module.get_active_guard()

    def _audit(
        self,
        principal: Principal | str | Mapping[str, Any] | None,
        service_name: str | None,
        *,
        kind: str | None,
    ) -> None:
        sink = self._audit_sink
        if sink is None:
            return
        event = AuditEvent(
            principal=principal,
            action=AuditAction.SERVICE_MUTATION,
            object_id=service_name,
            service=service_name,
            outcome=_audit_outcome_for_kind(kind),
            error_code=kind,
        )
        try:
            sink.record(event)
        except Exception:  # noqa: BLE001 — аудит best-effort
            logger.debug("Audit record failed for service.mutation", exc_info=True)

    # ── чтение ──────────────────────────────────────────────────────────

    def list_services(self) -> list[Any]:
        """Список сервисов из каталога/discovery."""
        services = getattr(self._catalog, "services", None)
        if isinstance(services, Mapping):
            return list(services.values())
        if isinstance(services, (list, tuple)):
            return list(services)
        lister = getattr(self._catalog, "list_services", None)
        if callable(lister):
            try:
                return list(lister())
            except Exception as exc:  # noqa: BLE001 — фасад не бросает
                logger.error("Service list failed: %s", type(exc).__name__)
                return []
        return []

    def get_service(self, service_name: str) -> Any | None:
        """Найти сервис по имени (``None`` при отсутствии/ошибке)."""
        if not isinstance(service_name, str) or not service_name:
            return None
        if self._catalog is None:
            return None
        try:
            return self._catalog.get_service(service_name)
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Service lookup failed: %s", type(exc).__name__)
            return None

    def get_service_by_id(self, service_id: Any) -> Any | None:
        """Найти сервис по идентификатору (совместимость с deployments API)."""
        if self._catalog is None:
            return None
        getter = getattr(self._catalog, "get_service_by_id", None)
        if callable(getter):
            try:
                return getter(service_id)
            except Exception as exc:  # noqa: BLE001 — фасад не бросает
                logger.error("Service lookup by id failed: %s", type(exc).__name__)
                return None
        for service in self.list_services():
            if getattr(service, "id", None) == service_id:
                return service
        return None

    async def get_stats(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Статистика контейнеров сервиса (read-only операция)."""
        del principal  # чтение не мутация; параметр сохранён для единого контракта
        service, error = self._resolve_service(service_name)
        if error is not None:
            return OperationResult(error=error)
        docker = self._docker
        method = getattr(docker, "get_stats", None) if docker is not None else None
        if not callable(method):
            return OperationResult(
                error=OperationError(
                    kind=KIND_UNAVAILABLE,
                    reason="Docker manager недоступен",
                    object_id=service_name,
                )
            )
        try:
            stats = method(service)
            if inspect.isawaitable(stats):
                stats = await stats
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Service stats failed for %s: %s", service_name, type(exc).__name__)
            return OperationResult(
                error=OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось получить статистику сервиса",
                    object_id=service_name,
                )
            )
        return OperationResult(ok=dict(stats or {}))

    # ── мутации ─────────────────────────────────────────────────────────

    async def deploy(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
        build: bool = True,
        pull: bool = False,
    ) -> OperationResult[dict[str, Any]]:
        """Задеплоить/передеплоить сервис через Docker-адаптер."""
        return await self._mutate(
            "deploy_service",
            service_name,
            principal,
            kwargs={"build": bool(build), "pull": bool(pull)},
            reconcile=True,
        )

    async def restart(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Перезапустить сервис через Docker-адаптер."""
        return await self._mutate("restart_service", service_name, principal)

    async def stop(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Остановить сервис через Docker-адаптер."""
        return await self._mutate("stop_service", service_name, principal)

    # Совместимые alias-имена (как у DockerManager) для внешних вызовов.
    async def deploy_service(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
        build: bool = True,
        pull: bool = False,
    ) -> OperationResult[dict[str, Any]]:
        """Alias ``deploy`` (совместимость с DockerManager API)."""
        return await self.deploy(service_name, principal, build=build, pull=pull)

    async def restart_service(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Alias ``restart`` (совместимость с DockerManager API)."""
        return await self.restart(service_name, principal)

    async def stop_service(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Alias ``stop`` (совместимость с DockerManager API)."""
        return await self.stop(service_name, principal)

    # ── внутренняя логика мутаций ───────────────────────────────────────

    def _resolve_service(
        self,
        service_name: str,
    ) -> tuple[Any | None, OperationError | None]:
        if not isinstance(service_name, str) or not service_name:
            return None, OperationError(
                kind=KIND_INVALID_VALUE,
                reason="Некорректное имя сервиса",
                object_id=str(service_name),
            )
        if self._catalog is None:
            return None, OperationError(
                kind=KIND_SERVICE_NOT_FOUND,
                reason="Service not found",
                object_id=service_name,
            )
        try:
            service = self._catalog.get_service(service_name)
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Service lookup failed: %s", type(exc).__name__)
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Не удалось получить сервис",
                object_id=service_name,
            )
        if service is None:
            return None, OperationError(
                kind=KIND_SERVICE_NOT_FOUND,
                reason="Service not found",
                object_id=service_name,
            )
        return service, None

    def _require_mutation(
        self,
        principal: Principal | str | Mapping[str, Any] | None,
        service_name: str,
    ) -> OperationError | None:
        """Проверить право на мутацию через ``AccessGuard.require_mutation``."""
        try:
            self._resolve_guard().require_mutation(principal)
        except AccessDenied as exc:
            return OperationError(
                kind=KIND_DENIED,
                reason=str(exc.detail),
                object_id=service_name,
            )
        except Exception as exc:  # noqa: BLE001 — fail-closed
            logger.warning("Mutation guard failed (%s); denying", type(exc).__name__)
            return OperationError(
                kind=KIND_DENIED,
                reason="Мутация запрещена",
                object_id=service_name,
            )
        return None

    async def _mutate(
        self,
        method_name: str,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None,
        *,
        kwargs: Mapping[str, Any] | None = None,
        reconcile: bool = False,
    ) -> OperationResult[dict[str, Any]]:
        denied = self._require_mutation(principal, service_name)
        if denied is not None:
            self._audit(principal, service_name, kind=denied.kind)
            return OperationResult(error=denied)

        service, error = self._resolve_service(service_name)
        if error is not None:
            self._audit(principal, service_name, kind=error.kind)
            return OperationResult(error=error)

        docker = self._docker
        method = getattr(docker, method_name, None) if docker is not None else None
        if not callable(method):
            unavailable = OperationError(
                kind=KIND_UNAVAILABLE,
                reason="Docker manager недоступен",
                object_id=service_name,
            )
            self._audit(principal, service_name, kind=unavailable.kind)
            return OperationResult(error=unavailable)

        try:
            result = method(service, **dict(kwargs or {}))
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error(
                "Service %s failed for %s: %s",
                method_name,
                service_name,
                type(exc).__name__,
            )
            failed = OperationError(
                kind=KIND_FAILED,
                reason=str(exc) or type(exc).__name__,
                object_id=service_name,
            )
            self._audit(principal, service_name, kind=failed.kind)
            return OperationResult(error=failed)

        if not isinstance(result, Mapping):
            invalid = OperationError(
                kind=KIND_FAILED,
                reason="Некорректный ответ Docker manager",
                object_id=service_name,
            )
            self._audit(principal, service_name, kind=invalid.kind)
            return OperationResult(error=invalid)

        payload = dict(result)
        if reconcile and _result_is_success(payload):
            await self._reconcile_after_deploy()

        kind = None if _result_is_success(payload) else KIND_FAILED
        self._audit(principal, service_name, kind=kind)
        return OperationResult(ok=payload)

    async def _reconcile_after_deploy(self) -> None:
        """Пересканировать каталог и перегенерировать Caddy после деплоя.

        Best-effort: сбой синхронизации/регенерации не отменяет уже
        выполненный деплой (ошибка логируется).
        """
        scan_all = getattr(self._catalog, "scan_all", None)
        if not callable(scan_all):
            return
        try:
            scan_result = scan_all()
            if inspect.isawaitable(scan_result):
                await scan_result
            regenerate = (
                getattr(self._caddy, "regenerate_all", None)
                if self._caddy is not None
                else None
            )
            if callable(regenerate):
                services = getattr(self._catalog, "services", None)
                regen_result = regenerate(services if isinstance(services, Mapping) else {})
                if inspect.isawaitable(regen_result):
                    await regen_result
        except Exception as exc:  # noqa: BLE001 — деплой уже выполнен
            logger.warning(
                "Post-deploy reconcile failed: %s",
                type(exc).__name__,
            )


def get_service_operations() -> ServiceOperations | None:
    """Получить фасад сервисов из ``app.state`` (или собрать совместимый).

    В production фасад создаётся один раз в composition root
    (``startup_tasks``). Если он не задан (unit-тесты/частичная
    инициализация), строится легкий совместимый экземпляр из текущих
    ``app.state``-зависимостей без кэширования, чтобы подмены в тестах не
    залипали.
    """
    try:
        from app.main import app as master_app
    except Exception:  # noqa: BLE001 — unit-контекст без app.main
        return None
    state = master_app.state
    operations = getattr(state, "service_operations", None)
    if operations is not None:
        return operations
    discovery = getattr(state, "discovery", None)
    if discovery is None:
        return None
    return ServiceOperations(
        discovery=discovery,
        docker=getattr(state, "docker", None),
        audit_sink=getattr(state, "audit_sink", None),
        caddy=getattr(state, "caddy", None),
    )


__all__ = [
    "KIND_DENIED",
    "KIND_FAILED",
    "KIND_INVALID_VALUE",
    "KIND_SERVICE_NOT_FOUND",
    "KIND_UNAVAILABLE",
    "OperationError",
    "OperationResult",
    "ServiceOperations",
    "get_service_operations",
]
