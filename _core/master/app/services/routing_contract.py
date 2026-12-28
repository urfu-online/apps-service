"""Канонический manifest/routing контракт Master (ADR-008 §1–§4, T3.2).

Единый нормализатор и cross-field валидатор routing-записей для Master.
Логика должна совпадать с CLI (`_core/platform-cli/apps_platform/core/manifest_contract.py`)
на golden-кейсах `_core/contracts/manifest/manifest-routing-cases.json`;
расхождение — красный parity-тест в обоих проектах (spec-gate).

Конвейер (ADR-008 §3):

    raw YAML (+ service.local.yml deep-merge)
      → effective visibility из раскладки каталога
      → normalize_routing_entries (legacy auto_subdomain только без type,
        unknown type skip, структурная проверка полей и дефолты)
      → validate_routing_entries (полный cross-field набор против effective
        visibility: domain/subfolder/port/path/auto_subdomain, дубли,
        path-композиция, internal+path, path-shadow warning)
      → canonical routing (dicts для Pydantic-модели)

Невалидная запись отбрасывается с диагностикой, остальные записи и сервис
сохраняются. Security-инвариант `path` для internal/core проверяется всегда.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Имя сервиса: regex контракта (Приложение B, schema manifest-routing.schema.json).
SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# Закрытый enum типов routing (ADR-008 §1).
KNOWN_ROUTE_TYPES = frozenset({"domain", "subfolder", "port", "path", "auto_subdomain"})
# internal и core — internal-эквивалентные видимости (path для них запрещён).
INTERNAL_VISIBILITIES = frozenset({"internal", "core"})
# Закрытый набор значений visibility в service.yml (core — internal-эквивалент).
VALID_VISIBILITIES = frozenset({"public", "internal", "core"})
DEFAULT_AUTO_SUBDOMAIN_BASE = "apps.urfu.online"

# Типы записей, которым обязателен container_name (port — опционален).
ROUTE_TYPES_REQUIRING_CONTAINER = frozenset(
    {"domain", "subfolder", "path", "auto_subdomain"}
)

# Маркеры невалидных манифестов (паритет с CLI manifest_contract.ISSUE_*).
ISSUE_INVALID_YAML = "invalid-yaml"
ISSUE_INVALID_NAME = "invalid-name"
ISSUE_INVALID_VISIBILITY = "invalid-visibility"
ISSUE_INVALID_ROUTING = "invalid-routing"

# Коды диагностик (стабильные строки; ADR-008 §6, §3.3.4 tech spec).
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

#: Канонические поля routing-записи (порядок не важен, набор фиксирован).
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


@dataclass(frozen=True)
class Diagnostic:
    """Структурная диагностика routing-контракта (код + деталь + уровень)."""

    code: str
    detail: str
    level: str = "warning"


@dataclass(frozen=True)
class NormalizeResult:
    """Результат нормализации и валидации routing манифеста.

    ``data`` — копия исходного манифеста с effective visibility и
    каноническим списком routing (dicts); ``routing`` — канонические записи;
    ``routing_present``/``routing_none`` различают забытое поле, пустой список
    и осознанное ``routing: none``; ``diagnostics`` — коды/детали для логов и
    parity-теста Master↔CLI.
    """

    data: dict
    visibility: str
    routing: list[dict]
    routing_present: bool
    routing_none: bool
    diagnostics: list[Diagnostic]
    issue_code: Optional[str] = None
    issue_detail: Optional[str] = None


class ManifestRejected(ValueError):
    """Манифест отвергнут контрактом (invalid-name/visibility/yaml/routing)."""

    def __init__(self, issue_code: str, detail: str = "") -> None:
        super().__init__(f"{issue_code}: {detail}" if detail else issue_code)
        self.issue_code = issue_code
        self.detail = detail


def is_internal_visibility(visibility: Optional[str]) -> bool:
    """True для internal-эквивалентных видимостей (``internal``, ``core``)."""
    return visibility in INTERNAL_VISIBILITIES


def visibility_class(visibility: Optional[str]) -> str:
    """Нормализует видимость до класса для сравнения YAML↔каталог.

    ``core`` — internal-эквивалент; отсутствие значения трактуется как
    дефолт модели (``internal``).
    """
    if visibility is None:
        return "internal"
    return "internal" if visibility in INTERNAL_VISIBILITIES else visibility


def _diag(
    target: Optional[list[Diagnostic]],
    code: str,
    detail: str,
    *,
    level: str = "warning",
) -> None:
    """Добавить диагностику в коллектор (если он передан)."""
    if target is not None:
        target.append(Diagnostic(code=code, detail=detail, level=level))


def _parse_port(value: Any) -> tuple[Optional[int], bool]:
    """``port``/``internal_port``: int (не bool) или цифровая строка."""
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
    entry: dict,
    *,
    service_name: Optional[str],
    diagnostics: Optional[list[Diagnostic]],
) -> Optional[dict]:
    """Структурная нормализация одной записи после legacy-шагов.

    Возвращает канонический dict или None (диагностика ``routing-entry``).
    """
    explicit_type = entry.get("type")
    rtype = explicit_type
    canonical: dict[str, Any] = {field: None for field in CANONICAL_ENTRY_FIELDS}
    canonical["type"] = rtype
    invalid = False

    for field in _STRING_FIELDS:
        value = entry.get(field)
        if value is not None and not isinstance(value, str):
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"поле {field} routing-записи должно быть строкой, получено "
                f"{type(value).__name__!r} — запись пропущена",
            )
            invalid = True
            break
        canonical[field] = value
    if invalid:
        return None

    port, port_ok = _parse_port(entry.get("port"))
    if not port_ok:
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"поле port routing-записи должно быть целым числом, получено "
            f"{entry.get('port')!r} — запись пропущена",
        )
        return None
    canonical["port"] = port

    internal_port_raw, internal_ok = _parse_port(entry.get("internal_port"))
    if not internal_ok:
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"поле internal_port routing-записи должно быть целым числом, получено "
            f"{entry.get('internal_port')!r} — запись пропущена",
        )
        return None
    internal_port = 8000 if internal_port_raw is None else internal_port_raw
    if not (1 <= internal_port <= 65535):
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"internal_port routing-записи должен быть в диапазоне 1..65535 "
            f"(получено {internal_port!r}) — запись пропущена",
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
            f"поле strip_prefix routing-записи должно быть логическим, получено "
            f"{type(strip_prefix_raw).__name__!r} — запись пропущена",
        )
        return None
    canonical["strip_prefix"] = strip_prefix_raw

    if rtype == "subfolder" and canonical["path"] is None:
        canonical["path"] = f"/{service_name}" if service_name else "/"
    if rtype == "auto_subdomain" and canonical["base_domain"] is None:
        canonical["base_domain"] = DEFAULT_AUTO_SUBDOMAIN_BASE
    return canonical


def normalize_routing_entries(
    routing,
    *,
    effective_visibility: str,
    service_name: Optional[str],
    diagnostics: Optional[list[Diagnostic]] = None,
) -> list[dict]:
    """Нормализация routing-записей до Pydantic-валидации (ADR-008 §2).

    Правила:
    - запись без ``type`` + ``auto_subdomain: true`` → ``type: auto_subdomain``,
      ``auto_subdomain_base`` → ``base_domain`` (если ``base_domain`` не задан);
    - запись без ``type`` + ``auto_subdomain: false`` → warning + skip;
    - запись без ``type`` и без legacy-флага → warning + skip (unknown type);
    - запись с явным ``type``: legacy-поля не меняют тип; для
      ``type: auto_subdomain`` без ``base_domain`` ``auto_subdomain_base`` —
      допустимый alias, остальные legacy-поля игнорируются с warning;
    - неизвестный ``type`` (в т.ч. с ``auto_subdomain: true``) → warning + skip;
    - non-dict запись → warning + skip;
    - структурно невалидные поля записи → warning + skip.

    Возвращает список канонических dict (без cross-field валидации).
    """
    if routing is None or routing == "":
        return []
    if isinstance(routing, str) and routing.strip().lower() == "none":
        return []
    if not isinstance(routing, (list, tuple)):
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"routing должен быть списком записей, получено {type(routing).__name__!r} — "
            "routing пропущен",
        )
        return []

    normalized: list[dict] = []
    for item in routing:
        if isinstance(item, dict):
            entry = dict(item)
        elif hasattr(item, "dict") and callable(item.dict):  # RoutingConfigModel
            entry = dict(item.dict())
        else:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"routing-запись должна быть объектом, получено "
                f"{type(item).__name__!r} — запись пропущена",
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
                    "routing-запись без type с auto_subdomain: false не задаёт тип "
                    "маршрута — запись пропущена",
                )
                continue
            else:
                _diag(
                    diagnostics,
                    DIAG_UNKNOWN_ROUTE_TYPE,
                    f"неизвестный type маршрута {explicit_type!r} — маршрут пропущен",
                )
                continue
        else:
            if explicit_type not in KNOWN_ROUTE_TYPES:
                # M2: неизвестный type всегда skip, независимо от auto_subdomain.
                _diag(
                    diagnostics,
                    DIAG_UNKNOWN_ROUTE_TYPE,
                    f"неизвестный type маршрута {explicit_type!r} — маршрут пропущен",
                )
                continue

            ignored_legacy: list[str] = []
            if has_legacy_flag:
                # type: auto_subdomain + auto_subdomain: true — валидная каноническая
                # запись, legacy-поле игнорируется молча; для остальных типов — warning.
                if not (explicit_type == "auto_subdomain" and entry.get("auto_subdomain") is True):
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
                    f"legacy-поля {', '.join(ignored_legacy)} игнорируются при явном "
                    f"type {explicit_type!r}",
                )
            entry.pop("auto_subdomain", None)
            entry.pop("auto_subdomain_base", None)

        canonical = _canonical_entry(
            entry,
            service_name=service_name,
            diagnostics=diagnostics,
        )
        if canonical is not None:
            normalized.append(canonical)
    return normalized


def _is_path_prefix(prefix: str, candidate: str) -> bool:
    """True, если ``prefix`` — сегментный префикс ``candidate`` (не равны)."""
    return candidate != prefix and candidate.startswith(f"{prefix}/")


def validate_routing_entries(
    entries: list[dict],
    *,
    effective_visibility: str,
    service_name: Optional[str],
    diagnostics: Optional[list[Diagnostic]] = None,
) -> list[dict]:
    """Полный cross-field набор правил routing против effective visibility.

    - domain: непустой ``domain``, дубли ``domain`` запрещены;
    - subfolder: непустой ``base_domain``, ``path`` — ``/prefix`` без хвостового
      ``/``, дубли ``(base_domain, path)`` запрещены;
    - port: ``port`` 1..65535, дубли ``port`` запрещены, ``container_name``
      опционален;
    - auto_subdomain: непустой ``base_domain``, дубли ``base_domain`` запрещены,
      ``domain``/``path`` не используются (warning + очистка);
    - path: запрещён при effective visibility internal/core; требует ``domain``
      и парный ``domain``-маршрут в этом же манифесте; ``path`` — ``/prefix``
      без хвостового ``/``; дубли ``(domain, path)`` запрещены; вложенные/
      перекрывающиеся префиксы → warning ``manifest/path-shadow`` (запись
      сохраняется, first-match-wins).

    Невалидные записи отбрасываются с диагностикой; порядок валидных записей
    сохраняется.
    """
    kept: list[Optional[dict]] = [entry for entry in entries]
    internal = is_internal_visibility(effective_visibility)
    seen: dict[str, set] = {
        "domain": set(),
        "subfolder": set(),
        "port": set(),
        "auto_subdomain": set(),
        "path": set(),
    }
    domain_routes: set[str] = set()

    # 1) Не-path типы: проверка обязательных полей и дублей.
    for index, entry in enumerate(entries):
        rtype = entry.get("type")
        if rtype == "path":
            continue
        key: Any
        if rtype == "domain":
            domain = entry.get("domain")
            if not isinstance(domain, str) or not domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    f"domain-маршрут не указывает domain — запись пропущена",
                )
                kept[index] = None
                continue
            key = domain
        elif rtype == "subfolder":
            base_domain = entry.get("base_domain")
            if not isinstance(base_domain, str) or not base_domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "subfolder-маршрут не указывает base_domain — запись пропущена",
                )
                kept[index] = None
                continue
            path = entry.get("path")
            if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "path в subfolder-маршруте должен начинаться с / "
                    f"и не заканчиваться им (получено {path!r}) — запись пропущена",
                )
                kept[index] = None
                continue
            key = (base_domain, path)
        elif rtype == "port":
            port = entry.get("port")
            if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "port-маршрут должен указывать port в диапазоне 1..65535 — "
                    "запись пропущена",
                )
                kept[index] = None
                continue
            key = port
        elif rtype == "auto_subdomain":
            base_domain = entry.get("base_domain")
            if not isinstance(base_domain, str) or not base_domain.strip():
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "auto_subdomain-маршрут не указывает base_domain — запись пропущена",
                )
                kept[index] = None
                continue
            if entry.get("domain") is not None or entry.get("path") is not None:
                _diag(
                    diagnostics,
                    DIAG_ROUTING_ENTRY,
                    "поля domain/path не используются для type: auto_subdomain — "
                    "поля игнорируются",
                )
                entry["domain"] = None
                entry["path"] = None
            key = base_domain
        else:
            # Защита от неожиданного типа (нормализатор уже отфильтровал).
            kept[index] = None
            continue

        if key in seen[rtype]:
            if rtype == "subfolder":
                detail = (
                    f"дублирующийся subfolder-маршрут {key[1]} для base_domain "
                    f"{key[0]} — запись пропущена"
                )
            else:
                detail = (
                    f"дублирующийся {rtype}-маршрут {key!r} — запись пропущена"
                )
            _diag(diagnostics, DIAG_ROUTING_ENTRY, detail)
            kept[index] = None
            continue
        seen[rtype].add(key)
        if rtype == "domain":
            domain_routes.add(entry["domain"])

    # 2) Path-маршруты: security-инвариант internal/core, композиция и дубли.
    accepted_paths: dict[str, list[tuple[int, str]]] = {}
    for index, entry in enumerate(entries):
        if entry.get("type") != "path":
            continue
        path = entry.get("path")
        if internal:
            _diag(
                diagnostics,
                DIAG_PATH_FOR_INTERNAL,
                f"type: path {path!r} запрещён при effective visibility "
                f"{effective_visibility!r} (handle-маршруты обходят IP-ограничения "
                "internal_only) — запись пропущена",
                level="error",
            )
            kept[index] = None
            continue
        domain = entry.get("domain")
        if not isinstance(domain, str) or not domain.strip():
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path-маршрут {path!r} должен указывать domain — запись пропущена",
            )
            kept[index] = None
            continue
        if domain not in domain_routes:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path-маршрут {path!r} — домен {domain} "
                "не имеет domain-маршрута в этом манифесте — запись пропущена",
            )
            kept[index] = None
            continue
        if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"path в path-маршруте должен начинаться с / "
                f"и не заканчиваться им (получено {path!r}) — "
                "запись пропущена",
            )
            kept[index] = None
            continue
        key = (domain, path)
        if key in seen["path"]:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"дублирующийся path-маршрут {path} для домена {domain} — "
                "запись пропущена",
            )
            kept[index] = None
            continue
        seen["path"].add(key)
        accepted_paths.setdefault(domain, []).append((index, path))

    # 3) Path-shadow: вложенные/перекрывающиеся префиксы — warning без отбрасывания.
    for domain, paths in accepted_paths.items():
        for first in range(len(paths)):
            for second in range(first + 1, len(paths)):
                _, path_a = paths[first]
                _, path_b = paths[second]
                if _is_path_prefix(path_a, path_b):
                    _diag(
                        diagnostics,
                        DIAG_PATH_SHADOW,
                        f"path-маршрут {path_b!r} перекрывается с {path_a!r} "
                        f"для домена {domain} — действует first-match-wins",
                    )
                elif _is_path_prefix(path_b, path_a):
                    _diag(
                        diagnostics,
                        DIAG_PATH_SHADOW,
                        f"path-маршрут {path_a!r} перекрывается с {path_b!r} "
                        f"для домена {domain} — действует first-match-wins",
                    )

    return [entry for entry in kept if entry is not None]


def _check_required_entry_fields(
    entries: list[dict],
    diagnostics: Optional[list[Diagnostic]],
) -> None:
    """Проверить type-specific обязательные поля канонических записей.

    ``container_name`` обязателен для domain/subfolder/path/auto_subdomain
    (для port опционален — fallback host.docker.internal); ``internal_port``
    должен быть задан. Нарушение — диагностика ``manifest/routing-entry``
    (уровень error, запись сохраняется — паритет с CLI validators/manifest).
    """
    for index, entry in enumerate(entries):
        missing: list[str] = []
        if (
            entry.get("type") in ROUTE_TYPES_REQUIRING_CONTAINER
            and not entry.get("container_name")
        ):
            missing.append("container_name")
        if entry.get("internal_port") is None:
            missing.append("internal_port")
        if missing:
            _diag(
                diagnostics,
                DIAG_ROUTING_ENTRY,
                f"routing[{index}]: не задано поле {', '.join(missing)}",
                level="error",
            )


def _check_health_endpoint(
    health: Any,
    diagnostics: Optional[list[Diagnostic]],
) -> None:
    """Проверить ``health.endpoint``: путь должен начинаться с ``/``.

    Несоответствие — warning ``manifest/health-endpoint`` (паритет с CLI).
    """
    if not isinstance(health, dict):
        return
    endpoint = health.get("endpoint")
    if isinstance(endpoint, str) and not endpoint.startswith("/"):
        _diag(
            diagnostics,
            DIAG_HEALTH_ENDPOINT,
            f"health.endpoint={endpoint!r} не является путём (ожидается /…)",
        )


def normalize_routing(
    routing,
    *,
    effective_visibility: str,
    service_name: Optional[str],
    diagnostics: Optional[list[Diagnostic]] = None,
) -> tuple[list[dict], bool, bool]:
    """Полный конвейер routing → ``(entries, routing_present, routing_none)``.

    Три состояния поля ``routing`` (ADR-008 §1): отсутствует/пусто → warning
    ``manifest/routing``; строка ``none`` → note ``manifest/routing`` (валидный
    порт-сервис); список → нормализация + cross-field валидация.
    """
    routing_present = False
    routing_none = False
    if routing is None or routing == "":
        _diag(
            diagnostics,
            DIAG_ROUTING,
            "поле routing отсутствует: если сервис без HTTP-роутинга — задайте routing: none",
        )
        raw_entries: list = []
    elif isinstance(routing, str) and routing.strip().lower() == "none":
        routing_present = True
        routing_none = True
        _diag(
            diagnostics,
            DIAG_ROUTING,
            "routing: none — порт-сервис, HTTP-роутинга нет",
            level="note",
        )
        raw_entries = []
        return [], routing_present, routing_none
    elif isinstance(routing, list):
        routing_present = True
        raw_entries = routing
        if not raw_entries:
            _diag(
                diagnostics,
                DIAG_ROUTING,
                "секция routing пуста: если сервис без HTTP-роутинга — задайте routing: none",
            )
    else:
        routing_present = True
        _diag(
            diagnostics,
            DIAG_ROUTING_ENTRY,
            f"routing должен быть списком записей, получено {type(routing).__name__!r} — "
            "routing пропущен",
        )
        raw_entries = []

    entries = normalize_routing_entries(
        raw_entries,
        effective_visibility=effective_visibility,
        service_name=service_name,
        diagnostics=diagnostics,
    )
    entries = validate_routing_entries(
        entries,
        effective_visibility=effective_visibility,
        service_name=service_name,
        diagnostics=diagnostics,
    )
    _check_required_entry_fields(entries, diagnostics)
    return entries, routing_present, routing_none


def normalize_manifest(
    data: Any,
    *,
    layout_visibility: str,
    service_ref: str = "<unknown>",
    service_name: Optional[str] = None,
    diagnostics: Optional[list[Diagnostic]] = None,
) -> NormalizeResult:
    """Нормализовать сырой dict манифеста с effective visibility (ADR-008 §3).

    Effective visibility задаётся только раскладкой каталога и записывается в
    данные до валидации. ``visibility`` из service.yml — декларация:
    расхождение фиксируется диагностикой ``manifest/visibility-dir``
    (``core`` и ``internal`` не расходятся).
    """
    collected: list[Diagnostic] = [] if diagnostics is None else diagnostics
    if not isinstance(data, dict):
        detail = (
            "not-mapping: манифест должен быть объектом, получено "
            f"{type(data).__name__!r}"
        )
        _diag(collected, DIAG_INVALID_YAML, detail, level="error")
        return NormalizeResult(
            data={},
            visibility=layout_visibility,
            routing=[],
            routing_present=False,
            routing_none=False,
            diagnostics=collected,
            issue_code=ISSUE_INVALID_YAML,
            issue_detail=detail,
        )

    raw = data
    normalized = dict(raw)
    raw_name = normalized.get("name")
    if not isinstance(raw_name, str) or not SERVICE_NAME_RE.fullmatch(raw_name):
        detail = (
            "поле name отсутствует или не проходит правила имени "
            f"(получено {raw_name!r})"
        )
        _diag(collected, DIAG_INVALID_NAME, detail, level="error")
        return NormalizeResult(
            data=normalized,
            visibility=layout_visibility,
            routing=[],
            routing_present=False,
            routing_none=False,
            diagnostics=collected,
            issue_code=ISSUE_INVALID_NAME,
            issue_detail=detail,
        )

    declared_visibility = normalized.get("visibility")
    if not isinstance(declared_visibility, str) or declared_visibility not in VALID_VISIBILITIES:
        detail = (
            "поле visibility отсутствует или вне закрытого набора "
            f"(получено {declared_visibility!r})"
        )
        _diag(collected, DIAG_INVALID_VISIBILITY, detail, level="error")
        return NormalizeResult(
            data=normalized,
            visibility=layout_visibility,
            routing=[],
            routing_present=False,
            routing_none=False,
            diagnostics=collected,
            issue_code=ISSUE_INVALID_VISIBILITY,
            issue_detail=detail,
        )

    name = service_name if service_name is not None else raw_name
    effective_visibility = layout_visibility
    if visibility_class(declared_visibility) != visibility_class(effective_visibility):
        _diag(
            collected,
            DIAG_VISIBILITY_DIR,
            f"visibility: {declared_visibility!r} в манифесте расходится с раскладкой "
            f"каталога {service_ref} (effective visibility: {effective_visibility!r}) — "
            "действует effective visibility",
        )
    normalized["visibility"] = effective_visibility

    entries, routing_present, routing_none = normalize_routing(
        raw.get("routing"),
        effective_visibility=effective_visibility,
        service_name=name,
        diagnostics=collected,
    )
    normalized["routing"] = entries
    _check_health_endpoint(raw.get("health"), collected)
    return NormalizeResult(
        data=normalized,
        visibility=effective_visibility,
        routing=entries,
        routing_present=routing_present,
        routing_none=routing_none,
        diagnostics=collected,
    )
