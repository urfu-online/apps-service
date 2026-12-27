"""Канонический manifest/routing контракт CLI (ADR-008 §1–§4, T3.2).

Чистый доменный модуль: без I/O, без чтения env (значения принимает
аргументом) и без вывода. Логика должна совпадать с Master
(``_core/master/app/services/routing_contract.py``) на golden-кейсах
``_core/contracts/manifest/manifest-routing-cases.json``; parity-тест в обоих
проектах требует одинаковых canonical entries, effective visibility и кодов
диагностик (spec-gate).

Основные точки входа:

- :func:`normalize` — ``raw + layout_visibility + service_name`` →
  :class:`NormalizeResult` (канонические записи routing, effective visibility,
  диагностики; legacy ``auto_subdomain`` только без ``type``, unknown-type
  skip, полный cross-field набор, ``routing: none``).
- :func:`validate` — полный cross-field/диагностический набор по уже
  построенному :class:`ServiceManifest` (для ручных манифестов и проверок).
- :func:`resolve_env_placeholder` — безопасный резолвер
  ``${VAR}``/``${VAR:-default}`` (env, иначе default); неразрешённый
  placeholder → ``(None, False)``, сырой ``${...}`` не выводится.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from apps_platform.core.models import (
    Diagnostic,
    FindingLevel,
    Routing,
    RoutingEntry,
    ServiceManifest,
    Visibility,
)

#: Имя сервиса (Приложение B): ``[a-z0-9][a-z0-9_-]{0,62}``.
SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

#: Закрытый enum типов routing-записей (ADR-008 §1); ``none`` — не тип записи.
KNOWN_ROUTE_TYPES: frozenset[str] = frozenset({"domain", "subfolder", "port", "path", "auto_subdomain"})

#: internal и core — internal-эквивалентные видимости (path запрещён).
INTERNAL_VISIBILITIES: frozenset[str] = frozenset({"internal", "core"})

#: Базовый домен auto_subdomain по умолчанию.
DEFAULT_AUTO_SUBDOMAIN_BASE = "apps.urfu.online"

#: Дефолтный internal_port (ADR-008 §1).
DEFAULT_INTERNAL_PORT = 8000

#: Маркеры неразобранных манифестов (закрытый набор T3/M7).
ISSUE_MISSING = "missing"
ISSUE_INVALID_YAML = "invalid-yaml"
ISSUE_INVALID_NAME = "invalid-name"
ISSUE_INVALID_VISIBILITY = "invalid-visibility"
ISSUE_INVALID_ROUTING = "invalid-routing"

#: Коды диагностик manifest/routing (ADR-008 §6, §3.3.4 tech spec).
DIAG_ROUTING = "manifest/routing"
DIAG_ROUTING_ENTRY = "manifest/routing-entry"
DIAG_PATH_FOR_INTERNAL = "manifest/path-for-internal"
DIAG_PATH_SHADOW = "manifest/path-shadow"
DIAG_UNKNOWN_ROUTE_TYPE = "manifest/unknown-route-type"
DIAG_LEGACY_AUTO_SUBDOMAIN_FALSE = "manifest/legacy-auto-subdomain-false"
DIAG_LEGACY_FIELD_IGNORED = "manifest/legacy-field-ignored"
DIAG_VISIBILITY_DIR = "manifest/visibility-dir"
DIAG_UNRESOLVED_ENV = "manifest/unresolved-env"
DIAG_INVALID_YAML = "manifest/invalid-yaml"
DIAG_INVALID_NAME = "manifest/invalid-name"
DIAG_INVALID_VISIBILITY = "manifest/invalid-visibility"
DIAG_NAME_MISMATCH = "manifest/name-mismatch"
DIAG_HEALTH_ENDPOINT = "manifest/health-endpoint"

#: Поля канонической routing-записи.
CANONICAL_ENTRY_FIELDS = (
    "type",
    "domain",
    "base_domain",
    "path",
    "port",
    "strip_prefix",
    "internal_port",
    "container_name",
)

_STRING_FIELDS = ("domain", "base_domain", "path", "container_name")

_ENV_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}")


class ManifestError(ValueError):
    """Битый манифест: ``code`` — маркер из закрытого набора ``ISSUE_*``.

    ``detail`` сохраняет исходную причину (YAML syntax / not-mapping /
    no-access / invalid-name / ...), M7.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class NormalizeResult:
    """Результат :func:`normalize` (T3.2).

    Поля:
        manifest — канонический ``ServiceManifest`` (effective visibility) или
            None при фатальной структурной ошибке (``issue_code``).
        visibility — effective visibility из раскладки.
        routing — канонические записи routing (tuple).
        routing_none — манифест явно задаёт ``routing: none``.
        routing_present — поле routing присутствовало (не забыто).
        diagnostics — все диагностики нормализации/валидации (коды + детали).
        issue_code — фатальный маркер ``ISSUE_*`` (манифест не разобран).
        issue_detail — деталь фатальной ошибки.
    """

    manifest: ServiceManifest | None
    visibility: Visibility | None
    routing: tuple[RoutingEntry, ...] = ()
    routing_none: bool = False
    routing_present: bool = False
    diagnostics: tuple[Diagnostic, ...] = ()
    issue_code: str | None = None
    issue_detail: str | None = None


