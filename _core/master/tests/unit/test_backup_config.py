"""
Тесты для конфигурации резервного копирования (BackupConfig).
"""
import os
import pytest
from unittest.mock import patch
from pydantic import ValidationError
from app.services.backup_models import BackupConfig


def test_backup_config_defaults():
    """Тест создания BackupConfig с enabled=False (дефолтные значения)."""
    config = BackupConfig(enabled=False)
    assert config.enabled is False
    assert config.schedule == "0 2 * * *"
    assert config.retention_days == 7
    assert config.paths == []
    assert config.databases == []
    assert config.storage_type == "filesystem"
    assert config.s3_endpoint is None
    assert config.s3_bucket is None
    # kopia_policy deprecated и отсутствует в модели (ADR-005 §4).
    assert "kopia_policy" not in config.model_dump()
    assert not hasattr(config, "kopia_policy")


def test_backup_config_custom_values():
    """Тест создания BackupConfig с пользовательскими значениями."""
    config = BackupConfig(
        enabled=True,
        schedule="*/5 * * * *",
        retention_days=30,
        paths=["/data", "/config"],
        databases=["postgresql://localhost/mydb"],
        storage_type="s3",
        s3_endpoint="https://s3.example.com",
        s3_bucket="my-backups",
    )
    assert config.enabled is True
    assert config.schedule == "*/5 * * * *"
    assert config.retention_days == 30
    assert config.paths == ["/data", "/config"]
    assert config.databases == ["postgresql://localhost/mydb"]
    assert config.storage_type == "s3"
    assert config.s3_endpoint == "https://s3.example.com"
    assert config.s3_bucket == "my-backups"
    assert "kopia_policy" not in config.model_dump()


def test_backup_config_invalid_cron():
    """Тест валидации некорректного cron-выражения."""
    with pytest.raises(ValueError, match="Invalid cron expression"):
        BackupConfig(schedule="invalid-cron")


def test_backup_config_valid_cron():
    """Тест валидации корректного cron-выражения."""
    config = BackupConfig(schedule="0 */6 * * *")
    assert config.schedule == "0 */6 * * *"


def test_backup_config_enabled_is_declarative_without_env_vars(
    monkeypatch, caplog
):
    """enabled=True без KOPIA env остаётся enabled (ADR-005 §1, ADR-006 §1).

    Модель не читает Kopia env: отсутствие конфига типизируется gateway как
    ``not_configured`` при реальной операции, а не отключает бэкап молча.
    """
    monkeypatch.delenv("KOPIA_REPOSITORY", raising=False)
    monkeypatch.delenv("KOPIA_REPOSITORY_PASSWORD", raising=False)

    with caplog.at_level("WARNING"):
        config = BackupConfig(enabled=True)

    assert config.enabled is True
    assert not any("KOPIA" in rec.message for rec in caplog.records)


def test_backup_config_enabled_with_env_vars(monkeypatch):
    """enabled=True остаётся enabled и при заданных KOPIA переменных."""
    monkeypatch.setenv("KOPIA_REPOSITORY", "/path/to/repo")
    monkeypatch.setenv("KOPIA_REPOSITORY_PASSWORD", "secret")

    config = BackupConfig(enabled=True)
    assert config.enabled is True


def test_backup_config_disabled_default_without_env_vars(monkeypatch):
    """Дефолт enabled=False не зависит от переменных окружения."""
    monkeypatch.delenv("KOPIA_REPOSITORY", raising=False)
    monkeypatch.delenv("KOPIA_REPOSITORY_PASSWORD", raising=False)

    config = BackupConfig()
    assert config.enabled is False


def test_backup_config_storage_type_validation():
    """Тест валидации storage_type."""
    # Допустимые значения
    config1 = BackupConfig(storage_type="filesystem")
    assert config1.storage_type == "filesystem"

    config2 = BackupConfig(
        storage_type="s3",
        s3_endpoint="https://example.com",
        s3_bucket="bucket",
    )
    assert config2.storage_type == "s3"
    
    # Недопустимое значение
    with pytest.raises(ValueError, match="storage_type must be one of"):
        BackupConfig(storage_type="invalid")


def test_backup_config_s3_fields_required():
    """Тест, что s3_endpoint и s3_bucket обязательны при storage_type='s3'."""
    with pytest.raises(ValueError, match="s3_endpoint is required"):
        BackupConfig(storage_type="s3", s3_bucket="bucket")
    
    with pytest.raises(ValueError, match="s3_bucket is required"):
        BackupConfig(storage_type="s3", s3_endpoint="https://example.com")
    
    # Оба поля присутствуют - OK
    config = BackupConfig(
        storage_type="s3",
        s3_endpoint="https://example.com",
        s3_bucket="bucket"
    )
    assert config.s3_endpoint == "https://example.com"
    assert config.s3_bucket == "bucket"


def test_backup_config_s3_fields_ignored_for_filesystem():
    """Тест, что s3_endpoint и s3_bucket игнорируются при storage_type='filesystem'."""
    config = BackupConfig(
        storage_type="filesystem",
        s3_endpoint="https://example.com",
        s3_bucket="bucket"
    )
    # Поля сохраняются, но не валидируются как обязательные
    assert config.s3_endpoint == "https://example.com"
    assert config.s3_bucket == "bucket"


def test_backup_config_extra_fields_ignored():
    """Лишние ключи в секции backup игнорируются (манифест не падает)."""
    config = BackupConfig(unknown_field="value")
    assert "unknown_field" not in config.model_dump()


def test_backup_config_kopia_policy_deprecated_and_ignored(caplog):
    """kopia_policy принимается без ошибки, игнорируется и логирует warning."""
    with caplog.at_level("WARNING"):
        config = BackupConfig(kopia_policy={"keep-daily": 3})

    assert config.retention_days == 7
    assert "kopia_policy" not in config.model_dump()
    assert not hasattr(config, "kopia_policy")
    assert any(
        rec.message == "backup.kopia_policy is deprecated and ignored"
        for rec in caplog.records
    )


def test_backup_config_legacy_retention_key_migrated_with_warning(caplog):
    """Legacy-ключ retention принимается с warning и маппится в retention_days."""
    with caplog.at_level("WARNING"):
        config = BackupConfig(retention=30)

    assert config.retention_days == 30
    assert "retention" not in config.model_dump()
    assert any("retention" in rec.message for rec in caplog.records)


def test_backup_config_retention_days_takes_precedence_over_legacy(caplog):
    """При наличии обоих ключей канонический retention_days приоритетнее."""
    with caplog.at_level("WARNING"):
        config = BackupConfig(retention=30, retention_days=14, kopia_policy={})

    assert config.retention_days == 14
    assert any(
        rec.message == "backup.kopia_policy is deprecated and ignored"
        for rec in caplog.records
    )


def test_backup_config_retention_days_range():
    """Тест валидации диапазона retention_days."""
    # Нижняя граница
    config = BackupConfig(retention_days=1)
    assert config.retention_days == 1
    
    # Верхняя граница
    config = BackupConfig(retention_days=3650)
    assert config.retention_days == 3650
    
    # Ниже границы
    with pytest.raises(ValidationError, match="Input should be greater than or equal to 1"):
        BackupConfig(retention_days=0)
    
    # Выше границы
    with pytest.raises(ValidationError, match="Input should be less than or equal to 3650"):
        BackupConfig(retention_days=3651)