"""KopiaBackupManager — совместимый shim над ``KopiaCliGateway`` (T2.2).

После T2.2 менеджер не собирает окружение/argv и не хардкодит пути:
- подключение и таймауты — ``KopiaConnectionConfig``;
- источник/цель restore — ``ServicePathResolver``;
- операции create/restore/delete/retention — ``KopiaGateway``;
- модуль не читает окружение процесса и не запускает процессы сам.

Методы сохраняют legacy-контракт (``BackupRecord``/dict/исключения) до
финального перевода фасада ``BackupOperations`` на gateway в T2.4; после
T2.4 shim может быть удалён. ``enforce_retention`` делегирует
``gateway.apply_retention`` (list/delete Kopia) и возвращает типизированный
``KopiaOutcome[RetentionReport]``; legacy policy-скрипт и его флаги в runtime
не используются.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.backup import BackupRecord
from app.models.service import Service
from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.gateway import (
    KopiaCliGateway,
    is_valid_snapshot_id,
    parse_manifest_id,
)
from app.services.kopia.models import (
    KopiaOutcome,
    KopiaOutcomeKind,
    RetentionReport,
    kind_value,
)
from app.services.kopia.paths import PathTraversalError, ServicePathResolver

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 7


def _visibility_value(service: Any) -> str:
    visibility = getattr(service, "visibility", None)
    if hasattr(visibility, "value"):
        visibility = visibility.value
    return str(visibility or "public")


def _backup_config(service: Any) -> Any:
    config = getattr(service, "backup_config", None)
    if config is None:
        config = getattr(service, "backup", None)
    return config


def _backup_enabled(service: Any) -> bool:
    config = _backup_config(service)
    if config is None:
        return False
    return bool(getattr(config, "enabled", False))


def _retention_days(service: Any) -> int:
    config = _backup_config(service)
    if config is None:
        return DEFAULT_RETENTION_DAYS
    value = getattr(config, "retention_days", None)
    if value is None:
        value = getattr(config, "retention", DEFAULT_RETENTION_DAYS)
    try:
        return int(value)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS


def _kind(outcome: KopiaOutcome[Any]) -> str:
    return kind_value(outcome.kind)


async def _db_lookup_service(db: Any, service_name: str) -> Any | None:
    stmt = select(Service).where(Service.name == service_name)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


def _resolve_runtime(
    manager: Any,
) -> tuple[KopiaConnectionConfig, Any, ServicePathResolver]:
    """Получить (config, gateway, resolver) без опоры на методы-атрибуты mock."""
    config = getattr(manager, "config", None)
    gateway = getattr(manager, "_gateway", None)
    resolver = getattr(manager, "_path_resolver", None)
    if (
        isinstance(config, KopiaConnectionConfig)
        and gateway is not None
        and isinstance(resolver, ServicePathResolver)
    ):
        return config, gateway, resolver

    dry_run_value = bool(getattr(manager, "dry_run", False))
    scripts_value = getattr(manager, "scripts_path", None)
    if not isinstance(scripts_value, (str, Path)) or not scripts_value:
        scripts_value = None
    config = KopiaConnectionConfig.from_settings(
        dry_run=dry_run_value, scripts_root=scripts_value
    )
    password = getattr(manager, "kopia_password", None)
    if isinstance(password, str) and password:
        config = replace(
            config,
            repository_password=password,
            server_password=config.server_password or password,
        )
    resolver = ServicePathResolver(config.services_root, config.core_root)
    gateway = KopiaCliGateway(config, path_resolver=resolver)
    return config, gateway, resolver


class KopiaBackupManager:
    """Совместимый менеджер бэкапов; вся Kopia-логика — в ``KopiaCliGateway``."""

    def __init__(
        self,
        db: AsyncSession,
        notifier: Any,
        dry_run: bool = False,
        subprocess_timeout: Optional[int] = None,
        *,
        config: KopiaConnectionConfig | None = None,
        gateway: Any | None = None,
        path_resolver: ServicePathResolver | None = None,
        settings: Any = None,
    ) -> None:
        self.db = db
        self.notifier = notifier
        if config is None:
            timeouts: KopiaTimeouts | None = None
            if subprocess_timeout is not None:
                base = KopiaTimeouts()
                timeouts = KopiaTimeouts(
                    create_s=float(subprocess_timeout),
                    restore_s=float(subprocess_timeout),
                    delete_s=base.delete_s,
                    retention_s=base.retention_s,
                    lock_timeout_s=base.lock_timeout_s,
                )
            config = KopiaConnectionConfig.from_settings(
                settings, dry_run=dry_run, timeouts=timeouts
            )
        elif dry_run:
            config = config.with_dry_run(True)
        self.config = config
        self.dry_run = bool(config.dry_run)
        self.subprocess_timeout = subprocess_timeout
        self._auto_gateway = gateway is None
        self._path_resolver = path_resolver or ServicePathResolver(
            config.services_root, config.core_root
        )
        if gateway is not None:
            self._gateway = gateway
            gateway_resolver = getattr(gateway, "path_resolver", None)
            if path_resolver is None and gateway_resolver is not None:
                self._path_resolver = gateway_resolver
        else:
            self._gateway = KopiaCliGateway(
                config, path_resolver=self._path_resolver
            )
        if not self.config.repository_password and not self.dry_run:
            logger.warning(
                "KOPIA_REPOSITORY_PASSWORD is not configured; real backup "
                "operations will return not_configured"
            )

    # ── совместимые свойства (для legacy-кода/тестов) ───────────────────

    @property
    def scripts_path(self) -> Path:
        """Корень скриптов из текущего ``KopiaConnectionConfig``."""
        return self.config.scripts_root

    @scripts_path.setter
    def scripts_path(self, value: Path | str) -> None:
        self.config = replace(self.config, scripts_root=Path(value))
        if self._auto_gateway:
            self._gateway = KopiaCliGateway(
                self.config, path_resolver=self._path_resolver
            )

    @property
    def kopia_password(self) -> str:
        """Пароль репозитория из конфига (без чтения env)."""
        return self.config.repository_password

    @kopia_password.setter
    def kopia_password(self, value: str) -> None:
        password = value or ""
        self.config = replace(
            self.config,
            repository_password=password,
            server_password=self.config.server_password or password,
        )
        if self._auto_gateway:
            self._gateway = KopiaCliGateway(
                self.config, path_resolver=self._path_resolver
            )

    # ── runtime (fallback для legacy-моков) ─────────────────────────────

    def _runtime(self) -> tuple[KopiaConnectionConfig, Any, ServicePathResolver]:
        config = getattr(self, "config", None)
        gateway = getattr(self, "_gateway", None)
        resolver = getattr(self, "_path_resolver", None)
        if (
            isinstance(config, KopiaConnectionConfig)
            and gateway is not None
            and isinstance(resolver, ServicePathResolver)
        ):
            return config, gateway, resolver

        dry_run_value = bool(getattr(self, "dry_run", False))
        scripts_value = getattr(self, "scripts_path", None)
        if not isinstance(scripts_value, (str, Path)) or not scripts_value:
            scripts_value = None
        config = KopiaConnectionConfig.from_settings(
            dry_run=dry_run_value, scripts_root=scripts_value
        )
        password = getattr(self, "kopia_password", None)
        if isinstance(password, str) and password:
            config = replace(
                config,
                repository_password=password,
                server_password=config.server_password or password,
            )
        resolver = ServicePathResolver(config.services_root, config.core_root)
        gateway = KopiaCliGateway(config, path_resolver=resolver)
        return config, gateway, resolver

    # ── DB helpers ──────────────────────────────────────────────────────

    async def _lookup_service(self, service_name: str) -> Service | None:
        return await _db_lookup_service(self.db, service_name)

    async def _notify_failure(self, service_name: str, reason: str) -> None:
        if self.notifier is None:
            return
        try:
            if hasattr(self.notifier, "send_backup_failed"):
                await self.notifier.send_backup_failed(service_name, reason)
            else:
                await self.notifier.send(
                    f"❌ Backup failed for {service_name}\nError: {reason}"
                )
        except Exception:  # noqa: BLE001 — уведомление best-effort
            logger.debug("Failed to send backup failure notification", exc_info=True)

    # ── parsing helpers (совместимость; строгий парсер — в gateway) ─────

    @staticmethod
    def _parse_manifest_id(output: str) -> str | None:
        """Делегировать строгий парсинг manifest ID из gateway (без фиктивного ID)."""
        return parse_manifest_id(output)

    @staticmethod
    def _parse_snapshot_size(output: str) -> int:
        """Размер снапшота из stdout, если он присутствует (иначе 0)."""
        import re

        match = re.search(r"Snapshot size: (\d+) bytes", output or "")
        return int(match.group(1)) if match else 0

    # ── create ──────────────────────────────────────────────────────────

    async def run_backup(self, service_name: str) -> BackupRecord:
        """Создать снапшот сервиса через ``KopiaGateway`` и сохранить запись."""
        service = await _db_lookup_service(self.db, service_name)
        if not service:
            raise ValueError(f"Service '{service_name}' not found")
        if not _backup_enabled(service):
            raise ValueError(f"Backup disabled for service '{service_name}'")

        logger.info("Starting backup for service '%s'", service_name)
        _config, gateway, resolver = _resolve_runtime(self)

        source_outcome = resolver.resolve_source(service)
        if not source_outcome.is_ok or source_outcome.value is None:
            reason = source_outcome.reason or "Source directory invalid"
            logger.error("Backup source invalid for '%s': %s", service_name, reason)
            raise ValueError(reason)

        outcome = await gateway.create_snapshot(
            service_name, source_outcome.value, None
        )
        if not outcome.is_ok:
            reason = outcome.reason or "Backup script failed"
            logger.error("Backup failed for '%s': %s", service_name, reason)
            await self._notify_failure(service_name, reason)
            raise RuntimeError(reason)

        info = outcome.value
        snapshot_id = getattr(info, "snapshot_id", None)
        if not isinstance(snapshot_id, str) or (
            not is_valid_snapshot_id(snapshot_id) and snapshot_id != "dry-run"
        ):
            reason = "Invalid or missing manifest ID in backup script output"
            logger.error("Backup failed for '%s': %s", service_name, reason)
            await self._notify_failure(service_name, reason)
            raise RuntimeError(reason)

        snapshot_size = getattr(info, "size_bytes", None) or 0
        created_at = getattr(info, "timestamp", None) or datetime.now(timezone.utc)

        backup_record = BackupRecord(
            service_name=service_name,
            snapshot_id=snapshot_id,
            status="created",
            created_at=created_at,
            size_bytes=snapshot_size,
            retention_days=_retention_days(service),
        )
        self.db.add(backup_record)
        await self.db.commit()
        await self.db.refresh(backup_record)

        if self.notifier is not None:
            try:
                if hasattr(self.notifier, "send_backup_completed"):
                    await self.notifier.send_backup_completed(
                        service_name, snapshot_id, snapshot_size
                    )
                else:
                    await self.notifier.send(
                        f"✅ Backup completed for {service_name}\n"
                        f"Manifest ID: {snapshot_id}\n"
                        f"Size: {snapshot_size} bytes"
                    )
            except Exception:  # noqa: BLE001
                logger.debug("Failed to send backup success notification", exc_info=True)
        return backup_record

    # ── retention (делегирование в gateway) ─────────────────────────────

    async def enforce_retention(
        self, service_name: str, retention_days: int
    ) -> KopiaOutcome[RetentionReport]:
        """Делегировать retention в ``KopiaGateway.apply_retention``.

        Возвращает типизированный исход gateway: ``ok`` с
        ``RetentionReport`` (удалённые/сохранённые/сбойные ID и cutoff) либо
        типизированную ошибку. Legacy policy-скрипт и его флаги из runtime
        удалены; уведомление — best-effort.
        """
        config, gateway, _resolver = _resolve_runtime(self)
        if config.dry_run:
            logger.info(
                "DRY RUN: would apply retention for %s (%s days)",
                service_name,
                retention_days,
            )
            outcome = await gateway.apply_retention(service_name, retention_days)
            if not outcome.is_ok:
                logger.info(
                    "DRY RUN retention not executed: %s", outcome.reason or outcome.kind
                )
            return outcome

        outcome = await gateway.apply_retention(service_name, retention_days)
        if not outcome.is_ok:
            reason = outcome.reason or "Retention failed"
            logger.error("Retention failed for '%s': %s", service_name, reason)
            if self.notifier is not None:
                try:
                    await self.notifier.send(
                        f"❌ Retention policy failed for {service_name}\n"
                        f"Error: {reason}"
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("Retention failure notify failed", exc_info=True)
            return outcome

        logger.info("Retention applied for %s", service_name)
        if self.notifier is not None:
            try:
                if hasattr(self.notifier, "send_retention_pruned"):
                    await self.notifier.send_retention_pruned(
                        service_name, retention_days
                    )
                else:
                    await self.notifier.send(
                        f"🧹 Retention policy applied for {service_name}\n"
                        f"Keep within: {retention_days} days"
                    )
            except Exception:  # noqa: BLE001
                logger.debug("Retention notify failed", exc_info=True)
        return outcome

    # ── dry-run ─────────────────────────────────────────────────────────

    async def dry_run_backup(self, service_name: str) -> Dict[str, Any]:
        """Предпросмотр бэкапа: команда строится тем же builder'ом, что и запуск."""
        logger.info("Dry-run backup for service '%s'", service_name)
        service = await _db_lookup_service(self.db, service_name)
        if not service:
            return {"error": f"Service '{service_name}' not found"}
        if not _backup_enabled(service):
            return {"error": f"Backup disabled for service '{service_name}'"}

        config, gateway, resolver = _resolve_runtime(self)
        source_outcome = resolver.resolve_source(service)
        if source_outcome.is_ok and source_outcome.value is not None:
            source_path = source_outcome.value
        else:
            try:
                source_path = resolver.resolve_service_dir(
                    service_name, _visibility_value(service)
                )
            except PathTraversalError as exc:
                return {"error": str(exc)}
            if source_outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL:
                return {"error": source_outcome.reason or "path_traversal"}

        file_count = 0
        if source_path.exists() and source_path.is_dir():
            file_count = sum(1 for p in source_path.rglob("*") if p.is_file())

        dry_method = getattr(gateway, "dry_run_snapshot", None)
        if callable(dry_method):
            outcome = await dry_method(service_name, source_path=source_path)
            if not outcome.is_ok or not isinstance(outcome.value, dict):
                return {"error": outcome.reason or "dry_run_failed"}
            preview = dict(outcome.value)
        else:  # pragma: no cover - защита для простых fake-gateway
            preview = {}
        return {
            "service_name": service_name,
            "backup_enabled": True,
            "file_count": file_count,
            "command": preview.get("command", ""),
            "argv": preview.get("argv", []),
            "kopia_repository": preview.get(
                "kopia_repository", config.repository or "not set"
            ),
            "dry_run": True,
        }

    # ── list (DB-проекция, совместимость) ───────────────────────────────

    async def list_snapshots(self, service_name: str) -> List[Dict[str, Any]]:
        """Список активных записей ``BackupRecord`` сервиса."""
        stmt = (
            select(BackupRecord)
            .where(
                BackupRecord.service_name == service_name,
                BackupRecord.status != "deleted",
            )
            .order_by(BackupRecord.created_at.desc())
        )
        result = await self.db.execute(stmt)
        records = result.scalars().all()
        return [
            {
                "snapshot_id": record.snapshot_id,
                "service_name": record.service_name,
                "status": record.status,
                "created_at": record.created_at,
                "size_bytes": record.size_bytes,
                "retention_days": record.retention_days,
            }
            for record in records
        ]

    # ── restore ─────────────────────────────────────────────────────────

    async def restore_snapshot(
        self,
        service_name: str,
        snapshot_id: str,
        target: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Восстановить снапшот через ``KopiaGateway``.

        ``BackupRecord`` — authoritative: сервис из записи должен совпадать с
        переданным ``service_name``, удалённая запись отклоняется без вызова
        gateway (H5, ADR-006 §6).
        """
        stmt = select(BackupRecord).where(BackupRecord.snapshot_id == snapshot_id)
        result = await self.db.execute(stmt)
        record = result.scalar_one_or_none()
        if not record:
            raise ValueError(f"Snapshot {snapshot_id} not found")
        record_service_name = getattr(record, "service_name", None)
        if record_service_name is not None and record_service_name != service_name:
            raise ValueError(
                f"Snapshot {snapshot_id} belongs to service "
                f"'{record_service_name}', not '{service_name}'"
            )
        if getattr(record, "status", None) == "deleted":
            raise ValueError(f"Snapshot {snapshot_id} is deleted")

        service = await _db_lookup_service(self.db, service_name)
        if not service:
            raise ValueError(f"Service '{service_name}' not found")
        if not _backup_enabled(service) and not force:
            raise ValueError(f"Backup disabled for service '{service_name}'")

        config, gateway, resolver = _resolve_runtime(self)
        target_outcome = resolver.resolve_restore_target(service, target)
        if not target_outcome.is_ok or target_outcome.value is None:
            if _kind(target_outcome) == KopiaOutcomeKind.PATH_TRAVERSAL.value:
                raise PathTraversalError(
                    target_outcome.reason
                    or f"target must be under {config.services_root}"
                )
            raise ValueError(target_outcome.reason or "Invalid restore target")
        target_path = target_outcome.value
        target_str = str(target_path)
        logger.info(
            "Restoring snapshot %s for service '%s' to %s",
            snapshot_id,
            service_name,
            target_str,
        )

        outcome = await gateway.restore_snapshot(
            snapshot_id,
            target_path,
            service=service_name,
            force=force,
        )
        if not outcome.is_ok:
            kind = _kind(outcome)
            reason = outcome.reason or "Restore failed"
            logger.error("Restore failed: %s", reason)
            if kind == KopiaOutcomeKind.PATH_TRAVERSAL.value:
                raise PathTraversalError(reason)
            if kind == KopiaOutcomeKind.SNAPSHOT_NOT_FOUND.value:
                raise ValueError(f"Snapshot {snapshot_id} not found")
            raise RuntimeError(f"Restore failed: {reason}")

        value = outcome.value
        restored_target = getattr(value, "target", None) or target_str
        response: Dict[str, Any] = {
            "success": True,
            "snapshot_id": snapshot_id,
            "target": restored_target,
            "output": "",
        }
        if config.dry_run:
            response["dry_run"] = True
            response["message"] = (
                f"Would restore snapshot {snapshot_id} to {restored_target}"
            )
        return response

    # ── delete ──────────────────────────────────────────────────────────

    async def delete_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        """Удалить снапшот через ``KopiaGateway`` и запись из БД."""
        stmt = select(BackupRecord).where(BackupRecord.snapshot_id == snapshot_id)
        result = await self.db.execute(stmt)
        record = result.scalar_one_or_none()
        if not record:
            raise ValueError(f"Snapshot {snapshot_id} not found")

        logger.info("Deleting snapshot %s", snapshot_id)
        config, gateway, _resolver = _resolve_runtime(self)
        outcome = await gateway.delete_snapshot(snapshot_id)
        if not outcome.is_ok and _kind(outcome) != KopiaOutcomeKind.SNAPSHOT_DELETED.value:
            reason = outcome.reason or "Delete failed"
            logger.error("Delete failed: %s", reason)
            if _kind(outcome) == KopiaOutcomeKind.SNAPSHOT_NOT_FOUND.value:
                raise ValueError(f"Snapshot {snapshot_id} not found")
            raise RuntimeError(f"Delete failed: {reason}")

        if config.dry_run:
            return {
                "success": True,
                "dry_run": True,
                "message": f"Would delete snapshot {snapshot_id}",
                "snapshot_id": snapshot_id,
            }

        delete_stmt = delete(BackupRecord).where(
            BackupRecord.snapshot_id == snapshot_id
        )
        await self.db.execute(delete_stmt)
        await self.db.commit()
        logger.info("Snapshot %s deleted", snapshot_id)
        return {
            "success": True,
            "snapshot_id": snapshot_id,
            "message": "Snapshot deleted",
        }


__all__ = ["KopiaBackupManager", "PathTraversalError"]
