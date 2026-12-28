"""Проверки ``caddy/*`` (§3.4, §15.2 tech spec P2).

Чистые функции: вход — уже разобранные маршруты ``CaddyRoute[]`` (T7) и каталог
сервисов ``ServiceRef[]``; I/O запрещён (§14 п.7 tech spec P2). URL из caddy
никогда не вычисляются (§4.4) — маршруты участвуют только в проверках.

``services`` используется только для атрибуции finding'а сервису по имени
файла ``conf.d`` (конвенция master: ``<service>.caddy``,
``<service>_<domain>.caddy``, ``<service>_auto.caddy``, ``<service>_port.caddy``)
— при неоднозначности ``service=None``; на срабатывание проверок не влияет.
Общие файлы ``_subfolder_<domain>.caddy`` не атрибутируются.

Check-id и уровни — реестр :mod:`apps_platform.core.validators` (§3.4).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from apps_platform.core.models import CaddyRoute, CaddyRouteKind, Finding, FixSuggestion, ServiceRef
from apps_platform.core.validators import make_finding

#: Расширение файлов конфигурации Caddy в ``conf.d`` (§5.1 tech spec P2).
CADDY_SUFFIX: Final[str] = ".caddy"


def check(routes: Sequence[CaddyRoute], services: Sequence[ServiceRef]) -> list[Finding]:
    """Проверить маршруты Caddy → ``Finding[]`` (§15.2 tech spec P2).

    Проверки (уровни — реестр §3.4):

    - ``caddy/duplicate-domain`` (error): домен+путь объявлены более чем одним
      маршрутом (дубли site-блоков и handle-путей в ``conf.d``); fix нет.
    - ``caddy/orphan-route`` (warning): у proxy-маршрута нет бэкенда —
      ``upstream`` пуст (``reverse_proxy`` не найден); fix — добавить бэкенд
      или удалить маршрут (текстом, без команд).

    Synthetic site (``CaddyRoute.kind == synthetic_site``) не считается
    proxy-маршрутом и не участвует ни в ``caddy/orphan-route``, ни в
    ``caddy/duplicate-domain`` (M7: ложный orphan на ``_subfolder_*.caddy``).

    Args:
        routes: маршруты из ``conf.d`` (§5.1 tech spec P2).
        services: каталог сервисов — для атрибуции finding'ов.
    """
    findings: list[Finding] = []
    proxy_routes = [route for route in routes if route.kind is CaddyRouteKind.PROXY_ROUTE]

    grouped: dict[tuple[str, str], list[CaddyRoute]] = {}
    for route in proxy_routes:
        grouped.setdefault((route.domain, _normalized_path(route)), []).append(route)

    for (domain, path), group in grouped.items():
        if len(group) > 1:
            sources = ", ".join(dict.fromkeys(_source_label(route) for route in group))
            findings.append(
                make_finding(
                    "caddy/duplicate-domain",
                    object=domain,
                    message=(
                        f"домен {domain!r} (path {path!r}) объявлен повторно: маршрутов {len(group)}, файлы: {sources}"
                    ),
                    service=_attributed_service(group, services),
                )
            )

    for route in proxy_routes:
        if not route.upstream.strip():
            findings.append(
                make_finding(
                    "caddy/orphan-route",
                    object=_route_label(route),
                    message=f"маршрут {_route_label(route)!r} без бэкенда (reverse_proxy не найден)",
                    service=_attributed_service([route], services),
                    fix=FixSuggestion(
                        description="добавьте reverse_proxy на контейнер сервиса или удалите маршрут из conf.d"
                    ),
                )
            )
    return findings


def _normalized_path(route: CaddyRoute) -> str:
    """Путь маршрута для сравнения: пустой путь — корень сайта ``/``."""
    return route.path or "/"


def _route_label(route: CaddyRoute) -> str:
    """Человекочитаемая метка маршрута: ``домен + path`` (пустой path опускается)."""
    return f"{route.domain}{route.path}"


def _source_label(route: CaddyRoute) -> str:
    """Имя файла-источника маршрута для сообщения (``conf.d`` может быть не задан)."""
    return route.source_file.name if route.source_file is not None else "неизвестный файл"


def _attributed_service(routes: Sequence[CaddyRoute], services: Sequence[ServiceRef]) -> ServiceRef | None:
    """Атрибутировать маршруты сервису по имени файла ``conf.d`` (эвристика).

    Совпадением считается ``<service.name>.caddy`` или ``<service.name>_*.caddy``;
    выбирается самое длинное имя (наиболее специфичное). Если маршруты указывают
    на разные сервисы или совпадений нет — ``None`` (честная неопределённость).
    """
    names = {name for route in routes if (name := _service_name_for_route(route, services)) is not None}
    if len(names) != 1:
        return None
    target = names.pop()
    return next((service for service in services if service.name == target), None)


def _service_name_for_route(route: CaddyRoute, services: Sequence[ServiceRef]) -> str | None:
    """Имя сервиса, которому принадлежит файл маршрута, или None."""
    if route.source_file is None:
        return None
    filename = route.source_file.name
    if not filename.endswith(CADDY_SUFFIX):
        return None
    base = filename[: -len(CADDY_SUFFIX)]
    candidates = [service.name for service in services if base == service.name or base.startswith(f"{service.name}_")]
    if not candidates:
        return None
    return max(candidates, key=len)
