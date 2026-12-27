"""Адаптер ``ServiceDiscovery``: разбор ``service.yml`` и офлайн-каталог сервисов (T3/T3.2).

**Единственный источник ``ServiceRef``/URL в v2**: URL и метки роутинга
вычисляются здесь **только из манифеста ``service.yml``** — правило §4.4
tech spec P2. Caddy/Docker в вычислении URL не участвуют и модулем не
читаются (регрессии ², ⁴ §11.6.3 не воспроизводятся).

Каталог сканирования — ``services/{public,internal}/*`` + ядро ``_core/*``
(порядок v1: core, public, internal; внутри группы — по имени, детерминизм
каталога). Корни ``services_root``/``core_root`` приходят готовыми из
``AppConfig`` (резолвит composition root, ADR-007 §1); ``SERVICES_ROOT``
читается только в config-слое, адаптер env не читает. Признак сервиса зависит
от раскладки: core-каталоги — только каталоги с ``service.yml`` (паритет
Master discovery: ``_core/backup``, ``_core/caddy`` без манифеста,
``_core/kopia``, ``caddy.backup.*`` сервисами не являются); public/internal —
как в v1: каталог с ``docker-compose.yml`` (там допустим docker-compose-only
минимальный манифест).

Нормализация/валидация routing — :mod:`apps_platform.core.manifest_contract`
(ADR-008 §1–§4, T3.2): effective visibility берётся из раскладки каталога до
валидации, legacy ``auto_subdomain`` нормализуется только у записи без
``type``, неизвестный ``type`` → warning+skip, ``routing: none`` валиден,
полный cross-field набор (дубли, path-композиция, internal+path,
path-shadow). Env-placeholder'ы ``${VAR}``/``${VAR:-default}`` разрешаются
безопасно снимком окружения из ``AppConfig.env``: неразрешённые → URL
``None`` + finding ``manifest/unresolved-env``, сырой placeholder не
выводится.

Битый манифест не роняет каталог: сервис **пропускается** (нет в
``catalog()``/``list_manifests()``), причина уходит в
``manifest_issues()`` как структурированный ``ManifestIssue(ref, code,
detail)`` (M7: YAML syntax / not-mapping / no-access различаются detail'ом,
коды не схлопываются в ``invalid-yaml``). Отсутствующий ``service.yml`` — не
«битый»: сервис остаётся в каталоге с меткой «URL отсутствует», причина
также в ``manifest_issues()``.

**Обязательный корень (H8, ADR-007 §2):** отсутствующий/нечитаемый
``services_root`` → ``PlatformError(config_not_found)`` (exit 3), а не пустой
успешный список. Методы принимают ``ExecutionContext`` для проверки бюджета
между чтениями каталогов (при истечении дальнейшие чтения не выполняются).

Вывода (print) модуль не делает — только структурированные данные.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

from apps_platform.config import AppConfig
from apps_platform.core import manifest_contract as contract
from apps_platform.core.errors import PlatformError
from apps_platform.core.manifest_contract import (
    ISSUE_INVALID_NAME,
    ISSUE_INVALID_ROUTING,
    ISSUE_INVALID_VISIBILITY,
    ISSUE_INVALID_YAML,
    ISSUE_MISSING,
    ManifestError,
)

__all__ = [
    "ISSUE_INVALID_NAME",
    "ISSUE_INVALID_ROUTING",
    "ISSUE_INVALID_VISIBILITY",
    "ISSUE_INVALID_YAML",
    "ISSUE_MISSING",
    "MANIFEST_FILENAME",
    "NO_HTTP_LABEL",
    "NO_URL_LABEL",
    "FilesystemDiscovery",
    "ManifestError",
    "parse_manifest",
    "url_columns",
]

from apps_platform.core.models import (
    CatalogEntry,
    ExecutionContext,
    ManifestIssue,
    Routing,
    RoutingEntry,
    ServiceCatalog,
    ServiceManifest,
    ServiceRef,
    Visibility,
)

#: Колонка URL для ``routing: none`` (§4.4, регрессия ⁴).
NO_HTTP_LABEL = "(порт-сервис, HTTP-роутинга нет)"

#: Колонка URL, когда URL по манифесту отсутствует (§4.4).
NO_URL_LABEL = "URL отсутствует"

#: Бэкофф-совместимость: имя файла манифеста.
MANIFEST_FILENAME = "service.yml"

_VISIBILITY_BY_VALUE: Mapping[str, Visibility] = {item.value: item for item in Visibility}


def parse_manifest(
    data: object,
    *,
    layout_visibility: Visibility | None = None,
    env: Mapping[str, str] | None = None,
) -> ServiceManifest:
    """Разбор прочитанного ``service.yml`` → :class:`ServiceManifest`.

    Контракт Приложения B + ``manifest_contract.normalize`` (T3.2):
    - effective visibility = ``layout_visibility`` (если не задана — объявленная
      в манифесте, для standalone-разбора без раскладки);
    - canonical routing: ``type: auto_subdomain``, legacy-нормализация,
      unknown-type skip, cross-field проверки, ``routing: none``;
    - ``env`` — снимок для безопасного резолва ``${VAR}``/``${VAR:-default}``
      (неразрешённые фиксируются в ``unresolved_env``/диагностиках).

    Битые ``name``/``visibility``/не-list ``routing`` → :class:`ManifestError`
    с маркером ``ISSUE_*`` и detail. Невалидная routing-запись отбрасывается
    с диагностикой, манифест и остальные записи сохраняются.
    """
    if layout_visibility is None:
        declared = data.get("visibility") if isinstance(data, Mapping) else None
        try:
            resolved_layout = Visibility(declared) if isinstance(declared, str) else Visibility.PUBLIC
        except ValueError:
            resolved_layout = Visibility.PUBLIC
    else:
        resolved_layout = layout_visibility

    raw_name = data.get("name") if isinstance(data, Mapping) else None
    service_name = raw_name if isinstance(raw_name, str) else ""
    result = contract.normalize(data, resolved_layout, service_name)
    if result.issue_code is not None or result.manifest is None:
        raise ManifestError(result.issue_code or ISSUE_INVALID_YAML, result.issue_detail or "")
    manifest = result.manifest
    if env is not None:
        manifest = contract.resolve_manifest_env(manifest, env)
    return manifest


def _display_value(value: str | None, env: Mapping[str, str] | None) -> str | None:
    """Безопасно показать domain/base_domain: placeholder без env → None (M7)."""
    if value is None:
        return None
    if contract.has_env_placeholder(value):
        if env is None:
            return None
        resolved, ok = contract.resolve_env_placeholder(value, env)
        if not ok:
            return None
        return resolved
    return value


def url_columns(
    manifest: ServiceManifest,
    *,
    service_name: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str | None]:
    """Правило §4.4: колонка URL каталога/status **только из манифеста**.

    Возвращает ``(routing_label, url)``: запись ``domain`` →
    ``https://<domain>``; ``subfolder`` → ``https://<base_domain><path>``
    (``path`` по умолчанию ``/<name>``); ``auto_subdomain`` →
    ``https://<name>.<base_domain>``; ``port`` → ``порт <port>`` (URL нет);
    ``path`` — дополнение к domain-маршруту, сам по себе URL не даёт (URL нет);
    ``routing: none`` → ``(порт-сервис, HTTP-роутинга нет)`` (URL нет);
    забытое поле ``routing`` → ``URL отсутствует``. Несколько записей — по
    первой; неполная первая запись или неразрешённый env-placeholder →
    ``URL отсутствует`` (сырой ``${...}`` не выводится, M7).
    """
    if manifest.routing_none:
        return NO_HTTP_LABEL, None
    if not manifest.routing:
        return NO_URL_LABEL, None
    entry = manifest.routing[0]
    if entry.type is Routing.PATH:
        return NO_URL_LABEL, None
    if entry.type is Routing.DOMAIN:
        domain = _display_value(entry.domain, env)
        if domain:
            url = f"https://{domain}"
            return url, url
        return NO_URL_LABEL, None
    if entry.type is Routing.SUBFOLDER:
        base_domain = _display_value(entry.base_domain, env)
        if base_domain:
            path = entry.path or f"/{service_name}"
            if not path.startswith("/"):
                path = f"/{path}"
            url = f"https://{base_domain}{path}"
            return url, url
        return NO_URL_LABEL, None
    if entry.type is Routing.AUTO_SUBDOMAIN:
        base_domain = _display_value(entry.base_domain, env)
        if base_domain:
            url = f"https://{service_name}.{base_domain}"
            return url, url
        return NO_URL_LABEL, None
    if entry.type is Routing.PORT and entry.port is not None:
        return f"порт {entry.port}", None
    return NO_URL_LABEL, None


def _sanitize_entry(entry: RoutingEntry) -> RoutingEntry:
    """Скрыть неразрешённые env-placeholder'ы в полях маршрута (M7)."""
    updates: dict[str, object] = {}
    if contract.has_env_placeholder(entry.domain):
        updates["domain"] = None
    if contract.has_env_placeholder(entry.base_domain):
        updates["base_domain"] = None
    return replace(entry, **updates) if updates else entry


