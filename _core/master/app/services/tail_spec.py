"""Типизированный контракт количества строк логов (``TailSpec``, ADR-006 §9, T2.5).

``TailSpec`` заменяет transport-sentinel ``tail=0`` («все строки»), который
нельзя передавать в Docker SDK: ``0`` означает «ноль строк». Варианты:

- ``TailSpec.All`` — все доступные строки (Docker SDK ``tail="all"``);
- ``TailSpec.Lines(n)`` — последние ``n`` строк, ``n >= 1``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True)
class TailSpec:
    """Количество строк логов для чтения/экспорта (frozen).

    Attributes
    ----------
    lines:
        ``None`` — все строки (``TailSpec.All``); положительное целое —
        последние ``lines`` строк (``TailSpec.Lines(n)``).

    Examples
    --------
    >>> TailSpec.All.docker_tail()
    'all'
    >>> TailSpec.Lines(100).docker_tail()
    100
    """

    lines: int | None = None

    # Заполняется после определения класса: TailSpec.All = TailSpec().
    All: ClassVar["TailSpec"]

    def __post_init__(self) -> None:
        if self.lines is None:
            return
        if isinstance(self.lines, bool) or not isinstance(self.lines, int):
            raise ValueError(
                "TailSpec.Lines requires a positive integer; use TailSpec.All for all lines"
            )
        if self.lines < 1:
            raise ValueError(
                "TailSpec.Lines requires n >= 1; use TailSpec.All for all lines"
            )

    @classmethod
    def Lines(cls, n: int) -> "TailSpec":
        """Создать спецификацию «последние ``n`` строк» (``n >= 1``).

        Raises
        ------
        ValueError
            Если ``n`` не целое положительное число (включая ``0``/отрицательные).
        """
        if isinstance(n, bool) or not isinstance(n, int):
            raise ValueError(
                "TailSpec.Lines requires a positive integer; use TailSpec.All for all lines"
            )
        return cls(n)

    @property
    def is_all(self) -> bool:
        """``True`` для ``TailSpec.All`` (все строки)."""
        return self.lines is None

    def docker_tail(self) -> int | str:
        """Значение параметра ``tail`` для Docker SDK (``"all"`` или ``n``).

        Никогда не возвращает ``0``: для ``All`` используется ``"all"``,
        для ``Lines(n)`` — само ``n`` (гарантированно ``>= 1``).
        """
        return "all" if self.lines is None else self.lines

    def apply(self, lines: list[str]) -> list[str]:
        """Применить спецификацию к списку строк (вернуть копию/срез)."""
        if self.lines is None:
            return list(lines)
        return list(lines[-self.lines:])


TailSpec.All = TailSpec()

# Удобные алиасы уровня модуля: ``All`` и ``Lines(n)``.
All = TailSpec.All
Lines = TailSpec.Lines


def parse_tail_spec(value: str | None) -> TailSpec:
    """Разобрать query-параметр ``tail`` в ``TailSpec``.

    - ``None`` (параметр отсутствует) или ``"all"`` → ``TailSpec.All``;
    - целое ``n >= 1`` → ``TailSpec.Lines(n)``;
    - ``0``, отрицательное, не число/пустое значение → ``ValueError``.
    """
    if value is None:
        return TailSpec.All
    if not isinstance(value, str):
        raise ValueError("tail must be 'all' or an integer >= 1")
    text = value.strip().lower()
    if text == "all":
        return TailSpec.All
    try:
        n = int(text)
    except ValueError as exc:
        raise ValueError(
            f"tail must be 'all' or an integer >= 1, got {value!r}"
        ) from exc
    if n < 1:
        raise ValueError(
            f"tail must be >= 1 (got {n}); use 'all' for all lines"
        )
    return TailSpec.Lines(n)


__all__ = ["All", "Lines", "TailSpec", "parse_tail_spec"]
