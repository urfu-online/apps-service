"""Скелет адаптера порта ``CacheStore`` (T6; кэш снапшотов completion).

Наполняется в P5 (§14: completion snapshots); хранилище и формат снапшотов
в P1 не выбираются, тела методов — заглушки. ``config`` обязателен
(``AppConfig`` из composition root, ADR-007 §1): каталог кэша —
``config.cache_dir``.
"""

from __future__ import annotations

from apps_platform.config import AppConfig


class CacheAdapter:
    """Адаптер порта ``CacheStore`` (наполняется в P5)."""

    def __init__(self, config: AppConfig) -> None:
        """Адаптер с обязательным ``AppConfig`` (путь кэша — ``config.cache_dir``)."""
        self._config = config

    def get(self, key: str) -> object:
        """Чтение значения из кэша — заготовка; наполняется в P5."""
        raise NotImplementedError("CacheStore.get() наполняется в P5")
