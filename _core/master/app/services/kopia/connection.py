"""Конфигурация подключения Kopia (ADR-006 §1, §7.1 спеки, T2.2).

``KopiaConnectionConfig`` — frozen-снимок настроек, который строится один раз
в composition root из ``app.config.Settings``. Ни один Kopia-метод/адаптер не
читает переменные окружения в обход конфига: все операции получают одинаковые
``KOPIA_*``-переменные из :func:`app.services.kopia.env_builder.build_kopia_env`.

Отсутствие ``repository_password`` не роняет Master на старте: реальная
операция вернёт типизированный ``not_configured``. В режиме ``dry_run``
пустой пароль допустим (команда только строится, Kopia не запускается).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.core.paths import resolve_service_roots

DEFAULT_KOPIA_HOST = "kopia"
DEFAULT_KOPIA_PORT = 51515
DEFAULT_KOPIA_USER = "admin"


@dataclass(frozen=True)
class KopiaTimeouts:
    """Таймауты операций Kopia (секунды), §7.1 спеки."""

    create_s: float = 1800.0
    restore_s: float = 1800.0
    delete_s: float = 300.0
    retention_s: float = 300.0
    lock_timeout_s: float = 5.0

    def __post_init__(self) -> None:
        for name in (
            "create_s",
            "restore_s",
            "delete_s",
            "retention_s",
            "lock_timeout_s",
        ):
            value = getattr(self, name)
            if value is None or float(value) < 0:
                raise ValueError(f"{name} must be non-negative, got {value!r}")


def _default_scripts_root() -> Path:
    """Найти корень ``backup/scripts`` в контейнере или репозитории.

    Раскладка файла: ``app/services/kopia/connection.py``.
    - контейнер: ``/app/app/services/kopia/connection.py`` →
      ``parents[3]/_core/backup/scripts`` = ``/app/_core/backup/scripts``;
    - репозиторий: ``_core/master/app/services/kopia/connection.py`` →
      ``parents[4]/backup/scripts`` = ``_core/backup/scripts``.
    """
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "_core" / "backup" / "scripts",
        here.parents[4] / "backup" / "scripts",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def _parse_server_url(server_url: str | None) -> tuple[str | None, int | None]:
    """Извлечь host/port из ``KOPIA_SERVER_URL`` (legacy/fallback источник)."""
    if not server_url or not str(server_url).strip():
        return None, None
    raw = str(server_url).strip()
    if "://" not in raw:
        raw = f"//{raw}"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None, None
    try:
        host = parsed.hostname
    except ValueError:
        host = None
    try:
        port = parsed.port
    except ValueError:
        port = None
    return (host or None), (int(port) if port is not None else None)


def _as_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _as_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


@dataclass(frozen=True)
class KopiaConnectionConfig:
    """Frozen-конфигурация подключения и путей Kopia (ADR-006 §1).

    Attributes:
        host: адрес Kopia-сервера (``KOPIA_HOST`` → host из
            ``KOPIA_SERVER_URL`` → ``kopia``).
        port: порт Kopia-сервера (``KOPIA_PORT`` → port из
            ``KOPIA_SERVER_URL`` → ``51515``).
        user: пользователь Kopia-сервера (``KOPIA_USER``, дефолт ``admin``).
        server_password: пароль Kopia-сервера; при пустом значении —
            fallback на ``repository_password`` (режим entrypoint Kopia).
            Не включается в ``repr`` (секрет).
        repository_password: пароль репозитория (обязателен для реальных
            операций; при ``dry_run`` допускается пустой). Не включается в
            ``repr`` (секрет).
        repository: путь/URL репозитория для info/диагностики (необязателен).
        config_path: путь к готовому Kopia client config (``repository.config``)
            для подключения CLI к Kopia server; ``None`` — CLI использует
            свой default/локальный config.
        scripts_root: корень bash-скриптов ``kopia_backup.sh`` /
            ``kopia_restore.sh``.
        services_root: корень каталогов сервисов (``SERVICES_PATH``).
        core_root: корень ``_core`` для core-сервисов.
        dry_run: режим предпросмотра без запуска Kopia.
        timeouts: per-operation таймауты.
    """

    host: str = DEFAULT_KOPIA_HOST
    port: int = DEFAULT_KOPIA_PORT
    user: str = DEFAULT_KOPIA_USER
    server_password: str = field(default="", repr=False)
    repository_password: str = field(default="", repr=False)
    repository: str | None = None
    config_path: Path | None = None
    scripts_root: Path = field(default_factory=_default_scripts_root)
    services_root: Path = field(default_factory=lambda: Path.cwd() / "services")
    core_root: Path = field(default_factory=lambda: Path.cwd() / "_core")
    dry_run: bool = False
    timeouts: KopiaTimeouts = field(default_factory=KopiaTimeouts)

    def __post_init__(self) -> None:
        # Path-поля нормализуем к Path (dataclass не валидирует типы).
        object.__setattr__(self, "scripts_root", Path(self.scripts_root))
        object.__setattr__(self, "services_root", Path(self.services_root))
        object.__setattr__(self, "core_root", Path(self.core_root))

        if not self.host:
            object.__setattr__(self, "host", DEFAULT_KOPIA_HOST)
        if not self.user:
            object.__setattr__(self, "user", DEFAULT_KOPIA_USER)
        if not self.server_password and self.repository_password:
            # Fallback пароля сервера на пароль репозитория (entrypoint Kopia).
            object.__setattr__(self, "server_password", self.repository_password)
        if self.repository == "":
            object.__setattr__(self, "repository", None)
        if self.config_path in (None, ""):
            object.__setattr__(self, "config_path", None)
        else:
            object.__setattr__(self, "config_path", Path(self.config_path))
        port = int(self.port)
        if not 1 <= port <= 65535:
            raise ValueError(f"Kopia port must be in 1..65535, got {port}")
        object.__setattr__(self, "port", port)
        if not isinstance(self.timeouts, KopiaTimeouts):
            object.__setattr__(self, "timeouts", KopiaTimeouts())

    @property
    def is_configured(self) -> bool:
        """Достаточна ли конфигурация для операции.

        ``dry_run`` допускает пустой пароль: команда только строится.
        """
        return bool(self.dry_run or self.repository_password)

    @property
    def server_url(self) -> str:
        """HTTP URL Kopia-сервера, собранный из host/port."""
        return f"http://{self.host}:{self.port}"

    def missing_config_reason(self) -> str | None:
        """Причина ``not_configured`` или ``None``, если конфиг готов."""
        if self.is_configured:
            return None
        return "KOPIA_REPOSITORY_PASSWORD is not set"

    def with_dry_run(self, dry_run: bool) -> "KopiaConnectionConfig":
        """Вернуть копию конфига с другим значением ``dry_run``."""
        return replace(self, dry_run=bool(dry_run))

    @classmethod
    def from_settings(
        cls,
        settings: Any = None,
        *,
        dry_run: bool | None = None,
        scripts_root: Path | str | None = None,
        services_root: Path | str | None = None,
        core_root: Path | str | None = None,
        timeouts: KopiaTimeouts | None = None,
    ) -> "KopiaConnectionConfig":
        """Построить конфиг из ``Settings``/окружения (приоритеты §7.1).

        Порядок источников host/port: явный ``KOPIA_HOST``/``KOPIA_PORT`` →
        host/port из ``KOPIA_SERVER_URL`` → ``kopia``/``51515``.
        ``KOPIA_SERVER_PASSWORD`` при пустом значении берётся из
        ``KOPIA_REPOSITORY_PASSWORD``.

        Args:
            settings: объект настроек (по умолчанию ``app.config.settings``).
            dry_run: переопределить флаг dry-run (иначе из настроек).
            scripts_root: явный корень скриптов.
            services_root: явный корень сервисов.
            core_root: явный корень ``_core``.
            timeouts: явные таймауты (иначе из ``KOPIA_TIMEOUT_*``).

        Returns:
            Frozen ``KopiaConnectionConfig``; отсутствие пароля не является
            ошибкой конструктора (типизируется на операции).
        """
        if settings is None:
            from app.config import settings as app_settings

            settings = app_settings

        repo_password = _as_str(
            getattr(settings, "KOPIA_REPOSITORY_PASSWORD", ""), ""
        )
        server_password = _as_str(
            getattr(settings, "KOPIA_SERVER_PASSWORD", ""), ""
        )
        if not server_password:
            server_password = repo_password

        server_url = _as_optional_str(getattr(settings, "KOPIA_SERVER_URL", None))
        url_host, url_port = _parse_server_url(server_url)

        explicit_host = _as_optional_str(getattr(settings, "KOPIA_HOST", None))
        host = explicit_host or url_host or DEFAULT_KOPIA_HOST

        raw_port = getattr(settings, "KOPIA_PORT", None)
        explicit_port: int | None = None
        if raw_port not in (None, ""):
            try:
                explicit_port = int(raw_port)
            except (TypeError, ValueError):
                explicit_port = None
            if explicit_port is not None and not 1 <= explicit_port <= 65535:
                explicit_port = None
        port = explicit_port if explicit_port is not None else (
            url_port if url_port is not None else DEFAULT_KOPIA_PORT
        )

        user = _as_optional_str(getattr(settings, "KOPIA_USER", None)) or DEFAULT_KOPIA_USER
        repository = _as_optional_str(getattr(settings, "KOPIA_REPOSITORY", None))
        raw_config_path = getattr(settings, "KOPIA_CONFIG_PATH", None)
        config_path = (
            Path(str(raw_config_path))
            if raw_config_path not in (None, "")
            else None
        )

        # Единый резолвер путей (B4): core_root = sibling `_core` рядом с
        # services/ (или явный CORE_PATH); совпадает с discovery/catalog/resolver.
        services_path, core_path = resolve_service_roots(
            services_root,
            core_root,
            settings=settings,
        )

        if scripts_root is None:
            raw_scripts = getattr(settings, "KOPIA_SCRIPTS_PATH", None)
            scripts_path = (
                Path(raw_scripts) if raw_scripts else _default_scripts_root()
            )
        else:
            scripts_path = Path(scripts_root)

        if timeouts is None:
            timeouts = KopiaTimeouts(
                create_s=_as_float(
                    getattr(settings, "KOPIA_TIMEOUT_CREATE_S", None), 1800.0
                ),
                restore_s=_as_float(
                    getattr(settings, "KOPIA_TIMEOUT_RESTORE_S", None), 1800.0
                ),
                delete_s=_as_float(
                    getattr(settings, "KOPIA_TIMEOUT_DELETE_S", None), 300.0
                ),
                retention_s=_as_float(
                    getattr(settings, "KOPIA_TIMEOUT_RETENTION_S", None), 300.0
                ),
                lock_timeout_s=_as_float(
                    getattr(settings, "KOPIA_LOCK_TIMEOUT_S", None), 5.0
                ),
            )

        if dry_run is None:
            raw_dry_run = getattr(settings, "DRY_RUN_BACKUP", False)
            dry_run = bool(raw_dry_run)

        return cls(
            host=host,
            port=port,
            user=user,
            server_password=server_password,
            repository_password=repo_password,
            repository=repository,
            config_path=config_path,
            scripts_root=scripts_path,
            services_root=services_path,
            core_root=core_path,
            dry_run=bool(dry_run),
            timeouts=timeouts,
        )


__all__ = [
    "DEFAULT_KOPIA_HOST",
    "DEFAULT_KOPIA_PORT",
    "DEFAULT_KOPIA_USER",
    "KopiaConnectionConfig",
    "KopiaTimeouts",
]
