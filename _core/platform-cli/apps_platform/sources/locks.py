"""Файловые lock'и v2: адаптер порта ``LockManager`` (T6; §13.4).

``hold()`` — context manager глобального lock'а одной операции CLI: файл
``platform-cli.lock`` в ``AppConfig.locks_dir`` (``.platform-locks/`` в корне
проекта, §13.4) открывается с ``O_NOFOLLOW`` и захватывается через
``fcntl.flock(LOCK_EX | LOCK_NB)``; занятость/таймаут → ``PlatformError``
``lock_busy`` (exit 3 по реестру §12.4). Ядро освобождает lock при завершении
процесса (kill -9 безопасен). Scoped locks (метод ``acquire`` порта)
наполняются в P3.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from apps_platform.config import AppConfig
from apps_platform.core.errors import PlatformError

#: Имя глобального lock-файла в ``AppConfig.locks_dir``.
LOCK_FILENAME = "platform-cli.lock"


class LocksManager:
    """Адаптер порта ``LockManager`` (методы порта наполняются в P3: scoped locks, §13.4).

    ``config`` обязателен (``AppConfig`` из composition root, ADR-007 §1):
    каталог lock'ов берётся из ``config.locks_dir``; ``lock_path`` — явное
    переопределение файла для тестов.
    """

    def __init__(self, config: AppConfig, *, lock_path: Path | None = None) -> None:
        """Адаптер с обязательным ``AppConfig`` и опциональным явным путём lock-файла."""
        self._config = config
        self._lock_path = lock_path

    def acquire(self, key: str) -> object:
        """Lock по ключу — заготовка; наполняется в P3."""
        raise NotImplementedError("LockManager.acquire() наполняется в P3")

    def _lock_path_or_default(self) -> Path:
        """Lock-файл: явный ``lock_path`` или ``config.locks_dir/platform-cli.lock``."""
        return self._lock_path if self._lock_path is not None else self._config.locks_dir / LOCK_FILENAME

    @contextmanager
    def hold(self, *, blocking: bool = False, timeout: float = 0.0) -> Iterator[None]:
        """Глобальный lock одной операции CLI (``flock`` на файле в ``locks_dir``).

        Занятость в non-blocking режиме или истечение ``timeout`` при
        ``blocking=True`` → ``PlatformError(lock_busy)`` (exit 3). Исключения
        тела ``with`` проходят насквозь и не превращаются в ``lock_busy``.

        Raises:
            PlatformError: ``lock_busy`` — lock занят другой командой CLI.
        """
        path = self._lock_path_or_default()
        path.parent.mkdir(parents=True, exist_ok=True)
        # O_NOFOLLOW refuses to open through a symlink (как в v1): lock-каталог
        # может быть общим для операторов с разными UID.
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if blocking:
                self._acquire_blocking(fd, path, timeout)
            else:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise PlatformError(
                        code="lock_busy",
                        message=f"Другая команда platform уже выполняется (lock: {path}).",
                        object=str(path),
                    ) from None
            yield
        finally:
            with suppress(OSError):  # best effort: снятие lock'а не должно ломать выход
                fcntl.flock(fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(fd)

    @staticmethod
    def _acquire_blocking(fd: int, path: Path, timeout: float) -> None:
        """Ожидание lock'а до ``timeout`` секунд; истечение → ``PlatformError(lock_busy)``."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise PlatformError(
                        code="lock_busy",
                        message=(
                            f"Таймаут ожидания блокировки {path} ({timeout}s). Другая команда platform уже выполняется."
                        ),
                        object=str(path),
                    ) from None
                time.sleep(0.1)