def _iter_service_dirs(
    root: Path,
    visibility: Visibility,
    ctx: ExecutionContext | None = None,
) -> list[tuple[Path, Visibility]]:
    """Сервисы одного корня: каталоги-сервисы по имени (признак зависит от раскладки).

    Core-раскладка (``Visibility.CORE``) — только каталоги с ``service.yml``
    (паритет Master discovery: ``_core/backup``, ``_core/caddy`` без манифеста,
    ``_core/kopia`` и т.п. сервисами не считаются). Public/internal — как в v1:
    каталоги с ``docker-compose.yml`` (там допустим docker-compose-only
    минимальный манифест).

    Бюджет ``ctx`` проверяется между чтениями каталогов: при истечении
    дальнейшие чтения не выполняются (возвращается уже прочитанная часть).
    Нечитаемый существующий каталог → ``PlatformError(config_not_found)``.
    """
    if ctx is not None and ctx.expired():
        return []
    if not root.exists():
        return []
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise PlatformError(
            code="config_not_found",
            message=f"Каталог сервисов недоступен: {root}: {exc}",
            object=str(root),
            cause=exc,
        ) from exc
    marker = "service.yml" if visibility is Visibility.CORE else "docker-compose.yml"
    found: list[tuple[Path, Visibility]] = []
    for svc_dir in entries:
        if ctx is not None and ctx.expired():
            break
        if svc_dir.is_dir() and (svc_dir / marker).exists():
            found.append((svc_dir, visibility))
    return found


