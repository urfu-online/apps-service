"""Скелет адаптера порта ``Journal`` (T6; журнал операций).

Наполняется в P4 (§13.5: журнал операций); формат записи и хранилище в P1
не определяются, тела методов — заглушки. ``config`` обязателен (``AppConfig``
из composition root, ADR-007 §1).
"""

from __future__ import annotations

from apps_platform.config import AppConfig


class JournalAdapter:
    """Адаптер порта ``Journal`` (наполняется в P4)."""

    def __init__(self, config: AppConfig) -> None:
        """Адаптер с обязательным ``AppConfig`` из composition root."""
        self._config = config

    def record(self, event: str) -> object:
        """Запись события в журнал — заготовка; наполняется в P4."""
        raise NotImplementedError("Journal.record() наполняется в P4")