def _visibility_class(visibility: str | Visibility | None) -> str:
    """Класс видимости для сравнения YAML↔раскладка (core = internal)."""
    value = visibility.value if isinstance(visibility, Visibility) else visibility
    if value is None:
        return "internal"
    return "internal" if value in INTERNAL_VISIBILITIES else value


def _diag(
    target: list[Diagnostic],
    code: str,
    detail: str,
    *,
    level: FindingLevel = FindingLevel.WARNING,
    index: int | None = None,
) -> None:
    """Добавить диагностику в коллектор."""
    target.append(Diagnostic(code=code, detail=detail, level=level, index=index))


def _parse_int(value: Any) -> tuple[int | None, bool]:
    """int (не bool) или цифровая строка → (значение, ok)."""
    if value is None:
        return None, True
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, True
    if isinstance(value, str) and value.isdigit():
        return int(value), True
    return None, False


def _canonical_entry(
    entry: Mapping[str, Any],
    *,
    service_name: str,
    index: int,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Структурная нормализация одной записи → canonical dict или None."""
    canonical: dict[str, Any] = dict.fromkeys(CANONICAL_ENTRY_FIELDS)
    canonical["type"] = entry.get("type")
    for field in _STRING_FIELDS:
        value = entry.get(field)
        if value is not None and not isinstance(value, str):
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"поле {field} routing-записи должно быть строкой, получено {type(value).__name__!r}",
                level=FindingLevel.ERROR,
                index=index,
            )
            return None
        canonical[field] = value

    port, port_ok = _parse_int(entry.get("port"))
    if not port_ok:
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"поле port routing-записи должно быть целым числом, получено {entry.get('port')!r}",
            level=FindingLevel.ERROR,
            index=index,
        )
        return None
    canonical["port"] = port

    internal_port_raw, internal_ok = _parse_int(entry.get("internal_port"))
    if not internal_ok:
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"поле internal_port routing-записи должно быть целым числом, получено {entry.get('internal_port')!r}",
            level=FindingLevel.ERROR,
            index=index,
        )
        return None
    internal_port = DEFAULT_INTERNAL_PORT if internal_port_raw is None else internal_port_raw
    if not (1 <= internal_port <= 65535):
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"internal_port routing-записи должен быть в диапазоне 1..65535 (получено {internal_port!r})",
            level=FindingLevel.ERROR,
            index=index,
        )
        return None
    canonical["internal_port"] = internal_port

    strip_prefix_raw = entry.get("strip_prefix", True)
    if strip_prefix_raw is None:
        strip_prefix_raw = True
    if not isinstance(strip_prefix_raw, bool):
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"поле strip_prefix routing-записи должно быть логическим, получено {type(strip_prefix_raw).__name__!r}",
            level=FindingLevel.ERROR,
            index=index,
        )
        return None
    canonical["strip_prefix"] = strip_prefix_raw

    routing_type = canonical["type"]
    if routing_type == "subfolder" and canonical["path"] is None:
        canonical["path"] = f"/{service_name}" if service_name else "/"
    if routing_type == "auto_subdomain" and canonical["base_domain"] is None:
        canonical["base_domain"] = DEFAULT_AUTO_SUBDOMAIN_BASE
    return canonical


def _normalize_entries(
    raw_entries: list[Any],
    *,
    service_name: str,
    diagnostics: list[Diagnostic],
) -> list[tuple[int, dict[str, Any]]]:
    """Нормализация списка записей (legacy, unknown-type, структурные поля)."""
    normalized: list[tuple[int, dict[str, Any]]] = []
    for index, item in enumerate(raw_entries):
        if isinstance(item, Mapping):
            entry = dict(item)
        elif isinstance(item, RoutingEntry):
            entry = routing_entry_to_dict(item)
        else:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"routing-запись должна быть объектом, получено {type(item).__name__!r}",
                level=FindingLevel.ERROR,
                index=index,
            )
            continue

        explicit_type = entry.get("type")
        has_legacy_flag = "auto_subdomain" in entry
        has_legacy_base = "auto_subdomain_base" in entry

        if explicit_type is None:
            legacy_flag = entry.get("auto_subdomain")
            if legacy_flag is True:
                entry["type"] = "auto_subdomain"
                if entry.get("base_domain") is None and has_legacy_base:
                    entry["base_domain"] = entry["auto_subdomain_base"]
                entry.pop("auto_subdomain", None)
                entry.pop("auto_subdomain_base", None)
            elif legacy_flag is False:
                _diag(
                    diagnostics,
                    DIAG_LEGACY_AUTO_SUBDOMAIN_FALSE,
                    "routing-запись без type с auto_subdomain: false не задаёт тип маршрута — запись пропущена",
                    index=index,
                )
                continue
            else:
                _diag(
                    diagnostics,
                    DIAG_UNKNOWN_ROUTE_TYPE,
                    f"неизвестный type маршрута {explicit_type!r} — маршрут пропущен",
                    index=index,
                )
                continue
        else:
            if not isinstance(explicit_type, str) or explicit_type not in KNOWN_ROUTE_TYPES:
                _diag(
                    diagnostics,
                    DIAG_UNKNOWN_ROUTE_TYPE,
                    f"неизвестный type маршрута {explicit_type!r} — маршрут пропущен",
                    index=index,
                )
                continue
            ignored_legacy: list[str] = []
            if has_legacy_flag and not (explicit_type == "auto_subdomain" and entry.get("auto_subdomain") is True):
                ignored_legacy.append("auto_subdomain")
            if has_legacy_base:
                if explicit_type == "auto_subdomain" and entry.get("base_domain") is None:
                    entry["base_domain"] = entry["auto_subdomain_base"]
                else:
                    ignored_legacy.append("auto_subdomain_base")
            if ignored_legacy:
                _diag(
                    diagnostics,
                    DIAG_LEGACY_FIELD_IGNORED,
                    f"legacy-поля {', '.join(ignored_legacy)} игнорируются при явном type {explicit_type!r}",
                    index=index,
                )
            entry.pop("auto_subdomain", None)
            entry.pop("auto_subdomain_base", None)

        canonical = _canonical_entry(entry, service_name=service_name, index=index, diagnostics=diagnostics)
        if canonical is not None:
            normalized.append((index, canonical))
    return normalized


def _is_path_prefix(prefix: str, candidate: str) -> bool:
    """True, если ``prefix`` — сегментный префикс ``candidate`` (не равны)."""
    return candidate != prefix and candidate.startswith(f"{prefix}/")


def _validate_entries(
    entries: list[tuple[int, dict[str, Any]]],
    *,
    effective_visibility: str,
    service_name: str,
    diagnostics: list[Diagnostic],
) -> list[tuple[int, dict[str, Any]]]:
    """Полный cross-field набор правил (одинаков с Master routing_contract)."""
    kept: list[dict[str, Any] | None] = [entry for _index, entry in entries]
    internal = effective_visibility in INTERNAL_VISIBILITIES
    seen: dict[str, set] = {
        "domain": set(),
        "subfolder": set(),
        "port": set(),
        "auto_subdomain": set(),
        "path": set(),
    }
    domain_routes: set[str] = set()

    for pos, (index, entry) in enumerate(entries):
        routing_type = entry.get("type")
        if routing_type == "path":
            continue
        key: Any
        if routing_type == "domain":
            domain = entry.get("domain")
            if not isinstance(domain, str) or not domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "domain-маршрут не указывает domain — запись пропущена",
                    level=FindingLevel.ERROR,
                    index=index,
                )
                kept[pos] = None
                continue
            key = domain
        elif routing_type == "subfolder":
            base_domain = entry.get("base_domain")
            if not isinstance(base_domain, str) or not base_domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "subfolder-маршрут не указывает base_domain — запись пропущена",
                    level=FindingLevel.ERROR,
                    index=index,
                )
                kept[pos] = None
                continue
            path = entry.get("path")
            if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "path в subfolder-маршруте должен начинаться с / и не заканчиваться им "
                    f"(получено {path!r}) — запись пропущена",
                    level=FindingLevel.ERROR,
                    index=index,
                )
                kept[pos] = None
                continue
            key = (base_domain, path)
        elif routing_type == "port":
            port = entry.get("port")
            if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "port-маршрут должен указывать port в диапазоне 1..65535 — запись пропущена",
                    level=FindingLevel.ERROR,
                    index=index,
                )
                kept[pos] = None
                continue
            key = port
        elif routing_type == "auto_subdomain":
            base_domain = entry.get("base_domain")
            if not isinstance(base_domain, str) or not base_domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "auto_subdomain-маршрут не указывает base_domain — запись пропущена",
                    level=FindingLevel.ERROR,
                    index=index,
                )
                kept[pos] = None
                continue
            if entry.get("domain") is not None or entry.get("path") is not None:
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "поля domain/path не используются для type: auto_subdomain — поля игнорируются",
                    index=index,
                )
                entry["domain"] = None
                entry["path"] = None
            key = base_domain
        else:
            kept[pos] = None
            continue

        if key in seen[routing_type]:
            if routing_type == "subfolder":
                detail = f"дублирующийся subfolder-маршрут {key[1]} для base_domain {key[0]} — запись пропущена"
            else:
                detail = f"дублирующийся {routing_type}-маршрут {key!r} — запись пропущена"
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                detail,
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        seen[routing_type].add(key)
        if routing_type == "domain":
            domain_routes.add(entry["domain"])

    accepted_paths: dict[str, list[tuple[int, str]]] = {}
    for pos, (index, entry) in enumerate(entries):
        if entry.get("type") != "path":
            continue
        path = entry.get("path")
        if internal:
            _diag(
                diagnostics,
                DIAG_PATH_FOR_INTERNAL,
                f"type: path {path!r} запрещён при effective visibility {effective_visibility!r} "
                "(handle-маршруты обходят IP-ограничения internal_only) — запись пропущена",
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        domain = entry.get("domain")
        if not isinstance(domain, str) or not domain.strip():
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path-маршрут {path!r} должен указывать domain — запись пропущена",
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        if domain not in domain_routes:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path-маршрут {path!r} — домен {domain} не имеет domain-маршрута в этом манифесте — запись пропущена",
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path в path-маршруте должен начинаться с / и не заканчиваться им "
                f"(получено {path!r}) — запись пропущена",
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        key = (domain, path)
        if key in seen["path"]:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"дублирующийся path-маршрут {path} для домена {domain} — запись пропущена",
                level=FindingLevel.ERROR,
                index=index,
            )
            kept[pos] = None
            continue
        seen["path"].add(key)
        accepted_paths.setdefault(domain, []).append((index, path))

    for domain, paths in accepted_paths.items():
        for first in range(len(paths)):
            for second in range(first + 1, len(paths)):
                _idx_a, path_a = paths[first]
                _idx_b, path_b = paths[second]
                if _is_path_prefix(path_a, path_b):
                    _diag(
                        diagnostics,
                        DIAG_PATH_SHADOW,
                        f"path-маршрут {path_b!r} перекрывается с {path_a!r} для домена {domain} — "
                        "действует first-match-wins",
                    )
                elif _is_path_prefix(path_b, path_a):
                    _diag(
                        diagnostics,
                        DIAG_PATH_SHADOW,
                        f"path-маршрут {path_a!r} перекрывается с {path_b!r} для домена {domain} — "
                        "действует first-match-wins",
                    )

    return [(entries[pos][0], entry) for pos, entry in enumerate(kept) if entry is not None]


def routing_entry_to_dict(entry: RoutingEntry) -> dict[str, Any]:
    """Канонический dict routing-записи (для сравнения/валидации)."""
    return {
        "type": entry.type.value,
        "domain": entry.domain,
        "base_domain": entry.base_domain,
        "path": entry.path,
        "port": entry.port,
        "strip_prefix": entry.strip_prefix,
        "internal_port": entry.internal_port,
        "container_name": entry.container_name,
    }


def _entry_from_canonical(canonical: dict[str, Any]) -> RoutingEntry:
    """Canonical dict → frozen :class:`RoutingEntry`."""
    return RoutingEntry(
        type=Routing(canonical["type"]),
        domain=canonical["domain"],
        base_domain=canonical["base_domain"],
        path=canonical["path"],
        port=canonical["port"],
        internal_port=canonical["internal_port"],
        container_name=canonical["container_name"],
        auto_subdomain=False,
        strip_prefix=canonical["strip_prefix"],
    )


def _check_entry_required_fields(
    entries: list[RoutingEntry],
    diagnostics: list[Diagnostic],
) -> None:
    """Проверить type-specific обязательные поля канонических записей.

    ``container_name`` обязателен для domain/subfolder/path/auto_subdomain
    (для port опционален — fallback host.docker.internal); ``internal_port``
    должен быть задан. Нарушение — ``manifest/routing-entry`` (error), запись
    сохраняется (паритет с Master routing_contract).
    """
    for index, entry in enumerate(entries):
        rtype = entry.type.value if isinstance(entry.type, Routing) else str(entry.type)
        missing: list[str] = []
        if rtype != Routing.PORT.value and not entry.container_name:
            missing.append("container_name")
        if entry.internal_port is None:
            missing.append("internal_port")
        if missing:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"routing[{index}]: не задано поле {', '.join(missing)}",
                level=FindingLevel.ERROR,
                index=index,
            )


def _check_health_endpoint(
    endpoint: str | None,
    diagnostics: list[Diagnostic],
) -> None:
    """``health.endpoint`` должен начинаться с ``/`` (иначе warning)."""
    if isinstance(endpoint, str) and not endpoint.startswith("/"):
        _diag(
            diagnostics,
            DIAG_HEALTH_ENDPOINT,
            f"health.endpoint={endpoint!r} не является путём (ожидается /…)",
            level=FindingLevel.WARNING,
        )


def normalize(
    raw: object,
    layout_visibility: str | Visibility,
    service_name: str,
) -> NormalizeResult:
    """Нормализовать сырой YAML-манифест (dict) под effective visibility.

    Args:
        raw: разобранный YAML-объект манифеста (ожидается mapping).
        layout_visibility: effective visibility из раскладки каталога
            (``public``/``internal``/``core``).
        service_name: имя сервиса (для default ``path`` subfolder и диагностик).

    Returns:
        :class:`NormalizeResult` с canonical routing, effective visibility,
        диагностиками и (при фатальной структурной ошибке) ``issue_code``.
    """
    diagnostics: list[Diagnostic] = []
    try:
        layout = layout_visibility if isinstance(layout_visibility, Visibility) else Visibility(layout_visibility)
    except ValueError:
        layout = Visibility.PUBLIC

    if not isinstance(raw, Mapping):
        detail = f"not-mapping: манифест должен быть объектом, получено {type(raw).__name__!r}"
        return NormalizeResult(
            manifest=None,
            visibility=layout,
            diagnostics=(Diagnostic(code=DIAG_INVALID_YAML, detail=detail, level=FindingLevel.ERROR),),
            issue_code=ISSUE_INVALID_YAML,
            issue_detail=detail,
        )

    name = raw.get("name")
    if not isinstance(name, str) or not SERVICE_NAME_RE.fullmatch(name):
        detail = f"поле name отсутствует или не проходит правила имени (получено {name!r})"
        return NormalizeResult(
            manifest=None,
            visibility=layout,
            diagnostics=(Diagnostic(code=DIAG_INVALID_NAME, detail=detail, level=FindingLevel.ERROR),),
            issue_code=ISSUE_INVALID_NAME,
            issue_detail=detail,
        )

    raw_visibility = raw.get("visibility")
    if not isinstance(raw_visibility, str) or raw_visibility not in {item.value for item in Visibility}:
        detail = f"поле visibility отсутствует или вне закрытого набора (получено {raw_visibility!r})"
        return NormalizeResult(
            manifest=None,
            visibility=layout,
            diagnostics=(Diagnostic(code=DIAG_INVALID_VISIBILITY, detail=detail, level=FindingLevel.ERROR),),
            issue_code=ISSUE_INVALID_VISIBILITY,
            issue_detail=detail,
        )
    declared_visibility = Visibility(raw_visibility)
    effective_visibility = layout
    if _visibility_class(declared_visibility) != _visibility_class(effective_visibility):
        _diag(
            diagnostics,
            DIAG_VISIBILITY_DIR,
            f"visibility: {declared_visibility.value!r} в манифесте расходится с раскладкой "
            f"каталога (effective visibility: {effective_visibility.value!r}) — "
            "действует effective visibility",
        )

    routing_present = False
    routing_none = False
    manifest_routing: list[RoutingEntry] | None = None

    if "routing" not in raw or raw.get("routing") is None or raw.get("routing") == "":
        _diag(
            diagnostics,
            DIAG_ROUTING,
            "поле routing отсутствует: если сервис без HTTP-роутинга — задайте routing: none",
        )
        manifest_routing = None
    else:
        raw_routing = raw.get("routing")
        if isinstance(raw_routing, str) and raw_routing == "none":
            routing_present = True
            routing_none = True
            _diag(
                diagnostics,
                DIAG_ROUTING,
                "routing: none — порт-сервис, HTTP-роутинга нет (норма)",
                level=FindingLevel.NOTE,
            )
            manifest_routing = []
        elif isinstance(raw_routing, list):
            routing_present = True
            if not raw_routing:
                _diag(
                    diagnostics,
                    DIAG_ROUTING,
                    "секция routing пуста: если сервис без HTTP-роутинга — задайте routing: none",
                )
            candidates = _normalize_entries(raw_routing, service_name=service_name, diagnostics=diagnostics)
            kept = _validate_entries(
                candidates,
                effective_visibility=effective_visibility.value,
                service_name=service_name,
                diagnostics=diagnostics,
            )
            manifest_routing = [_entry_from_canonical(entry) for _index, entry in kept]
        else:
            detail = f"routing должен быть списком записей или none (получено {type(raw_routing).__name__!r})"
            return NormalizeResult(
                manifest=None,
                visibility=effective_visibility,
                diagnostics=(Diagnostic(code=DIAG_ROUTING_ENTRY, detail=detail, level=FindingLevel.ERROR),),
                issue_code=ISSUE_INVALID_ROUTING,
                issue_detail=detail,
            )

    health = raw.get("health")
    endpoint = health.get("endpoint") if isinstance(health, Mapping) else None
    backup = raw.get("backup")
    enabled = backup.get("enabled") if isinstance(backup, Mapping) else None
    if manifest_routing:
        _check_entry_required_fields(manifest_routing, diagnostics)
    _check_health_endpoint(endpoint if isinstance(endpoint, str) else None, diagnostics)
    stored_diagnostics = tuple(diag for diag in diagnostics if diag.code != DIAG_VISIBILITY_DIR)
    manifest = ServiceManifest(
        name=name,
        visibility=effective_visibility,
        routing=manifest_routing,
        routing_none=routing_none,
        health_endpoint=endpoint if isinstance(endpoint, str) else None,
        backup_enabled=enabled if isinstance(enabled, bool) else None,
        declared_visibility=declared_visibility,
        diagnostics=stored_diagnostics,
    )
    routing_entries = tuple(manifest_routing or ())
    return NormalizeResult(
        manifest=manifest,
        visibility=effective_visibility,
        routing=routing_entries,
        routing_none=routing_none,
        routing_present=routing_present,
        diagnostics=tuple(diagnostics),
    )


def validate(manifest: ServiceManifest) -> list[Diagnostic]:
    """Полный набор диагностик manifest/routing для готового манифеста.

    Для нормализованного манифеста возвращает сохранённые диагностики
    (нормализация + cross-field уже выполнены и записи отфильтрованы). Для
    манифеста, собранного вручную (``diagnostics`` пуст), заново прогоняет
    cross-field правила по записям, чтобы ``manifest/routing-entry``,
    ``manifest/path-for-internal``, ``manifest/path-shadow`` и др. не терялись.
    """
    diagnostics: list[Diagnostic] = [diag for diag in manifest.diagnostics if diag.code != DIAG_VISIBILITY_DIR]
    if manifest.diagnostics:
        if manifest.unresolved_env and not any(diag.code == DIAG_UNRESOLVED_ENV for diag in diagnostics):
            for name in manifest.unresolved_env:
                _diag(
                    diagnostics,
                    DIAG_UNRESOLVED_ENV,
                    f"неразрешённый env-placeholder (переменная {name}); URL не выводится",
                )
        return diagnostics

    if manifest.routing_none:
        _diag(
            diagnostics,
            DIAG_ROUTING,
            "routing: none — порт-сервис, HTTP-роутинга нет (норма)",
            level=FindingLevel.NOTE,
        )
    elif not manifest.routing:
        reason = "поле routing отсутствует" if manifest.routing is None else "секция routing пуста"
        _diag(
            diagnostics,
            DIAG_ROUTING,
            f"{reason}: если сервис без HTTP-роутинга — задайте routing: none",
        )
    else:
        candidates = [(index, routing_entry_to_dict(entry)) for index, entry in enumerate(manifest.routing)]
        _validate_entries(
            candidates,
            effective_visibility=manifest.visibility.value,
            service_name=manifest.name,
            diagnostics=diagnostics,
        )
        _check_entry_required_fields(manifest.routing, diagnostics)
    _check_health_endpoint(manifest.health_endpoint, diagnostics)

    for name in manifest.unresolved_env:
        _diag(
            diagnostics,
            DIAG_UNRESOLVED_ENV,
            f"неразрешённый env-placeholder (переменная {name}); URL не выводится",
        )
    return diagnostics


def resolve_env_placeholder(
    value: str | None,
    env: Mapping[str, str],
) -> tuple[str | None, bool]:
    """Безопасно разрешить ``${VAR}``/``${VAR:-default}`` (M7, ADR-008 §6).

    Семантика как у Master (env, иначе default): переменная берётся из ``env``;
    при отсутствии — непустой ``default``; иначе placeholder не разрешён.

    Args:
        value: строка с placeholder'ами (или без).
        env: отображение переменных окружения.

    Returns:
        ``(resolved, True)`` — успех (``None`` для ``None``-входа);
        ``(None, False)`` — есть неразрешённый placeholder; сырой ``${...}``
        вызывающему возвращать нельзя.
    """
    if value is None:
        return None, True
    unresolved = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal unresolved
        var_name = match.group(1)
        default = match.group(2)
        if var_name in env:
            return env[var_name]
        if default is not None and default != "":
            return default
        unresolved = True
        return ""

    resolved = _ENV_PLACEHOLDER_RE.sub(_replace, value)
    if unresolved:
        return None, False
    return resolved, True


def has_env_placeholder(value: object) -> bool:
    """True, если строка содержит ``${...}`` placeholder."""
    return isinstance(value, str) and _ENV_PLACEHOLDER_RE.search(value) is not None


def placeholder_variables(value: str) -> list[str]:
    """Имена переменных из ``${VAR}``/``${VAR:-default}`` (без сырых placeholder'ов)."""
    return [match.group(1) for match in _ENV_PLACEHOLDER_RE.finditer(value)]


def resolve_manifest_env(
    manifest: ServiceManifest,
    env: Mapping[str, str],
) -> ServiceManifest:
    """Разрешить env-placeholder'ы в routing.domain/base_domain манифеста (M7).

    Разрешённые значения подставляются в записи; неразрешённые поля
    сохраняют исходное значение для валидации, но попадают в
    ``unresolved_env`` (имена переменных, без сырых ``${...}``) и дают
    диагностику ``manifest/unresolved-env``. Вывод URL/каталога обязан
    скрывать такие поля (см. ``sources/filesystem.url_columns``).
    """
    if manifest.routing is None or not manifest.routing:
        if not manifest.unresolved_env:
            return manifest
        return manifest
    new_entries: list[RoutingEntry] = []
    unresolved_names: list[str] = list(manifest.unresolved_env)
    new_diagnostics: list[Diagnostic] = list(manifest.diagnostics)
    changed = False
    for index, entry in enumerate(manifest.routing):
        updates: dict[str, object] = {}
        for field in ("domain", "base_domain"):
            raw_value = getattr(entry, field)
            if not has_env_placeholder(raw_value):
                continue
            resolved, ok = resolve_env_placeholder(raw_value, env)
            if ok and resolved is not None:
                updates[field] = resolved
                changed = True
            else:
                names = placeholder_variables(raw_value or "")
                for name in names:
                    if name not in unresolved_names:
                        unresolved_names.append(name)
                new_diagnostics.append(
                    Diagnostic(
                        code=DIAG_UNRESOLVED_ENV,
                        detail=(
                            f"routing[{index}].{field}: неразрешённый env-placeholder "
                            f"(переменная {', '.join(names) or '<unknown>'}); URL не выводится"
                        ),
                        level=FindingLevel.WARNING,
                        index=index,
                    )
                )
        if updates:
            new_entries.append(replace(entry, **updates))
        else:
            new_entries.append(entry)
    if not changed and not unresolved_names and len(new_diagnostics) == len(manifest.diagnostics):
        return manifest
    return replace(
        manifest,
        routing=new_entries,
        unresolved_env=tuple(unresolved_names),
        diagnostics=tuple(new_diagnostics),
    )
