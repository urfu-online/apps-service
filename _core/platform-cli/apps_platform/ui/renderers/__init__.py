"""Контракт рендеринга и сборка рендереров — ADR-003, ADR-009 §1, tech spec §5.

Форматирование только здесь: use case возвращает результат/ошибку, рендерер —
чистая функция ``render(result) -> RenderedOut`` без print и прочих side
effects; в потоки пишет только ``cli.py`` (``stdout`` рендерера → ``sys.stdout``,
``stderr`` → ``sys.stderr``, §12.1).

Реестр рендереров — экземпляр :class:`RendererRegistry` (см.
``ui/renderers/registry.py``), а **не** глобальный mutable ``RENDERERS``.
Экземпляр создаёт composition root (``cli._build_renderers``/``cli.build_ctx``)
и передаёт через ``Ctx.renderers``; ``register_defaults(registry, ...)`` и
регистраторы команд (``service``/``platform_ops``/``status``) вызываются только
оттуда. Команды не импортируют глобальный реестр и не мутируют его. Отсутствие
рендерера для типа → ``AssertionError`` с именем типа: ошибка сборки, а не
рантайма пользователя.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from apps_platform.ui.renderers.registry import (
    RenderedOut,
    Renderer,
    RendererRegistry,
    RenderFormat,
)

if TYPE_CHECKING:
    from apps_platform.ui.console import ColorPolicy

__all__ = [
    "RenderFormat",
    "RenderedOut",
    "Renderer",
    "RendererRegistry",
    "register_defaults",
]


def register_defaults(
    registry: RendererRegistry,
    *,
    fmt: RenderFormat = "text",
    color_policy: ColorPolicy | None = None,
    width: int | None = None,
    compact: bool = False,
) -> None:
    """Зарегистрировать стандартные рендереры в переданном реестре (P1+P2).

    P1: ошибки (``PlatformError``) — ``fmt="text"`` → текст в stderr (§12.3),
    ``fmt="json"`` → объект в stdout (§12.2, цвет не применяется).
    P2 (T11): ``StatusReport``, ``ServiceCatalog``, ``InfoReport`` — экраны §9.1
    и схемы §7; текст — в stdout, JSON — в stdout. ``color_policy`` вплетается в
    текстовые рендереры (политика канала stdout, §12.1), ``width``/``compact`` —
    ширина терминала и компактный режим (§5.6; ``None`` → авто-ширина).

    ``registry`` — экземпляр из composition root (``cli._build_renderers``):
    глобального реестра нет, два контекста с разными ``fmt``/``compact`` не
    влияют друг на друга. ``compact`` приходит из ``UserPrefs.compact``.
    """
    # Локальные импорты: renderers.text/json зависят от RenderedOut этого пакета.
    from apps_platform.core.errors import PlatformError
    from apps_platform.core.models import InfoReport, ServiceCatalog, StatusReport
    from apps_platform.ui.renderers import json as json_renderer
    from apps_platform.ui.renderers import text as text_renderer

    if fmt == "text":
        registry.register(PlatformError, partial(text_renderer.render_error, color_policy=color_policy))
        registry.register(
            StatusReport,
            partial(text_renderer.render_status, color_policy=color_policy, width=width, compact=compact),
        )
        registry.register(
            ServiceCatalog,
            partial(text_renderer.render_catalog, color_policy=color_policy, width=width, compact=compact),
        )
        registry.register(
            InfoReport,
            partial(text_renderer.render_info, color_policy=color_policy, width=width, compact=compact),
        )
    elif fmt == "json":
        registry.register(PlatformError, json_renderer.render_error)
        registry.register(StatusReport, json_renderer.render_status)
        registry.register(ServiceCatalog, json_renderer.render_catalog)
        registry.register(InfoReport, json_renderer.render_info)
    else:
        raise ValueError(f"неизвестный формат рендера: {fmt!r} (допустимо: 'text', 'json')")
