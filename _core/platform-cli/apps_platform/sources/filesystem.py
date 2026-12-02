"""Адаптер ``ServiceDiscovery``: разбор ``service.yml`` и офлайн-каталог сервисов (T3).

**Единственный источник ``ServiceRef``/URL в v2**: URL и метки роутинга
вычисляются здесь **только из манифеста ``service.yml``** — правило §4.4
tech spec P2. Caddy/Docker в вычислении URL не участвуют и модулем не
читаются (регрессии ², ⁴ §11.6.3 не воспроизводятся).

Каталог сканирования — ``services/{public,internal}/*`` + ядро ``_core/*``
(порядок v1: core, public, internal; внутри группы — по имени, детерминизм
каталога). Корень ``services/`` переопределяется env ``SERVICES_ROOT``
(tests/dev, §18.2); корень проекта и ops-конфиг резолвятся делегатами v1
(``legacy_cli.get_project_root``/``get_config``). Признак сервиса — как в v1:
каталог с ``docker-compose.yml``.

Разбор ``service.yml`` — контракт Приложения B:

- ``name`` — regex :data:`SERVICE_NAME_RE`, обязателен;
- ``visibility`` — закрытые значения ``public|internal|core``;
- ``routing`` — список записей / ``none`` / забытое поле (три разных
  состояния, см. :class:`~apps_platform.core.models.ServiceManifest`);
- ``health.endpoint``, ``backup.enabled`` — опциональные поля.

Расхождения ``name``/``visibility`` с каталогом здесь **не** проверяются —
это finding'и ``manifest/name-mismatch`` и ``manifest/visibility-dir`` в T8.

Битый манифест не роняет каталог: сервис **пропускается** (нет в
``catalog()``/``list_manifests()``), причина уходит в
``manifest_issues()`` — маркер для проверок T8. Отсутствующий
``service.yml`` — не «битый»: сервис остаётся в каталоге с меткой
«URL отсутствует», причина также в ``manifest_issues()``.

Вывода (print) модуль не делает — только структурированные данные.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from apps_platform import legacy_cli
from apps_platform.core.errors import PlatformError, wrap_unexpected
from apps_platform.core.models import (
    CatalogEntry,
    Routing,
    RoutingEntry,
    ServiceCatalog,
    ServiceManifest,
    ServiceRef,
    Visibility,
)

#: ``typer.Exit`` v1 доступен только через ``legacy_cli`` (импорт Typer в ``sources/`` запрещён).
_Exit = legacy_cli.typer.Exit

#: Имя сервиса (Приложение B): ``[a-z0-9][a-z0-9_-]{0,62}``.
SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

#: Колонка URL для ``routing: none`` (§4.4, регрессия ⁴).
NO_HTTP_LABEL = "(порт-сервис, HTTP-роутинга нет)"

#: Колонка URL, когда URL по манифесту отсутствует (§4.4).
NO_URL_LABEL = "URL отсутствует"

#: Маркер T8: ``service.yml`` не найден.
ISSUE_MISSING = "missing"
#: Маркер T8: манифест не читается (YAML-синтаксис / не объект / нет доступа).
ISSUE_INVALID_YAML = "invalid-yaml"
#: Маркер T8: поле ``name`` отсутствует или не проходит :data:`SERVICE_NAME_RE`.
ISSUE_INVALID_NAME = "invalid-name"
#: Маркер T8: поле ``visibility`` отсутствует или вне закрытого набора.
ISSUE_INVALID_VISIBILITY = "invalid-visibility"
#: Маркер T8: поле ``routing`` структурно некорректно (тип записи/поля).
ISSUE_INVALID_ROUTING = "invalid-routing"

_VISIBILITY_BY_VALUE: Mapping[str, Visibility] = {item.value: item for item in Visibility}
_ROUTING_BY_VALUE: Mapping[str, Routing] = {item.value: item for item in Routing}


class ManifestError(ValueError):
    """Битый манифест: ``code`` — маркер из закрытого набора ``ISSUE_*`` (для T8)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _opt_str(value: object) -> str | None:
    """Опциональное строковое поле записи routing; иной тип — битая запись."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    raise ManifestError(ISSUE_INVALID_ROUTING)


def _opt_int(value: object) -> int | None:
    """Опциональное целое (``port``/``internal_port``); цифровая строка приводится к int."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ManifestError(ISSUE_INVALID_ROUTING)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ManifestError(ISSUE_INVALID_ROUTING)


