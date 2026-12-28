"""Контракт рендеринга и экземплярный реестр рендереров (ADR-003, ADR-009 §1).

Реестр — **экземпляр** :class:`RendererRegistry` (``type(result) → Renderer``),
а не глобальный mutable dict: его создаёт composition root (``cli._build_renderers``
/ ``cli.build_ctx``) на контекст/запуск и передаёт через ``Ctx.renderers``.
Разные ``Ctx`` (формат ``--json``, ``compact``, цвет) независимы; команды
получают рендерер через контекст и не мутируют реестр.

Отсутствие рендерера для типа → ``AssertionError`` с именем типа: ошибка
сборки, а не рантайма пользователя (tech spec §5).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

__all__ = [
    "RenderFormat",
    "RenderedOut",
    "Renderer",
    "RendererRegistry",
]

#: Формат рендера: P1 — text/json; ndjson добавляется в P4 (§12.2).
RenderFormat = Literal["text", "json"]


@dataclass(frozen=True)
class RenderedOut:
    """Готовый к записи вывод: два независимых канала (§12.1).

    ``stdout`` — данные/JSON (включая JSON-ошибку), ``stderr`` — человеко-текст
    ошибок. Пустая строка означает «в канал ничего не писать».
    """

    stdout: str = ""
    stderr: str = ""


@runtime_checkable
class Renderer(Protocol):
    """Протокол рендерера: чистый метод ``render`` без side effects (ADR-003)."""

    def render(self, result: object) -> RenderedOut:
        """Отформатировать результат по типу — без print, без I/O."""
        ...


@dataclass(frozen=True)
class _FunctionRenderer:
    """Приспособляет чистую функцию ``fn(result)`` к протоколу ``Renderer``."""

    fn: Callable[[object], RenderedOut]

    def render(self, result: object) -> RenderedOut:
        return self.fn(result)


class RendererRegistry:
    """Экземплярный реестр ``type(result) → Renderer`` (ADR-003, ADR-009 §1).

    Владелец — composition root: один экземпляр на ``Ctx``/запуск. Глобального
    изменяемого ``RENDERERS`` нет; независимость контекстов следует из
    независимости экземпляров. ``register`` принимает и чистую функцию
    ``fn(result)``, и объект с методом ``render``; повторная регистрация для
    того же типа перезаписывает (composition root собирает порядок явно).
    """

    def __init__(self) -> None:
        """Создать пустой реестр (наполняется только composition root)."""
        self._renderers: dict[type, Renderer] = {}

    def register(self, result_type: type, renderer: Renderer | Callable[[object], RenderedOut]) -> None:
        """Зарегистрировать рендерер для типа результата.

        Принимает и чистую функцию ``fn(result)``, и объект с методом ``render``.
        Неизвестный ключ (не тип) → ``TypeError``.
        """
        if not isinstance(result_type, type):
            raise TypeError(f"result_type должен быть типом, получен: {result_type!r}")
        self._renderers[result_type] = _as_renderer(renderer)

    def get(self, result_type: type) -> Renderer:
        """Рендерер для типа результата.

        Для незарегистрированного типа — ``AssertionError`` с именем типа:
        пропуск регистрации должен падать при сборке, а не в рантайме (§5).
        """
        renderer = self._renderers.get(result_type)
        if renderer is None:
            raise AssertionError(f"нет рендерера для типа {getattr(result_type, '__name__', result_type)!r}")
        return renderer

    def __contains__(self, result_type: object) -> bool:
        """Есть ли рендерер для данного типа (проверка сборки без исключения)."""
        return result_type in self._renderers

    def __len__(self) -> int:
        """Количество зарегистрированных рендереров (для диагностики/тестов)."""
        return len(self._renderers)


def _as_renderer(renderer: Renderer | Callable[[object], RenderedOut]) -> Renderer:
    if isinstance(renderer, Renderer):
        return renderer
    if callable(renderer):
        return _FunctionRenderer(renderer)
    raise TypeError(f"renderer должен быть callable или иметь render(): {renderer!r}")
