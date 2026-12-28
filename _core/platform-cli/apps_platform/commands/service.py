"""Команда ``platform2 service list`` — офлайн-каталог сервисов (T10, P2).

Пара «тонкий Typer-обработчик + use case» (§5.2 tech spec P2):

- :class:`ListServicesUseCase` — только файловая система (порт
  ``ServiceDiscovery``/``FilesystemDiscovery``, T3): имя, VIS, роутинг, URL из
  манифеста. Docker/Caddy/Master не вызываются — каталог быстрый и офлайн
  (§4.7). URL и метки роутинга вычисляются **только из ``service.yml``**
  (правило §4.4, регрессии ²/⁴: мусор caddy недостижим, ``routing: none`` →
  «(порт-сервис, HTTP-роутинга нет)»).
- Рендер каталога (text/json, схема §7) — чистые функции без печати, временно
  живут здесь до переноса в ``ui/renderers`` (T11); запись в потоки — только
  ``cli.py`` (ADR-003).
- ``register`` — регистрация группы ``service`` на приложении composition
  root; ``Ctx`` собирается лениво фабрикой ``make_ctx`` (без конфига при
  импорте/``--help``).

Печати в модуле нет; use case возвращает ``ServiceCatalog`` без вывода.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import typer

from apps_platform.core.models import (
    CatalogEntry,
    DeadlinePolicy,
    ExecutionContext,
    RoutingEntry,
    ServiceCatalog,
    Visibility,
)
from apps_platform.core.ports import ServiceDiscovery
from apps_platform.ui.renderers import RenderedOut, RendererRegistry

if TYPE_CHECKING:
    from apps_platform.cli import Ctx
    from apps_platform.ui.console import ColorPolicy

#: Заголовки таблицы каталога (§8: имя, VIS, роутинг/URL — колонка §4.4).
_TABLE_HEADER: tuple[str, str, str] = ("SERVICE", "VIS", "ROUTING / URL")

#: Опция ``--visibility`` (§6) — синглтон для обработчика (B008).
_VISIBILITY_OPTION = typer.Option(
    None,
    "--visibility",
    help="Фильтр по видимости сервиса: public / internal / core.",
)

#: Формат рендера каталога (см. ``ui.renderers.RenderFormat``).
CatalogFormat = Literal["text", "json"]


class ListServicesUseCase:
    """Офлайн-каталог ``platform2 service list`` (§4.7, §5.2): без вывода.

    Вход — visibility-фильтр; выход — ``ServiceCatalog`` (JSON §7.2
    «офлайн-каталог»). ``path`` записей — относительно ``root`` (JSON §7:
    ``"path": "services/public/api"``); без ``root`` пути остаются как есть.
    """

    def __init__(
        self,
        discovery: ServiceDiscovery,
        *,
        root: Path | None = None,
        deadline_policy: DeadlinePolicy | None = None,
    ) -> None:
        """Use case над портом ``ServiceDiscovery``; ``root`` — для путей §7."""
        self._discovery = discovery
        self._root = root
        self._deadline_policy = deadline_policy if deadline_policy is not None else DeadlinePolicy()

    def run(self, *, visibility: Visibility | None = None) -> ServiceCatalog:
        """Каталог сервисов, опционально отфильтрованный по ``visibility``.

        ``ExecutionContext`` создаётся в начале use case до любых FS-операций
        (ADR-007 §4).

        Raises:
            PlatformError: ``config_not_found`` (exit 3) — ФС обязательна для
                ``list`` (матрица §9).
        """
        exec_ctx = ExecutionContext(deadline=self._deadline_policy.new_deadline())
        catalog = self._discovery.catalog(exec_ctx)
        entries = [
            self._relative(entry) for entry in catalog.entries if visibility is None or entry.visibility is visibility
        ]
        return replace(catalog, entries=entries)

    def _relative(self, entry: CatalogEntry) -> CatalogEntry:
        """Каталог сервиса — относительно ``root`` (§7); вне корня — как есть."""
        if self._root is None:
            return entry
        try:
            rel = entry.path.relative_to(self._root)
        except ValueError:
            return entry
        return replace(entry, path=rel, manifest_path=rel / "service.yml")


# --- JSON-схема §7 (чистые функции; сериализатор — ADR-003 п.3) ------------


def _route_json(entry: RoutingEntry) -> dict[str, object]:
    """Запись routes[]: только заполненные поля манифеста (§5.8, §7)."""
    item: dict[str, object] = {"type": entry.type.value}
    for key in ("domain", "base_domain", "path", "port", "internal_port", "container_name"):
        value = getattr(entry, key)
        if value is not None:
            item[key] = value
    if entry.strip_prefix is False:
        item["strip_prefix"] = False
    if entry.auto_subdomain:
        item["auto_subdomain"] = True
    return item


def _routing_value(entry: CatalogEntry) -> str | None:
    """Машинное ``routing`` записи (§7): первая запись / ``none`` / неизвестно.

    ``routing: none`` опознаётся по метке §4.4 (константы ``sources/filesystem``
    — владелец label-контракта); забытое поле ``routing`` — ``None`` (поле не
    выводится, §5.8: неизвестное не показываем).
    """
    # Локальный импорт: sources/* тянут v1/docker SDK — не грузим их в --help.
    from apps_platform.sources.filesystem import NO_HTTP_LABEL

    if entry.routes:
        return entry.routes[0].type.value
    if entry.routing_label == NO_HTTP_LABEL:
        return "none"
    return None


def catalog_to_json(result: ServiceCatalog) -> dict[str, object]:
    """``ServiceCatalog`` → dict схемы §7 (корень-объект, ``schema_version: 1``)."""
    services: list[dict[str, object]] = []
    for entry in result.entries:
        item: dict[str, object] = {
            "name": entry.name,
            "visibility": entry.visibility.value,
        }
        routing = _routing_value(entry)
        if routing is not None:
            item["routing"] = routing
        item["url"] = entry.url
        item["path"] = entry.path.as_posix()
        item["routes"] = [_route_json(route) for route in entry.routes]
        services.append(item)
    return {
        "schema_version": 1,
        "source": result.source.value,
        "observed_at": result.observed_at.isoformat().replace("+00:00", "Z"),
        "services": services,
    }


# --- Рендер (чистые функции → RenderedOut; печатает только cli.py, ADR-003) -


def render_catalog_text(result: ServiceCatalog) -> RenderedOut:
    """Таблица каталога (§8): SERVICE | VIS | ROUTING / URL; без цвета.

    Колонка ROUTING / URL — правило §4.4 (``routing_label``): URL из манифеста,
    «порт <port>», «(порт-сервис, HTTP-роутинга нет)» или «URL отсутствует».
    """
    rows = [(entry.name, entry.visibility.value, entry.routing_label) for entry in result.entries]
    table = [_TABLE_HEADER, *rows]
    widths = [max(len(row[index]) for row in table) for index in range(len(_TABLE_HEADER))]
    lines = ["  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip() for row in table]
    return RenderedOut(stdout="\n".join(lines) + "\n")


def render_catalog_json(result: ServiceCatalog) -> RenderedOut:
    """``--json``: объект схемы §7 в stdout; human-текста в stdout нет (§12.2)."""
    return RenderedOut(stdout=json.dumps(catalog_to_json(result), ensure_ascii=False) + "\n")


def render_catalog(result: object, *, fmt: CatalogFormat = "text") -> RenderedOut:
    """Диспетчеризация формата каталога; ``result`` обязан быть ``ServiceCatalog``."""
    if not isinstance(result, ServiceCatalog):
        raise TypeError(f"рендер каталога ожидает ServiceCatalog, получен: {type(result).__name__}")
    return render_catalog_json(result) if fmt == "json" else render_catalog_text(result)


def register_renderers(
    registry: RendererRegistry,
    *,
    fmt: CatalogFormat = "text",
    color_policy: ColorPolicy | None = None,
    width: int | None = None,
    compact: bool = False,
) -> None:
    """Зарегистрировать рендер ``ServiceCatalog`` в переданном реестре (composition root).

    Глобального реестра нет: экземпляр ``registry`` создаёт
    ``cli._build_renderers``/``build_ctx`` и передаёт сюда; команда не
    импортирует и не мутирует глобальное состояние. ``color_policy``/
    ``width``/``compact`` принимаются для единой точки применения
    ``UserPrefs``/``--json``/``--no-color`` (рендер каталога без цвета и не
    зависит от ширины — параметры зарезервированы контрактом композиции).
    """
    del color_policy, width, compact
    registry.register(ServiceCatalog, partial(render_catalog, fmt=fmt))


# --- Typer-обработчик + регистрация (тонкий; правила — в use case) ---------


def _make_list_command(make_ctx: Callable[[], Ctx]) -> Callable[..., ServiceCatalog]:
    """Обработчик ``service list``: сборка Ctx → use case → результат (без print)."""

    def list_services(visibility: Visibility | None = _VISIBILITY_OPTION) -> ServiceCatalog:
        """Офлайн-каталог сервисов: имя, VIS, роутинг, URL из манифеста.

        Только файловая система — без Docker/Caddy/Master (§4.7). URL берётся
        исключительно из ``service.yml`` (§4.4): у порт-сервисов URL нет.
        """
        ctx = make_ctx()
        return ListServicesUseCase(
            ctx.discovery,
            root=ctx.root,
            deadline_policy=ctx.deadline_policy,
        ).run(visibility=visibility)

    list_services.__name__ = "list_services"
    return list_services


def register(app: typer.Typer, *, make_ctx: Callable[[], Ctx]) -> None:
    """Регистрирует группу ``service`` c командой ``list`` (P2; остальное — P3–P4).

    ``make_ctx`` — ленивая фабрика ``Ctx`` из composition root (``cli.py``):
    обработчики не собирают контекст при импорте и в ``--help``.
    """
    group = typer.Typer(
        name="service",
        help="Сервисы платформы: каталог и операции (полный цикл — P3–P4).",
    )
    group.command(
        "list",
        epilog=(
            "Примеры: platform2 service list · platform2 service list --visibility internal ·"
            " platform2 service list --json"
        ),
    )(_make_list_command(make_ctx))
    app.add_typer(group, name="service")