def _opt_auto_subdomain(value: object) -> bool:
    """``auto_subdomain`` — опциональный bool (дефолт False)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ManifestError(ISSUE_INVALID_ROUTING)


def _parse_routing_entry(item: object) -> RoutingEntry:
    """Одна запись routing (Приложение B): type + поля по типу; лишние ключи игнорируются.

    ``container_name``/``internal_port`` здесь не валидируются по смыслу —
    это finding ``manifest/routing-entry`` в T8; допускается их отсутствие.
    """
    if not isinstance(item, Mapping):
        raise ManifestError(ISSUE_INVALID_ROUTING)
    raw_type = item.get("type")
    if not isinstance(raw_type, str) or raw_type not in _ROUTING_BY_VALUE:
        raise ManifestError(ISSUE_INVALID_ROUTING)
    routing_type = _ROUTING_BY_VALUE[raw_type]
    if routing_type is Routing.NONE:
        raise ManifestError(ISSUE_INVALID_ROUTING)
    return RoutingEntry(
        type=routing_type,
        domain=_opt_str(item.get("domain")),
        base_domain=_opt_str(item.get("base_domain")),
        path=_opt_str(item.get("path")),
        port=_opt_int(item.get("port")),
        internal_port=_opt_int(item.get("internal_port")),
        container_name=_opt_str(item.get("container_name")),
        auto_subdomain=_opt_auto_subdomain(item.get("auto_subdomain")),
    )


def _parse_routing(data: object) -> tuple[list[RoutingEntry] | None, bool]:
    """``routing`` манифеста → ``(записи, routing_none)``; ``None`` записей — поле забыто.

    Три состояния (§3.2 tech spec, Приложение B):
    поле отсутствует/пусто ``(None, False)``; ``routing: none`` → ``([], True)``;
    список записей → ``([…], False)``.
    """
    if data is None:
        return None, False
    if data == "none":
        return [], True
    if isinstance(data, list):
        return [_parse_routing_entry(item) for item in data], False
    raise ManifestError(ISSUE_INVALID_ROUTING)


def parse_manifest(data: object) -> ServiceManifest:
    """Разбор прочитанного ``service.yml`` → :class:`ServiceManifest` (Приложение B).

    Битые поля ``name``/``visibility``/``routing`` → :class:`ManifestError`
    с маркером для T8. Опциональные ``health.endpoint``/``backup.enabled``
    берутся как есть (str/bool), иначе ``None``; лишние ключи игнорируются.
    Расхождения с каталогом не проверяются (finding'и T8).
    """
    if not isinstance(data, Mapping):
        raise ManifestError(ISSUE_INVALID_YAML)
    name = data.get("name")
    if not isinstance(name, str) or not SERVICE_NAME_RE.fullmatch(name):
        raise ManifestError(ISSUE_INVALID_NAME)
    raw_visibility = data.get("visibility")
    if not isinstance(raw_visibility, str) or raw_visibility not in _VISIBILITY_BY_VALUE:
        raise ManifestError(ISSUE_INVALID_VISIBILITY)
    routing, routing_none = _parse_routing(data.get("routing"))
    health = data.get("health")
    endpoint = health.get("endpoint") if isinstance(health, Mapping) else None
    backup = data.get("backup")
    enabled = backup.get("enabled") if isinstance(backup, Mapping) else None
    return ServiceManifest(
        name=name,
        visibility=_VISIBILITY_BY_VALUE[raw_visibility],
        routing=routing,
        routing_none=routing_none,
        health_endpoint=endpoint if isinstance(endpoint, str) else None,
        backup_enabled=enabled if isinstance(enabled, bool) else None,
    )


def url_columns(manifest: ServiceManifest, *, service_name: str) -> tuple[str, str | None]:
    """Правило §4.4: колонка URL каталога/status **только из манифеста**.

    Возвращает ``(routing_label, url)``: запись ``domain`` →
    ``https://<domain>``; ``subfolder`` → ``https://<base_domain><path>``
    (``path`` по умолчанию ``/<name>``); ``port`` → ``порт <port>`` (URL нет);
    ``path`` — дополнение к domain-маршруту, сам по себе URL не даёт (URL нет);
    ``routing: none`` → ``(порт-сервис, HTTP-роутинга нет)`` (URL нет);
    забытое поле ``routing`` → ``URL отсутствует``. Несколько записей — по
    первой; неполная первая запись — ``URL отсутствует`` (ничего не выдумываем).
    """
    if manifest.routing_none:
        return NO_HTTP_LABEL, None
    if not manifest.routing:
        return NO_URL_LABEL, None
    entry = manifest.routing[0]
    if entry.type is Routing.PATH:
        return NO_URL_LABEL, None
    if entry.type is Routing.DOMAIN and entry.domain:
        url = f"https://{entry.domain}"
        return url, url
    if entry.type is Routing.SUBFOLDER and entry.base_domain:
        path = entry.path or f"/{service_name}"
        if not path.startswith("/"):
            path = f"/{path}"
        url = f"https://{entry.base_domain}{path}"
        return url, url
    if entry.type is Routing.PORT and entry.port is not None:
        return f"порт {entry.port}", None
    return NO_URL_LABEL, None


def _services_root(project_root: Path, config: Mapping[str, Any]) -> Path:
    """Корень ``services/``: env ``SERVICES_ROOT`` (tests/dev, §18.2) или ops-конфиг."""
    env_root = os.environ.get("SERVICES_ROOT")
    if env_root:
        return Path(env_root)
    return project_root / str(config.get("services_path", "services"))


def _iter_service_dirs(root: Path, visibility: Visibility) -> list[tuple[Path, Visibility]]:
    """Сервисы одного корня: каталоги с ``docker-compose.yml`` (правило v1), по имени."""
    if not root.exists():
        return []
    found: list[tuple[Path, Visibility]] = []
    for svc_dir in sorted(root.iterdir(), key=lambda item: item.name):
        if svc_dir.is_dir() and (svc_dir / "docker-compose.yml").exists():
            found.append((svc_dir, visibility))
    return found


class FilesystemDiscovery:
    """Адаптер порта ``ServiceDiscovery``: полный разбор манифестов (Приложение B).

    Методы не печатают: ``list_services`` — все сервисы каталога,
    ``list_manifests`` — разобранные ``ServiceRef`` + ``ServiceManifest``,
    ``manifest_issues`` — маркеры битых/отсутствующих манифестов (для T8),
    ``catalog`` — офлайн-каталог с URL-правилом §4.4.
    """

    def _scan(self) -> tuple[list[ServiceRef], list[tuple[ServiceRef, ServiceManifest]], list[tuple[ServiceRef, str]]]:
        """Скан проекта: (все ref'ы, разобранные пары, маркеры битых/отсутствующих манифестов)."""
        try:
            config = legacy_cli.get_config()
            project_root = legacy_cli.get_project_root()
        except _Exit as exc:
            # v1 печатает текст сам и сигналит typer.Exit; единственный
            # реальный отказ здесь — резолвинг конфига (exit 3, §11.2 ФС → 3).
            if exc.exit_code == 3:
                raise PlatformError(
                    code="config_not_found",
                    message="Каталог сервисов недоступен: конфигурация проекта не прочитана.",
                    cause=exc,
                ) from exc
            raise wrap_unexpected(exc) from exc

        core_path = project_root / str(config.get("core_path", "_core"))
        services_root = _services_root(project_root, config)
        dirs: dict[str, tuple[Path, Visibility]] = {}
        for svc_dir, visibility in (
            _iter_service_dirs(core_path, Visibility.CORE)
            + _iter_service_dirs(services_root / "public", Visibility.PUBLIC)
            + _iter_service_dirs(services_root / "internal", Visibility.INTERNAL)
        ):
            dirs[svc_dir.name] = (svc_dir, visibility)

        refs: list[ServiceRef] = []
        parsed: list[tuple[ServiceRef, ServiceManifest]] = []
        issues: list[tuple[ServiceRef, str]] = []
        for name, (svc_dir, visibility) in dirs.items():
            manifest, issue_code = _read_manifest(svc_dir / "service.yml")
            routing = _ref_routing(manifest)
            ref = ServiceRef(name=name, path=svc_dir, visibility=visibility, routing=routing)
            refs.append(ref)
            if manifest is not None:
                parsed.append((ref, manifest))
            else:
                issues.append((ref, issue_code or ISSUE_MISSING))
        return refs, parsed, issues

    def list_services(self) -> list[ServiceRef]:
        """Все сервисы проекта как ``ServiceRef`` (порядок v1: core, public, internal).

        ``routing`` — тип первой записи манифеста / ``none``; ``None`` — поле
        забыто либо манифест отсутствует/битый.
        """
        return self._scan()[0]

    def list_manifests(self) -> list[tuple[ServiceRef, ServiceManifest]]:
        """Разобранные манифесты: ``ServiceRef`` + ``ServiceManifest`` (Приложение B).

        Битые и отсутствующие манифесты не входят — их маркеры в
        ``manifest_issues()``.
        """
        return self._scan()[1]

    def manifest_issues(self) -> list[tuple[ServiceRef, str]]:
        """Маркеры неразобранных манифестов ``(ref, code)`` — вход проверок T8.

        Закрытый набор кодов: ``missing``, ``invalid-yaml``, ``invalid-name``,
        ``invalid-visibility``, ``invalid-routing`` (константы ``ISSUE_*``).
        """
        return self._scan()[2]

    def catalog(self) -> ServiceCatalog:
        """Офлайн-каталог сервисов (``platform2 service list``) без вывода.

        ``CatalogEntry`` — URL-правило §4.4 (:func:`url_columns`). Битые
        манифесты пропускаются (маркер в ``manifest_issues()``); сервисы без
        ``service.yml`` остаются с меткой «URL отсутствует».
        """
        refs, parsed, issues = self._scan()
        parsed_by_ref = dict(parsed)
        missing = {ref for ref, code in issues if code == ISSUE_MISSING}
        entries: list[CatalogEntry] = []
        for ref in refs:
            manifest = parsed_by_ref.get(ref)
            if manifest is not None:
                routing_label, url = url_columns(manifest, service_name=ref.name)
                routes = list(manifest.routing or ())
            elif ref in missing:
                routing_label, url, routes = NO_URL_LABEL, None, []
            else:
                continue
            entries.append(
                CatalogEntry(
                    name=ref.name,
                    visibility=ref.visibility,
                    routing_label=routing_label,
                    path=ref.path,
                    manifest_path=ref.path / "service.yml",
                    url=url,
                    routes=routes,
                )
            )
        return ServiceCatalog(observed_at=datetime.now(UTC), entries=entries)


def _read_manifest(manifest_path: Path) -> tuple[ServiceManifest | None, str | None]:
    """Чтение одного ``service.yml`` → ``(манифест, маркер)``; читаемый манифест — маркер ``None``."""
    if not manifest_path.exists():
        return None, ISSUE_MISSING
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None, ISSUE_INVALID_YAML
    try:
        return parse_manifest(data), None
    except ManifestError as exc:
        return None, exc.code


def _ref_routing(manifest: ServiceManifest | None) -> Routing | None:
    """``ServiceRef.routing`` из манифеста: первая запись / ``none`` / ``None`` (нет данных)."""
    if manifest is None:
        return None
    if manifest.routing_none:
        return Routing.NONE
    if manifest.routing:
        return manifest.routing[0].type
    return None
