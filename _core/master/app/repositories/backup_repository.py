"""Репозиторий ``BackupRecord`` (T1.5, ADR-004/ADR-006).

``BackupRepository`` — authoritative доступ к операционной истории бэкапов.
Репозиторий **не хранит** общий ``AsyncSession`` процесса: каждая операция
открывает короткоживущую сессию через переданную ``session_factory``
(например, ``AsyncSessionLocal``) и закрывает её по завершении.

Статусы записи (``BackupRecord.status``): ``created``, ``uploaded``,
``failed``, ``deleted``. Удаление — soft-delete: строка сохраняется для
аудита, а ``list_for_service`` по умолчанию исключает ``deleted``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from sqlalchemy import select

from app.models.backup import BackupRecord

logger = logging.getLogger(__name__)


class BackupRepository:
    """Короткоживущие операции чтения/записи над таблицей ``backup_records``.

    Parameters
    ----------
    session_factory:
        Вызываемый объект без аргументов, возвращающий новый ``AsyncSession``
        (``async_sessionmaker``); используется как async-контекст-менеджер.
        Общий ``AsyncSession`` процесса не принимается и не хранится.
    """

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        if session_factory is None or not callable(session_factory):
            raise ValueError("BackupRepository requires a callable session_factory")
        self._session_factory = session_factory

    async def get_by_snapshot(self, snapshot_id: str) -> BackupRecord | None:
        """Вернуть authoritative ``BackupRecord`` по ``snapshot_id`` или ``None``."""
        try:
            async with self._session_factory() as session:
                stmt = select(BackupRecord).where(
                    BackupRecord.snapshot_id == snapshot_id
                )
                result = await session.execute(stmt)
                return result.scalar_one_or_none()
        except Exception:
            logger.error(
                "BackupRepository.get_by_snapshot failed for %s",
                snapshot_id,
                exc_info=True,
            )
            raise

    async def insert(self, record: BackupRecord) -> BackupRecord:
        """Вставить новую запись ``BackupRecord`` в отдельной сессии."""
        try:
            async with self._session_factory() as session:
                session.add(record)
                try:
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
                await session.refresh(record)
                return record
        except Exception:
            logger.error(
                "BackupRepository.insert failed for %s",
                getattr(record, "snapshot_id", "<unknown>"),
                exc_info=True,
            )
            raise

    async def mark_deleted(self, snapshot_id: str) -> None:
        """Перевести запись в ``status="deleted"`` (soft-delete, строка остаётся)."""
        try:
            async with self._session_factory() as session:
                stmt = select(BackupRecord).where(
                    BackupRecord.snapshot_id == snapshot_id
                )
                result = await session.execute(stmt)
                record = result.scalar_one_or_none()
                if record is None:
                    logger.warning(
                        "BackupRepository.mark_deleted: record not found for %s",
                        snapshot_id,
                    )
                    return
                record.status = "deleted"
                try:
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
        except Exception:
            logger.error(
                "BackupRepository.mark_deleted failed for %s",
                snapshot_id,
                exc_info=True,
            )
            raise

    async def list_for_service(
        self,
        service_name: str,
        include_deleted: bool = False,
    ) -> list[BackupRecord]:
        """Список записей сервиса (по умолчанию без ``deleted``), новые первыми."""
        try:
            async with self._session_factory() as session:
                stmt = select(BackupRecord).where(
                    BackupRecord.service_name == service_name
                )
                if not include_deleted:
                    stmt = stmt.where(BackupRecord.status != "deleted")
                stmt = stmt.order_by(BackupRecord.created_at.desc())
                result = await session.execute(stmt)
                return list(result.scalars().all())
        except Exception:
            logger.error(
                "BackupRepository.list_for_service failed for %s",
                service_name,
                exc_info=True,
            )
            raise


__all__ = ["BackupRepository"]
