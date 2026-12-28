"""
Модели конфигурации резервного копирования для Kopia.

``retention_days`` (``1..3650``) — единственная семантика хранения
(ADR-005 §4): снапшоты старше ``now_utc - retention_days`` удаляются, минимум
один самый свежий сохраняется.

``kopia_policy`` — deprecated и игнорируется: поле принимается без ошибки
(совместимость существующих ``service.yml``) с warning
``backup.kopia_policy is deprecated and ignored`` и в модели отсутствует.
Legacy-ключ ``retention`` (переименование в ``retention_days``) также
принимается с warning.

``enabled`` — декларативное значение из FS-манифеста (ADR-005 §1): модель не
читает переменные окружения Kopia. Отсутствие Kopia-конфига обнаруживается
только в ``KopiaConnectionConfig``/gateway и возвращается типизированным
``not_configured`` при операции (ADR-006 §1).
"""
import logging
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator, model_validator, ConfigDict
import croniter
import datetime

logger = logging.getLogger(__name__)


class BackupConfig(BaseModel):
    """Конфигурация резервного копирования для сервиса."""
    
    enabled: bool = False
    schedule: str = "0 2 * * *"  # cron-выражение
    # Единственная семантика retention (ADR-005 §4); маппится в backup_configs.retention.
    retention_days: int = Field(default=7, ge=1, le=3650)
    paths: List[str] = []
    databases: List[str] = []
    storage_type: str = "filesystem"
    s3_endpoint: Optional[str] = None
    s3_bucket: Optional[str] = None
    
    model_config = ConfigDict(
        # Лишние ключи в секции backup НЕ должны ронять весь манифест:
        # исключение здесь отбрасывало сервис целиком из discovery, и он
        # пропадал из Caddy-маршрутов (инцидент: «сервисы упали на проде»).
        extra="ignore",
        json_schema_extra={
            "example": {
                "enabled": True,
                "schedule": "0 2 * * *",
                "retention_days": 30,
                "paths": ["/data", "/config"],
                "databases": ["postgresql://localhost/mydb"],
                "storage_type": "filesystem",
                "s3_endpoint": None,
                "s3_bucket": None,
            }
        }
    )

    @model_validator(mode="before")
    @classmethod
    def _handle_deprecated_keys(cls, data):
        """Deprecated-ключи: ``kopia_policy`` игнорируется, ``retention`` → ``retention_days``."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if "retention" in data:
            logger.warning(
                "backup.retention is deprecated; use backup.retention_days instead"
            )
            if "retention_days" not in data:
                data["retention_days"] = data["retention"]
            data.pop("retention", None)
        if "kopia_policy" in data:
            logger.warning("backup.kopia_policy is deprecated and ignored")
            data.pop("kopia_policy", None)
        return data
    
    @field_validator("schedule")
    @classmethod
    def validate_cron(cls, v: str) -> str:
        """Проверяет, что schedule является валидным cron-выражением."""
        try:
            croniter.croniter(v, datetime.datetime.now())
        except (croniter.CroniterBadCronError, croniter.CroniterBadDateError) as e:
            raise ValueError(f"Invalid cron expression '{v}': {e}")
        return v
    
    @field_validator("storage_type")
    @classmethod
    def validate_storage_type(cls, v: str) -> str:
        """Проверяет допустимые типы хранилища."""
        allowed = {"filesystem", "s3"}
        if v not in allowed:
            raise ValueError(f"storage_type must be one of {allowed}")
        return v
    
    @model_validator(mode="after")
    def validate_s3_fields(self) -> "BackupConfig":
        """Если storage_type == 's3', проверяет наличие s3_endpoint и s3_bucket."""
        if self.storage_type == "s3":
            if self.s3_endpoint is None:
                raise ValueError("s3_endpoint is required when storage_type is 's3'")
            if self.s3_bucket is None:
                raise ValueError("s3_bucket is required when storage_type is 's3'")
        return self