class FilesystemDiscovery:
    """Адаптер порта ``ServiceDiscovery``: полный разбор манифестов (Приложение B).

    Методы не печатают: ``list_services`` — все сервисы каталога,
    ``list_manifests`` — разобранные ``ServiceRef`` + ``ServiceManifest``,
    ``manifest_issues`` — ``ManifestIssue(ref, code, detail)`` для
    битых/отсутствующих манифестов (M7), ``catalog`` — офлайн-каталог с
    URL-правилом §4.4.

    ``config`` обязателен: пути ``services_root``/``core_root`` и снимок
    окружения для env-placeholder'ов берутся из ``AppConfig`` (composition
    root); именованные ``services_root``/``core_root``/``env`` позволяют
    тестам явно переопределить значения, не подменяя env.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        services_root: Path | None = None,
        core_root: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Адаптер с обязательным ``AppConfig`` и опциональными явными путями/env (тесты)."""
        self._config = config
        self._services_root = services_root if services_root is not None else config.services_root
        self._core_root = core_root if core_root is not None else config.core_root
        self._env: Mapping[str, str] = env if env is not None else getattr(config, "env", {})

    def _require_services_root(self) -> None:
        """Проверить обязательный ``services_root``: нет/не каталог/нечитаем → exit 3."""
        root = self._services_root
        try:
            if not root.exists():
                raise PlatformError(
                    code="config_not_found",
                    message=f"Каталог сервисов не найден: {root}",
                    object=str(root),
                )
            if not root.is_dir():
                raise PlatformError(
                    code="config_not_found",
                    message=f"Каталог сервисов не является каталогом: {root}",
                    object=str(root),
                )
            with os.scandir(root) as entries:
                next(entries, None)
        except PlatformError:
            raise
        except OSError as exc:
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {root}: {exc}",
                object=str(root),
                cause=exc,
            ) from exc

    def _scan(
        self,
        ctx: ExecutionContext | None = None,
    ) -> tuple[list[ServiceRef], list[tuple[ServiceRef, ServiceManifest]], list[ManifestIssue]]:
        """Скан проекта: (все ref'ы, разобранные пары, ManifestIssue битых/отсутствующих).

        Отсутствие/нечитаемость обязательного ``services_root`` →
        ``PlatformError(config_not_found)`` (exit 3), а не успешный пустой
        результат. ``ctx`` ограничивает бюджет между чтениями каталогов.
        """
        self._require_services_root()
        dirs: dict[str, tuple[Path, Visibility]] = {}
        for root, visibility in (
            (self._core_root, Visibility.CORE),
            (self._services_root / "public", Visibility.PUBLIC),
            (self._services_root / "internal", Visibility.INTERNAL),
        ):
            if ctx is not None and ctx.expired():
                break
            for svc_dir, vis in _iter_service_dirs(root, visibility, ctx):
                dirs[svc_dir.name] = (svc_dir, vis)

        refs: list[ServiceRef] = []
        parsed: list[tuple[ServiceRef, ServiceManifest]] = []
        issues: list[ManifestIssue] = []
        for name, (svc_dir, visibility) in dirs.items():
            if ctx is not None and ctx.expired():
                break
            manifest, issue_code, issue_detail = _read_manifest(
                svc_dir / "service.yml",
                visibility,
                self._env,
            )
            routing = _ref_routing(manifest)
            ref = ServiceRef(name=name, path=svc_dir, visibility=visibility, routing=routing)
            refs.append(ref)
            if manifest is not None:
                parsed.append((ref, manifest))
            else:
                issues.append(
                    ManifestIssue(
                        ref=ref,
                        code=issue_code or ISSUE_MISSING,
                        detail=issue_detail or "",
                    )
                )
        return refs, parsed, issues

    def list_services(self, ctx: ExecutionContext | None = None) -> list[ServiceRef]:
        """Все сервисы проекта как ``ServiceRef`` (порядок v1: core, public, internal).

        ``routing`` — тип первой записи манифеста / ``none``; ``None`` — поле
        забыто либо манифест отсутствует/битый. Отсутствие/нечитаемость
        обязательного ``services_root`` → ``PlatformError(config_not_found)``
        (exit 3), не пустой список.
        """
        return self._scan(ctx)[0]

    def list_manifests(self, ctx: ExecutionContext | None = None) -> list[tuple[ServiceRef, ServiceManifest]]:
        """Разобранные манифесты: ``ServiceRef`` + ``ServiceManifest`` (Приложение B).

        Битые и отсутствующие манифесты не входят — их ``ManifestIssue`` в
        ``manifest_issues()``. Отсутствие/нечитаемость обязательного
        ``services_root`` → ``PlatformError(config_not_found)`` (exit 3).
        """
        return self._scan(ctx)[1]

    def manifest_issues(self) -> list[ManifestIssue]:
        """Структурированные issue неразобранных манифестов (M7, T8).

        Коды из закрытого набора ``ISSUE_*`` (``missing``, ``invalid-yaml``,
        ``invalid-name``, ``invalid-visibility``, ``invalid-routing``), ``detail``
        сохраняет исходную причину (YAML syntax / not-mapping / no-access и т.п.).
        Отсутствие/нечитаемость обязательного ``services_root`` →
        ``PlatformError(config_not_found)`` (exit 3).
        """
        return self._scan()[2]

    def catalog(self, ctx: ExecutionContext | None = None) -> ServiceCatalog:
        """Офлайн-каталог сервисов (``platform2 service list``) без вывода.

        ``CatalogEntry`` — URL-правило §4.4 (:func:`url_columns`). Битые
        манифесты пропускаются (``ManifestIssue`` в ``manifest_issues()``);
        сервисы без ``service.yml`` остаются с меткой «URL отсутствует».
        Сырые env-placeholder'ы не выводятся (M7): URL ``None``, поля маршрутов
        с неразрешённым placeholder'ом скрыты. Отсутствие/нечитаемость
        обязательного ``services_root`` → ``PlatformError(config_not_found)``
        (exit 3), не успешный пустой каталог.
        """
        refs, parsed, issues = self._scan(ctx)
        parsed_by_ref = dict(parsed)
        missing = {issue.ref for issue in issues if issue.code == ISSUE_MISSING}
        entries: list[CatalogEntry] = []
        for ref in refs:
            manifest = parsed_by_ref.get(ref)
            if manifest is not None:
                routing_label, url = url_columns(manifest, service_name=ref.name)
                routes = [_sanitize_entry(entry) for entry in (manifest.routing or ())]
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


