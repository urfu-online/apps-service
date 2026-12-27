"""Единый builder окружения и argv для всех Kopia-операций (ADR-006 §§1,3).

Правила:
- секреты передаются только через переменные окружения
  (``KOPIA_SERVER_PASSWORD`` / ``KOPIA_REPOSITORY_PASSWORD``), никогда в argv;
- один и тот же набор ``KOPIA_*`` используют create/restore/delete/list;
- ``redact_text`` очищает stderr/сообщения от паролей перед логированием и
  возвратом наружу.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.services.kopia.connection import KopiaConnectionConfig

ENV_HOST = "KOPIA_HOST"
ENV_PORT = "KOPIA_PORT"
ENV_USER = "KOPIA_USER"
ENV_SERVER_PASSWORD = "KOPIA_SERVER_PASSWORD"
ENV_REPOSITORY_PASSWORD = "KOPIA_REPOSITORY_PASSWORD"
ENV_REPOSITORY = "KOPIA_REPOSITORY"
# Kopia CLI читает пароль из KOPIA_PASSWORD (а не KOPIA_REPOSITORY_PASSWORD);
# в server-режиме это пароль пользователя репозитория Kopia server.
ENV_PASSWORD = "KOPIA_PASSWORD"
ENV_CONFIG_PATH = "KOPIA_CONFIG_PATH"

REDACTED = "***"

CREATE = "create"
RESTORE = "restore"
DELETE = "delete"
LIST = "list"


def build_kopia_env(config: KopiaConnectionConfig) -> dict[str, str]:
    """Собрать единый env-контракт Kopia из ``KopiaConnectionConfig``.

    Возвращает только ``KOPIA_*``-переменные; остальное окружение процесса
    добавляет :class:`app.services.kopia.runner.SubprocessRunner` (с
    фильтрацией унаследованных ``KOPIA_*``, чтобы env не подменял config).

    Args:
        config: frozen-конфигурация подключения.

    Returns:
        Словарь ``KOPIA_HOST``, ``KOPIA_PORT``, ``KOPIA_USER``,
        ``KOPIA_SERVER_PASSWORD``, ``KOPIA_REPOSITORY_PASSWORD``,
        ``KOPIA_PASSWORD``, ``KOPIA_CONFIG_PATH`` (если задан) и
        ``KOPIA_REPOSITORY`` (если репозиторий задан).
    """
    server_password = config.server_password or config.repository_password
    env: dict[str, str] = {
        ENV_HOST: str(config.host),
        ENV_PORT: str(int(config.port)),
        ENV_USER: str(config.user),
        ENV_SERVER_PASSWORD: str(server_password),
        ENV_REPOSITORY_PASSWORD: str(config.repository_password),
        ENV_PASSWORD: str(server_password),
    }
    if config.repository:
        env[ENV_REPOSITORY] = str(config.repository)
    if config.config_path:
        env[ENV_CONFIG_PATH] = str(config.config_path)
    return env


def _normalize_tag(value: Any) -> str:
    """Привести тег к формату Kopia ``key:value``."""
    text = str(value).strip()
    if ":" in text:
        return text
    if "=" in text:
        key, raw = text.split("=", 1)
        return f"{key.strip()}:{raw.strip()}"
    return text


def _format_tags(tags: Any) -> str:
    if not tags:
        return ""
    if isinstance(tags, str):
        parts = [part for part in tags.split(",") if part.strip()]
        return ",".join(_normalize_tag(part) for part in parts)
    if isinstance(tags, Mapping):
        return ",".join(f"{key}:{value}" for key, value in tags.items())
    if isinstance(tags, Sequence):
        return ",".join(_normalize_tag(item) for item in tags)
    return _normalize_tag(tags)


def build_argv(
    operation: str,
    config: KopiaConnectionConfig,
    *,
    source: str | Path | None = None,
    service: str | None = None,
    tags: Any = None,
    snapshot_id: str | None = None,
    target: str | Path | None = None,
    no_db: bool | None = None,
    force: bool | None = None,
    host: str | None = None,
) -> list[str]:
    """Построить argv операции Kopia без секретов (контракт §4.2).

    Args:
        operation: ``create`` | ``restore`` | ``delete`` | ``list``.
        config: конфигурация (корень скриптов, host/port/user).
        source: каталог-источник для ``create``.
        service: имя сервиса (create/list).
        tags: теги снапшота для ``create`` (str/Mapping/Sequence).
        snapshot_id: manifest ID для ``restore``/``delete``.
        target: каталог восстановления для ``restore``.
        no_db: для ``restore`` — добавить ``--no-db``.
        force: для ``restore`` — если задан, инвертирует ``no_db``
            (``force=True`` → восстановить БД, без ``--no-db``).
        host: фильтр host для ``list`` (по умолчанию ``service``).

    Returns:
        Список аргументов для ``bash <script>`` или прямого ``kopia``.

    Raises:
        ValueError: неизвестная операция или не хватает обязательных параметров.
    """
    op = operation.strip().lower()
    if op == CREATE:
        if source is None or service is None:
            raise ValueError("create requires source and service")
        script = Path(config.scripts_root) / "kopia_backup.sh"
        argv = [
            "bash",
            str(script),
            "--source",
            str(source),
            "--service",
            str(service),
        ]
        tags_text = _format_tags(tags)
        if tags_text:
            argv.extend(["--tags", tags_text])
        return argv

    if op == RESTORE:
        if snapshot_id is None or target is None:
            raise ValueError("restore requires snapshot_id and target")
        script = Path(config.scripts_root) / "kopia_restore.sh"
        argv = [
            "bash",
            str(script),
            "--manifest",
            str(snapshot_id),
            "--target",
            str(target),
        ]
        skip_db = bool(no_db)
        if force is not None:
            skip_db = not bool(force)
        if skip_db:
            argv.append("--no-db")
        return argv

    if op == DELETE:
        if snapshot_id is None:
            raise ValueError("delete requires snapshot_id")
        # Подключение к Kopia server идёт через client config/KOPIA_PASSWORD
        # из env (флаги --address/--username для snapshot-команд Kopia CLI
        # не поддерживаются).
        return [
            "kopia",
            "snapshot",
            "delete",
            str(snapshot_id),
            "--delete",
        ]

    if op == LIST:
        # Kopia CLI не поддерживает --host/--address/--username у snapshot list:
        # получаем все снапшоты через общий client config, фильтрацию по
        # host/сервису выполняет gateway.
        del host, service
        return ["kopia", "snapshot", "list", "--all", "--json"]

    raise ValueError(f"Unsupported Kopia operation: {operation!r}")


def redact_text(
    text: str | None,
    config: KopiaConnectionConfig | None = None,
    *,
    secrets: Sequence[str] = (),
) -> str:
    """Убрать пароли из текста (stderr/сообщений) перед логированием/возвратом.

    Args:
        text: исходный текст (может быть ``None``).
        config: конфиг, из которого берутся пароли сервера/репозитория.
        secrets: дополнительные секреты для redaction.

    Returns:
        Текст с заменой секретов на ``***``; пустой секрет игнорируется.
    """
    if not text:
        return ""
    result = str(text)
    candidates: list[str] = [str(item) for item in secrets if item]
    if config is not None:
        candidates.extend(
            item
            for item in (config.server_password, config.repository_password)
            if item
        )
    # Длинные секреты заменяем первыми, чтобы не оставить часть пароля.
    for secret in sorted(set(candidates), key=len, reverse=True):
        if secret:
            result = result.replace(secret, REDACTED)
    return result


# Короткий алиас для redaction (совместимость с ожидаемым именем).
redact = redact_text


class KopiaEnvBuilder:
    """Объектная обёртка над :func:`build_kopia_env`/``build_argv``/redaction.

    Удобна для внедрения в gateway; хранит ``config`` и делегирует module-level
    функциям (единый источник правды).
    """

    def __init__(self, config: KopiaConnectionConfig) -> None:
        self.config = config

    def build_env(
        self, config: KopiaConnectionConfig | None = None
    ) -> dict[str, str]:
        """Собрать env для ``config`` (по умолчанию — собственный)."""
        return build_kopia_env(config or self.config)

    def build_argv(self, operation: str, args: Mapping[str, Any] | None = None, **kwargs: Any) -> list[str]:
        """Построить argv операции (``args``/kwargs передаются в builder)."""
        params: dict[str, Any] = dict(args or {})
        params.update(kwargs)
        return build_argv(operation, self.config, **params)

    def redact(
        self,
        text: str | None,
        *,
        secrets: Sequence[str] = (),
    ) -> str:
        """Очистить текст от секретов текущего конфига."""
        return redact_text(text, self.config, secrets=secrets)


__all__ = [
    "CREATE",
    "DELETE",
    "ENV_CONFIG_PATH",
    "ENV_HOST",
    "ENV_PASSWORD",
    "ENV_PORT",
    "ENV_REPOSITORY",
    "ENV_REPOSITORY_PASSWORD",
    "ENV_SERVER_PASSWORD",
    "ENV_USER",
    "LIST",
    "RESTORE",
    "KopiaEnvBuilder",
    "build_argv",
    "build_kopia_env",
    "redact",
    "redact_text",
]
