"""In-process локи операций Kopia (ADR-006 §5, T2.4).

``OperationLocks`` сериализует конкурентные операции бэкапов между UI, API и
планировщиком: ``asyncio.Lock`` на ключ ``("service", name)`` и
``("snapshot", snapshot_id)``. Порядок захвата фиксирован (сначала
``service``, затем ``snapshot``), поэтому взаимных блокировок нет.

Политика ожидания:

- UI/API по умолчанию ждут ``KOPIA_LOCK_TIMEOUT_S`` (5 секунд); при
  занятости фасад возвращает типизированный ``operation_in_progress``
  (HTTP 409) с записью в аудит;
- планировщик захватывает без ожидания (``timeout_s=0``) и пропускает тик
  с логом/аудитом, если сервис уже занят.

Локи действуют в пределах одного процесса Master; кросс-репликовая
координация вне scope этого релиза.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Iterable, Mapping

logger = logging.getLogger(__name__)

LOCK_SERVICE = "service"
LOCK_SNAPSHOT = "snapshot"
LOCK_KEY_TYPES = frozenset({LOCK_SERVICE, LOCK_SNAPSHOT})
_LOCK_TYPE_ORDER: Mapping[str, int] = {
    LOCK_SERVICE: 0,
    LOCK_SNAPSHOT: 1,
}

DEFAULT_LOCK_TIMEOUT_S = 5.0

LockKey = tuple[str, str]


def service_key(name: str) -> LockKey:
    """Ключ лока сервиса: ``("service", name)``."""
    return (LOCK_SERVICE, str(name))


def snapshot_key(snapshot_id: str) -> LockKey:
    """Ключ лока снапшота: ``("snapshot", snapshot_id)``."""
    return (LOCK_SNAPSHOT, str(snapshot_id))


def _is_single_key(keys: object) -> bool:
    return (
        isinstance(keys, (tuple, list))
        and len(keys) == 2
        and isinstance(keys[0], str)
        and keys[0] in LOCK_KEY_TYPES
    )


def normalize_lock_keys(keys: Iterable[LockKey] | LockKey) -> tuple[LockKey, ...]:
    """Провалидировать и упорядочить ключи захвата.

    Порядок фиксирован: ``service`` → ``snapshot``; внутри одного типа —
    лексикографически по значению, что исключает дедлок при захвате
    нескольких ключей одного типа.

    Raises:
        ValueError: пустой/некорректный ключ или неизвестный тип.
    """
    if keys is None:
        raise ValueError("lock keys are required")
    raw_keys: Iterable[LockKey]
    if _is_single_key(keys):
        raw_keys = [keys]  # type: ignore[list-item]
    elif isinstance(keys, (str, bytes)):
        raise ValueError("lock keys must be (type, value) tuples")
    else:
        raw_keys = keys  # type: ignore[assignment]

    normalized: list[LockKey] = []
    seen: set[LockKey] = set()
    for key in raw_keys:
        if not isinstance(key, (tuple, list)) or len(key) != 2:
            raise ValueError(f"invalid lock key: {key!r}")
        lock_type, value = key
        if lock_type not in LOCK_KEY_TYPES:
            raise ValueError(f"unknown lock key type: {lock_type!r}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"invalid lock key value: {value!r}")
        normalized_key: LockKey = (str(lock_type), value)
        if normalized_key in seen:
            continue
        seen.add(normalized_key)
        normalized.append(normalized_key)
    if not normalized:
        raise ValueError("at least one lock key is required")
    normalized.sort(key=lambda item: (_LOCK_TYPE_ORDER[item[0]], item[1]))
    return tuple(normalized)


def _default_lock_timeout_s() -> float:
    """Значение ``KOPIA_LOCK_TIMEOUT_S`` из настроек (дефолт 5с)."""
    try:
        from app.config import settings

        return float(
            getattr(settings, "KOPIA_LOCK_TIMEOUT_S", DEFAULT_LOCK_TIMEOUT_S)
        )
    except Exception:  # noqa: BLE001 — настройки недоступны в изоляции
        return DEFAULT_LOCK_TIMEOUT_S


class OperationLocks:
    """Реестр ``asyncio.Lock`` по ключам операций Kopia.

    Parameters
    ----------
    default_timeout_s:
        Таймаут ожидания по умолчанию (секунды). ``None`` — читать
        ``KOPIA_LOCK_TIMEOUT_S`` из настроек на каждый захват; ``0`` —
        без ожидания (планировщик).
    """

    def __init__(self, default_timeout_s: float | None = None) -> None:
        if default_timeout_s is not None and float(default_timeout_s) < 0:
            raise ValueError("default_timeout_s must be non-negative")
        self._default_timeout_s = (
            float(default_timeout_s) if default_timeout_s is not None else None
        )
        self._locks: dict[LockKey, asyncio.Lock] = {}
        self._refs: dict[LockKey, int] = {}

    # ── служебное ───────────────────────────────────────────────────────

    def _resolve_timeout(self, timeout_s: float | None) -> float:
        if timeout_s is None:
            if self._default_timeout_s is not None:
                return self._default_timeout_s
            return _default_lock_timeout_s()
        value = float(timeout_s)
        if value < 0:
            raise ValueError("timeout_s must be non-negative")
        return value

    def _register_waiter(self, key: LockKey) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
            self._refs[key] = 0
        self._refs[key] = self._refs.get(key, 0) + 1
        return lock

    def _drop_ref(self, key: LockKey) -> None:
        count = self._refs.get(key, 0) - 1
        if count > 0:
            self._refs[key] = count
            return
        self._refs.pop(key, None)
        lock = self._locks.get(key)
        if lock is None or not lock.locked():
            self._locks.pop(key, None)

    @staticmethod
    async def _wait_lock(lock: asyncio.Lock, timeout_s: float) -> bool:
        if timeout_s <= 0:
            if lock.locked():
                return False
            await lock.acquire()
            return True
        try:
            await asyncio.wait_for(lock.acquire(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return False
        return True

    def _release_held(self, acquired: list[LockKey]) -> None:
        for key in reversed(acquired):
            lock = self._locks.get(key)
            if lock is not None and lock.locked():
                lock.release()
            self._drop_ref(key)

    async def _acquire_keys(
        self,
        keys: Iterable[LockKey] | LockKey,
        timeout_s: float | None,
    ) -> list[LockKey] | None:
        normalized = normalize_lock_keys(keys)
        timeout = self._resolve_timeout(timeout_s)
        deadline = time.monotonic() + timeout
        acquired: list[LockKey] = []
        for key in normalized:
            lock = self._register_waiter(key)
            remaining = max(0.0, deadline - time.monotonic())
            try:
                got = await self._wait_lock(lock, remaining if timeout > 0 else 0.0)
            except BaseException:
                # Отмена/ошибка ожидания: снимаем свой ref и отпускаем взятое.
                self._drop_ref(key)
                self._release_held(acquired)
                raise
            if not got:
                self._drop_ref(key)
                self._release_held(acquired)
                logger.info(
                    "Operation lock busy: keys=%s timeout_s=%s",
                    normalized,
                    timeout,
                )
                return None
            acquired.append(key)
        return acquired

    # ── публичный API ───────────────────────────────────────────────────

    @asynccontextmanager
    async def acquire(
        self,
        keys: Iterable[LockKey] | LockKey,
        timeout_s: float | None = None,
    ) -> AsyncIterator[bool]:
        """Захватить все ключи в фиксированном порядке.

        Yields ``True``, если все ключи захвачены; ``False`` при таймауте
        (в этом случае ничего не удерживается). Освобождение выполняется
        автоматически при выходе из контекста.
        """
        acquired = await self._acquire_keys(keys, timeout_s)
        try:
            yield acquired is not None
        finally:
            if acquired is not None:
                self._release_held(acquired)

    async def try_acquire_no_wait(
        self,
        keys: Iterable[LockKey] | LockKey,
    ) -> bool:
        """Попытаться захватить ключи без ожидания (``timeout_s=0``).

        При успехе ключи удерживаются до вызова :meth:`release`; при
        занятости возвращается ``False`` без удержания. Для планировщика
        удобнее контекстный :meth:`acquire` с ``timeout_s=0``.
        """
        acquired = await self._acquire_keys(keys, 0.0)
        return acquired is not None

    async def release(self, keys: Iterable[LockKey] | LockKey) -> None:
        """Освободить ключи, захваченные через :meth:`try_acquire_no_wait`."""
        normalized = normalize_lock_keys(keys)
        for key in reversed(normalized):
            lock = self._locks.get(key)
            if lock is not None and lock.locked():
                lock.release()
            self._drop_ref(key)


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "LOCK_KEY_TYPES",
    "LOCK_SERVICE",
    "LOCK_SNAPSHOT",
    "LockKey",
    "OperationLocks",
    "normalize_lock_keys",
    "service_key",
    "snapshot_key",
]