def _read_manifest(
    manifest_path: Path,
    layout_visibility: Visibility,
    env: Mapping[str, str],
) -> tuple[ServiceManifest | None, str | None, str | None]:
    """Чтение одного ``service.yml`` → ``(манифест, код маркера, detail)``."""
    if not manifest_path.exists():
        return None, ISSUE_MISSING, f"отсутствует {MANIFEST_FILENAME}"
    try:
        content = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, ISSUE_INVALID_YAML, f"no-access: {type(exc).__name__}: {exc}"
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        detail = " ".join(str(exc).split())
        return None, ISSUE_INVALID_YAML, f"YAML syntax: {detail}"
    if data is None:
        return None, ISSUE_INVALID_YAML, "not-mapping: пустой документ service.yml"
    if not isinstance(data, Mapping):
        return (
            None,
            ISSUE_INVALID_YAML,
            (f"not-mapping: манифест должен быть объектом, получено {type(data).__name__!r}"),
        )
    try:
        manifest = parse_manifest(data, layout_visibility=layout_visibility, env=env)
    except ManifestError as exc:
        return None, exc.code, exc.detail
    return manifest, None, None


def _ref_routing(manifest: ServiceManifest | None) -> Routing | None:
    """``ServiceRef.routing`` из манифеста: первая запись / ``none`` / ``None`` (нет данных)."""
    if manifest is None:
        return None
    if manifest.routing_none:
        return Routing.NONE
    if manifest.routing:
        return manifest.routing[0].type
    return None
