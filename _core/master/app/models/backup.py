from sqlalchemy import Column, Integer, String, DateTime, Boolean, ForeignKey, Text, BigInteger
from sqlalchemy.orm import relationship
from datetime import datetime

from app.models.base import BaseModel


class Backup(BaseModel):
    """Модель бэкапа (legacy, использовался для Restic)"""
    __tablename__ = "backups"

    service_id = Column(Integer, ForeignKey("services.id"), nullable=False)
    name = Column(String(255), unique=True, index=True, nullable=False)  # Имя бэкапа
    timestamp = Column(DateTime, default=datetime.utcnow())  # Время создания
    size = Column(Integer, nullable=True)  # Размер в байтах
    status = Column(String(50), default="created")  # Статус бэкапа
    reason = Column(String(100), default="manual")  # Причина создания (manual, scheduled, auto)
    path = Column(String(500), nullable=True)  # Путь к бэкапу
    metadata_json = Column(Text, nullable=True)  # Метаданные в формате JSON

    # Связи
    service = relationship("Service", backref="backups")

    def __repr__(self):
        return f"<Backup(service_id={self.service_id}, name='{self.name}', status='{self.status}')>"


class BackupSchedule(BaseModel):
    """Расписание бэкапов (legacy)"""
    __tablename__ = "backup_schedules"

    service_id = Column(Integer, ForeignKey("services.id"), nullable=False)
    cron_expression = Column(String(100), nullable=False)  # CRON выражение
    enabled = Column(Boolean, default=True)  # Активность расписания
    retention_days = Column(Integer, default=7)  # Время хранения в днях

    # Связи
    service = relationship("Service", backref="backup_schedules")

    def __repr__(self):
        return f"<BackupSchedule(service_id={self.service_id}, cron='{self.cron_expression}')>"


class RestoreJob(BaseModel):
    """Задание на восстановление (legacy)"""
    __tablename__ = "restore_jobs"

    backup_id = Column(Integer, ForeignKey("backups.id"), nullable=False)
    service_id = Column(Integer, ForeignKey("services.id"), nullable=False)
    status = Column(String(50), default="pending")  # Статус восстановления
    started_at = Column(DateTime, default=datetime.utcnow())
    finished_at = Column(DateTime, nullable=True)
    logs = Column(Text, nullable=True)  # Логи восстановления
    success = Column(Boolean, default=False)  # Успешность восстановления

    # Связи
    backup = relationship("Backup", backref="restore_jobs")
    service = relationship("Service", backref="restore_jobs")

    def __repr__(self):
        return f"<RestoreJob(backup_id={self.backup_id}, status='{self.status}')>"


class BackupRecord(BaseModel):
    """Authoritative запись о резервной копии Kopia (T1.5, ADR-005/ADR-006).

    Статусы (закрытый набор): ``created``, ``uploaded``, ``failed``,
    ``deleted``. ``deleted`` — soft-delete: строка не удаляется, история
    сохраняется для аудита, а ``list``/``list_snapshots`` её фильтруют.
    ``created_at``/``size_bytes``/``retention_days`` — операционная история;
    restore/delete работают только по authoritative записи (``snapshot_id``).
    """
    __tablename__ = "backup_records"

    service_name = Column(String(255), nullable=False, index=True)  # Имя сервиса
    snapshot_id = Column(String(255), unique=True, nullable=False)  # ID манифеста Kopia
    # Статус: created, uploaded, failed, deleted (deleted — soft-delete, строка остаётся)
    status = Column(String(50), default="created")
    created_at = Column(DateTime, default=datetime.utcnow())  # Время создания записи
    size_bytes = Column(BigInteger, nullable=True)  # Размер в байтах
    retention_days = Column(Integer, default=7)  # Дней хранения

    def __repr__(self):
        return f"<BackupRecord(service_name='{self.service_name}', snapshot_id='{self.snapshot_id}', status='{self.status}')>"