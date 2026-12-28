from pydantic_settings import BaseSettings, SettingsConfigDict, NoDecode
from pydantic import AnyHttpUrl, field_validator, Field
from typing import Annotated, List, Literal, Optional
from pathlib import Path
import json

ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent


class Settings(BaseSettings):
    # Основные настройки
    PROJECT_NAME: str = Field("Platform Master Service", description="Название сервиса")
    PROJECT_VERSION: str = Field("1.0.0", description="Версия сервиса")
    DEBUG: bool = Field(False, description="Режим отладки")
    ENV: Literal["dev", "staging", "production"] = Field(
        "dev", description="Окружение: dev, staging или production"
    )

    # Пути
    SERVICES_PATH: Path = Field(
        ROOT_DIR / "services", description="Путь к каталогу сервисов"
    )
    CORE_PATH: Optional[Path] = Field(
        None,
        description=(
            "Путь к каталогу core-сервисов (_core); по умолчанию "
            "<SERVICES_PATH>.parent / '_core' (единый резолвер app.core.paths)"
        ),
    )
    CADDY_CONFIG_PATH: Path = Field(
        ROOT_DIR / "_core/caddy", description="Путь к конфигурации Caddy"
    )
    BACKUP_PATH: Path = Field(
        ROOT_DIR / "backups", description="Путь к бэкапам"
    )

    # База данных
    DATABASE_URL: str = Field("sqlite:///./master.db", description="URL базы данных")

    # Keycloak
    KEYCLOAK_SERVER_URL: AnyHttpUrl = Field(
        "http://keycloak:8080/auth", description="URL сервера Keycloak"
    )
    KEYCLOAK_REALM: str = Field("platform", description="Realm в Keycloak")
    KEYCLOAK_CLIENT_ID: str = Field(
        "master-service", description="Client ID в Keycloak"
    )
    KEYCLOAK_CLIENT_SECRET: str = Field(
        "", description="Client Secret для аутентификации"
    )

    # Аутентификация
    AUTH_PROVIDER: str = Field(
        "keycloak", description="Провайдер аутентификации: keycloak или builtin"
    )
    MASTER_UI_AUTH_MODE: Literal["required", "read_only"] = Field(
        "required",
        description=(
            "Режим UI-аутентификации Master: required — логин обязателен; "
            "read_only — страницы без логина, мутации запрещены (fail-closed). "
            "При недоступном auth-провайдере фактически используется read_only."
        ),
    )

    # Telegram
    TELEGRAM_BOT_TOKEN: str = Field(
        "", description="Токен Telegram-бота для уведомлений"
    )
    # NoDecode: строка из окружения попадает в _parse_str_list как есть
    # (CSV/одиночная строка/JSON), без предварительного JSON-декодирования
    # pydantic-settings, которое роняло master с SettingsError.
    TELEGRAM_CHAT_IDS: Annotated[List[str], NoDecode] = Field(
        [], description="Список chat_id для отправки уведомлений"
    )

    # Restic (бэкапы)
    RESTIC_REPOSITORY: Optional[str] = Field(
        None, description="Путь/URL репозитория Restic"
    )
    RESTIC_PASSWORD: Optional[str] = Field(
        None, description="Пароль для репозитория Restic"
    )

    # Kopia (бэкапы, ADR-006 / §7.1 спеки remediation).
    # KOPIA_* читаются только при построении KopiaConnectionConfig в
    # composition root; методы/скрипты получают env через env_builder.
    KOPIA_HOST: str = Field(
        "", description="Адрес Kopia-сервера (иначе host из KOPIA_SERVER_URL, иначе kopia)"
    )
    KOPIA_PORT: Optional[int] = Field(
        None, description="Порт Kopia-сервера (иначе port из KOPIA_SERVER_URL, иначе 51515)"
    )
    KOPIA_USER: str = Field("admin", description="Пользователь Kopia-сервера")
    KOPIA_SERVER_PASSWORD: str = Field(
        "",
        description="Пароль Kopia-сервера; при пустом — fallback на пароль репозитория",
    )
    KOPIA_REPOSITORY_PASSWORD: str = Field(
        "", description="Пароль репозитория Kopia (обязателен для реальных операций)"
    )
    KOPIA_REPOSITORY: Optional[str] = Field(
        None, description="Путь/URL репозитория Kopia (инфо/диагностика)"
    )
    KOPIA_CONFIG_PATH: Optional[Path] = Field(
        None,
        description=(
            "Путь к готовому Kopia client config (repository.config) с "
            "подключением к Kopia server; если не задан — CLI использует "
            "свой default/локальный config"
        ),
    )
    KOPIA_SERVER_URL: Optional[str] = Field(
        None, description="Legacy/fallback источник host/port Kopia-сервера"
    )
    KOPIA_TIMEOUT_CREATE_S: float = Field(
        1800.0, description="Timeout операции create (секунды)"
    )
    KOPIA_TIMEOUT_RESTORE_S: float = Field(
        1800.0, description="Timeout операции restore (секунды)"
    )
    KOPIA_TIMEOUT_DELETE_S: float = Field(
        300.0, description="Timeout операции delete (секунды)"
    )
    KOPIA_TIMEOUT_RETENTION_S: float = Field(
        300.0, description="Timeout операции retention (секунды)"
    )
    KOPIA_LOCK_TIMEOUT_S: float = Field(
        5.0, description="Ожидание lock UI/API (секунды); планировщик ждёт 0"
    )

    # Планировщик бэкапов (T2.6, X9/B1–B7)
    BACKUP_SCHEDULER_POLL_INTERVAL_S: float = Field(
        60.0, description="Интервал опроса планировщика бэкапов (секунды)"
    )
    BACKUP_SCHEDULER_MAX_CONCURRENCY: int = Field(
        2, ge=1, description="Максимум одновременно выполняемых scheduled-бэкапов"
    )
    BACKUP_SCHEDULER_BACKOFF_BASE_S: float = Field(
        60.0,
        description="Базовый backoff цикла при ошибке каталога/цикла (секунды)",
    )
    BACKUP_SCHEDULER_BACKOFF_MAX_S: float = Field(
        300.0, description="Потолок backoff цикла планировщика (секунды)"
    )

    # Apprise notification URLs (for backup notifications)
    NOTIFY_URLS: Annotated[List[str], NoDecode] = Field(
        [],
        description="Список URL для отправки уведомлений через Apprise (например, telegram://, mailto://)"
    )

    # Platform domain (used for Caddy routing)
    PLATFORM_DOMAIN: str = Field(
        "localhost",
        description="Основной домен платформы (например, apps.openedu.urfu.ru)"
    )

    # CORS
    ALLOWED_ORIGINS: Annotated[List[str], NoDecode] = Field(
        ["*"],
        description="Разрешённые источники CORS (можно использовать '*' для всех)",
    )

    # Безопасность
    SECRET_KEY: str = Field(
        "", description="Секретный ключ для подписи cookie (минимум 32 символа в production)"
    )

    # Настройки логов (согласно критическим правкам плана LogManager)
    LOG_CACHE_TTL: int = Field(30, description="Время жизни кэша логов в секундах")
    LOG_CACHE_SIZE: int = Field(5000, description="Размер кэша логов (увеличено для отладки)")
    LOG_STORAGE_PATH: str = Field("./.logs_cache", description="Путь для персистентного хранения логов")
    LOG_ENABLE_PERSISTENCE: bool = Field(False, description="Включить сохранение логов в файлы")
    DATA_DIR: str = Field("/data", description="Базовая директория для volume-mounted путей (экспорт)")

    @field_validator("SECRET_KEY", mode="after")
    @classmethod
    def _validate_secret_key(cls, v: str, info) -> str:
        # Строгая проверка включается только в production. В dev/staging
        # разрешаем короткий/пустой ключ, чтобы не блокировать локальный запуск.
        env = info.data.get("ENV", "dev") if info.data else "dev"
        if env != "production":
            return v
        if not v or v == "change-me-in-production":
            raise ValueError(
                "SECRET_KEY must be set to a strong random value in production "
                "(generate with: openssl rand -hex 32)"
            )
        if len(v) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        return v

    @field_validator("MASTER_UI_AUTH_MODE", mode="before")
    @classmethod
    def _normalize_ui_auth_mode(cls, v):
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("KOPIA_PORT", mode="before")
    @classmethod
    def _empty_kopia_port_to_none(cls, v):
        # compose может передать пустую строку (KOPIA_PORT=${KOPIA_PORT:-})
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @staticmethod
    def _parse_str_list(v):
        """Парсит список из окружения.

        pydantic-settings требует JSON для сложных типов, но в .env удобнее
        писать CSV или одну строку. Принимаем: '' -> [], 'a,b' -> [a, b],
        '["a","b"]' (JSON) -> [a, b].
        """
        if v is None:
            return []
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return []
            if s.startswith("["):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, list):
                        return [str(x) for x in parsed]
                except ValueError:
                    pass  # не JSON — трактуем как CSV
            return [item.strip() for item in s.split(",") if item.strip()]
        raise ValueError("ожидается список (CSV или JSON-массив) или строка")

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_origins(cls, v):
        return cls._parse_str_list(v)

    @field_validator("NOTIFY_URLS", "TELEGRAM_CHAT_IDS", mode="before")
    @classmethod
    def parse_str_lists(cls, v):
        # Без этого валидатора NOTIFY_URLS=ntfy://... в .env роняет master
        # на старте: SettingsError при парсинге EnvSettingsSource.
        return cls._parse_str_list(v)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra='ignore',
    )


settings = Settings()
