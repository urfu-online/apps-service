"""Чистый парсер конфигурации Caddy (``conf.d/*.caddy``) — домен P2 (T5).

Чистый парсер перенесён из ``caddy_parser`` (§10.5): логика
``parse_caddy_config`` (балансировка скобок, site-блоки, ``handle``-блоки,
``reverse_proxy``) скопирована в доменный слой без I/O — вход только текст
(§14 tech spec P2; ``core/`` без файлов, процессов, Typer/Rich/docker).
v1-модуль ``apps_platform/caddy_parser.py`` не изменялся.

URL из маршрутов **не вычисляются никогда** — владельцы правила: §4.4
(колонка URL только из манифеста). Назначение маршрутов в P2 — проверки
``caddy/duplicate-domain`` и ``caddy/orphan-route`` (T8).

Отличия от v1 — закрытие регрессии §11.6.3² (URL-мусор ``https://tls``,
``https://@sentry``, ``https://apps.openedu.urfu.ru@sentry``):

- метка сайта принимается только как домен (с точкой; wildcard/порт — тоже)
  или порт ``:443``: блоки директив (``tls {``, ``route {``), named matchers
  (``@sentry {``) и строки вида ``https://…`` маршрутами не становятся —
  у v1 метка ``tls``/``@sentry`` превращалась в «домен»;
- ``handle @matcher`` получает путь из директивы ``path`` самого матчера
  (прод-шаблон ``subfolder.caddy.j2``), а не литеральный ``@matcher``: у v1
  ``handle @sentry`` давал path ``@sentry`` и URL ``https://…@sentry``.

Ограничения (перенесены из v1): один site label на строке; директивы
``route``/``handle_path`` и сложные конструкции Caddyfile не разбираются.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import CaddyRoute, CaddyRouteKind, CaddyRouteOrigin

#: Начало site-блока: одна метка и открывающая скобка (перенесено из ``caddy_parser``).
_SITE_START_RE = re.compile(r"^\s*([^\s{]+)\s*\{")

#: Начало ``handle``-блока: ``handle {`` / ``handle /path/* {`` / ``handle @matcher {``.
_HANDLE_START_RE = re.compile(r"^\s*handle(?:\s+([^\s{]+))?\s*\{")

#: ``reverse_proxy`` с бэкендом: ``http://``-префикс отбрасывается (как в v1).
_REVERSE_PROXY_RE = re.compile(r"\breverse_proxy\s+(?:http://)?([^\s]+)")

#: Имя named matcher: ``@name`` (блок ``@name {`` — не site и не маршрут).
_MATCHER_NAME_RE = re.compile(r"^@[^{\s]+$")

#: Директива ``path`` внутри matcher-блока: первый аргумент — путь маршрута.
_PATH_DIRECTIVE_RE = re.compile(r"^\s*path\s+(\S+)")

#: Доменная метка: буквы/цифры/подчёркивания/дефисы (перенесено для site-валидации).
_HOST_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?"

#: Метка сайта Caddy: домен (обязательна точка; wildcard/порт опциональны) или порт ``:443``.
_SITE_ADDRESS_RE = re.compile(rf"^(?::\d{{1,5}}|(?:\*\.)?{_HOST_LABEL}(?:\.{_HOST_LABEL})+(?::\d{{1,5}})?)$")


@dataclass
class _Route:
    """Промежуточная запись маршрута (мутируемая; v1 дописывала ``backend``)."""

    domain: str
    path: str
    upstream: str = ""
    origin: CaddyRouteOrigin = CaddyRouteOrigin.MANUAL
    kind: CaddyRouteKind = CaddyRouteKind.PROXY_ROUTE


@dataclass
class _Block:
    """Контекст блока на стеке скобок (перенесён из стека ``caddy_parser``)."""

    kind: str  # "site" | "handle" | "matcher" | "other"
    domain: str | None = None
    path: str | None = None
    name: str | None = None
    paths: list[str] = field(default_factory=list)
    route_index: int | None = None
    has_handle: bool = False
    direct_proxy: bool = False


def parse_caddy_text(text: str) -> list[CaddyRoute]:
    """Разобрать текст одного конфига Caddy → маршруты (``source_file=None``).

    Чистая функция над строками (перенос логики ``parse_caddy_config``, §10.5):
    файлы не читаются — ``source_file`` заполняет адаптер ``sources/caddy.py``.

    Возвращает маршрут на каждый site-блок (``path=""``) и на каждый
    ``handle`` с определяемым путём (``handle /path/*`` — путь как есть;
    ``handle @matcher`` — путь из ``path``-директивы матчера). Повторные
    объявления одного домена/пути сохраняются как есть — дубли проверяет
    ``caddy/duplicate-domain`` (T8), здесь ничего не схлопывается.

    Args:
        text: содержимое ``.caddy``-файла (или его фрагмента).
    """
    routes: list[_Route] = []
    #: Имя matcher → первый ``path``-аргумент (упрощение v1: scope — весь файл).
    matchers: dict[str, str] = {}
    lines = text.splitlines()
    #: Generated-файлы Master несут заголовок ``# Generated:`` (M7 origin).
    file_origin = (
        CaddyRouteOrigin.GENERATED
        if any(line.strip().startswith("# Generated") for line in lines)
        else CaddyRouteOrigin.MANUAL
    )

    def current_site(stack: list[_Block]) -> _Block | None:
        for ctx in reversed(stack):
            if ctx.kind == "site":
                return ctx
        return None

    def current_domain(stack: list[_Block]) -> str | None:
        for ctx in reversed(stack):
            if ctx.kind == "site":
                return ctx.domain
        return None

    def current_handle_path(stack: list[_Block]) -> str | None:
        for ctx in reversed(stack):
            if ctx.kind == "handle":
                return ctx.path
        return None

    def set_backend_for_last_route(*, domain: str, path: str | None, backend: str) -> None:
        # Ищем последнюю запись домена/подпапки и дописываем backend (как в v1).
        for entry in reversed(routes):
            if path is None and entry.path == "" and entry.domain == domain:
                entry.upstream = backend
                return
            if path is not None and entry.path == path and entry.domain == domain:
                entry.upstream = backend
                return

    stack: list[_Block] = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith(("#", "import ")):
            continue

        # Сколько скобок на строке — для балансировки вложенных блоков.
        open_braces = line.count("{")
        close_braces = line.count("}")
        pushed = 0

        # path-директива matcher-блока: запоминаем путь для ``handle @matcher``.
        path_match = _PATH_DIRECTIVE_RE.match(line)
        if path_match:
            for ctx in reversed(stack):
                if ctx.kind == "matcher":
                    if ctx.name and ctx.name not in matchers:
                        matchers[ctx.name] = path_match.group(1)
                    break

        # handle { ... } / handle /path/* { ... } / handle @matcher { ... }
        handle_match = _HANDLE_START_RE.match(line)
        if handle_match and open_braces:
            arg = handle_match.group(1)
            if arg is not None and not arg.startswith("@"):
                handle_path: str | None = arg
            else:
                handle_path = matchers.get(arg) if arg is not None else None
            site = current_site(stack)
            if site is not None:
                site.has_handle = True
            stack.append(_Block(kind="handle", path=handle_path))
            pushed += 1

            domain = current_domain(stack)
            if domain and handle_path:
                routes.append(
                    _Route(
                        domain=domain,
                        path=handle_path,
                        origin=file_origin,
                        kind=CaddyRouteKind.PROXY_ROUTE,
                    )
                )

        # site-блок: example.com { ... } / :443 { ... }; всё прочее — не сайт.
        site_match = _SITE_START_RE.match(line)
        if site_match and open_braces and not handle_match:
            label = site_match.group(1)
            if _MATCHER_NAME_RE.match(label):
                stack.append(_Block(kind="matcher", name=label))
                pushed += 1
            elif _SITE_ADDRESS_RE.match(label):
                route_index = len(routes)
                routes.append(_Route(domain=label, path="", origin=file_origin))
                stack.append(_Block(kind="site", domain=label, route_index=route_index))
                pushed += 1

        # Если открыли "анонимные" блоки (tls {, route {, log { и т.п.) — учитываем их в стеке.
        for _ in range(max(open_braces - pushed, 0)):
            stack.append(_Block(kind="other"))

        # reverse_proxy — привязываем к ближайшему site/handle в стеке.
        proxy_match = _REVERSE_PROXY_RE.search(line)
        if proxy_match:
            domain = current_domain(stack)
            if domain:
                handle_path = current_handle_path(stack)
                set_backend_for_last_route(
                    domain=domain,
                    path=handle_path,
                    backend=proxy_match.group(1),
                )
                if handle_path is None:
                    site = current_site(stack)
                    if site is not None:
                        site.direct_proxy = True

        # Закрываем блоки; synthetic site — site-блок без собственного
        # reverse_proxy, но с handle-маршрутами (fallback respond 404, M7).
        for _ in range(min(close_braces, len(stack))):
            block = stack.pop()
            if block.kind == "site" and block.route_index is not None and block.has_handle and not block.direct_proxy:
                site_route = routes[block.route_index]
                site_route.kind = CaddyRouteKind.SYNTHETIC_SITE
                site_route.origin = CaddyRouteOrigin.SYNTHETIC

    return [
        CaddyRoute(
            domain=route.domain,
            path=route.path,
            upstream=route.upstream,
            origin=route.origin,
            kind=route.kind,
        )
        for route in routes
    ]
