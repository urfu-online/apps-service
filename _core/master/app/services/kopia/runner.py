"""Единый subprocess-runner Kopia с обязательным timeout и отменой (ADR-006 §4).

``SubprocessRunner`` — единственное место в Kopia-слое, создающее процессы
(``asyncio.create_subprocess_exec``). Правила:
- ``timeout_s`` обязателен; ``communicate()`` всегда выполняется под
  ``asyncio.wait_for(..., timeout=timeout_s)`` — без таймаута запрещён;
- при timeout/отмене завершается вся process group (SIGTERM → SIGKILL);
- результат содержит duration/returncode/усечённый ``stderr_tail``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import signal
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_STDERR_TAIL_CHARS = 2000
_KILL_GRACE_S = 0.3


@dataclass(frozen=True)
class RunResult:
    """Результат запуска процесса Kopia/скрипта."""

    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr_tail: str
    duration_s: float
    timed_out: bool = False
    cancelled: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Успешный ли запуск (exit 0, без timeout/cancel/ошибки запуска)."""
        return (
            self.error is None
            and not self.timed_out
            and not self.cancelled
            and self.returncode == 0
        )


def _is_cancelled(cancel_event: Any) -> bool:
    if cancel_event is None:
        return False
    is_set = getattr(cancel_event, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:  # noqa: BLE001 — защита от нестандартного event
            return False
    return bool(cancel_event)


async def _wait_for_cancel(cancel_event: Any) -> None:
    """Дождаться установки ``cancel_event`` (asyncio.Event или threading.Event)."""
    if cancel_event is None:
        await asyncio.Event().wait()
        return
    wait = getattr(cancel_event, "wait", None)
    if callable(wait) and inspect.iscoroutinefunction(wait):
        await wait()
        return
    while not _is_cancelled(cancel_event):
        await asyncio.sleep(0.02)


class SubprocessRunner:
    """Асинхронный запуск argv с timeout и kill process group."""

    def __init__(self, *, stderr_tail_chars: int = DEFAULT_STDERR_TAIL_CHARS) -> None:
        self.stderr_tail_chars = int(stderr_tail_chars)

    @staticmethod
    def _prepare_env(env: Mapping[str, str] | None) -> dict[str, str]:
        """Собрать env процесса: базовый environ без унаследованных ``KOPIA_*``.

        Унаследованные ``KOPIA_*`` отбрасываются, чтобы окружение процесса не
        подменяло значения из ``KopiaConnectionConfig``/``build_kopia_env``.
        """
        merged = {
            str(key): str(value)
            for key, value in os.environ.items()
            if not str(key).startswith("KOPIA_")
        }
        if env:
            for key, value in env.items():
                merged[str(key)] = str(value)
        return merged

    @staticmethod
    def _decode(data: bytes | str | None) -> str:
        if data is None:
            return ""
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data)

    def _tail(self, text: str) -> str:
        if self.stderr_tail_chars <= 0:
            return ""
        return text[-self.stderr_tail_chars :]

    async def _terminate_process_group(self, process: asyncio.subprocess.Process) -> None:
        """Завершить процесс и его process group: SIGTERM, затем SIGKILL."""
        if process.returncode is not None and isinstance(process.returncode, int):
            return
        pgid: int | None = None
        try:
            pid = process.pid
            if isinstance(pid, int) and pid > 0:
                pgid = os.getpgid(pid)
        except (ProcessLookupError, OSError, TypeError, ValueError):
            pgid = None

        def _signal_group(sig: int) -> None:
            if pgid is not None:
                try:
                    os.killpg(pgid, sig)
                    return
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            try:
                if sig == signal.SIGKILL:
                    process.kill()
                else:
                    process.terminate()
            except (ProcessLookupError, OSError, AttributeError):
                pass

        _signal_group(signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=_KILL_GRACE_S)
            return
        except (asyncio.TimeoutError, ProcessLookupError, AttributeError, TypeError):
            pass
        _signal_group(signal.SIGKILL)
        try:
            await asyncio.wait_for(process.wait(), timeout=1.0)
        except (asyncio.TimeoutError, ProcessLookupError, AttributeError, TypeError):
            pass

    async def run(
        self,
        argv: Sequence[str],
        env: Mapping[str, str] | None,
        timeout_s: float,
        cancel_event: Any = None,
        *,
        cwd: str | Path | None = None,
    ) -> RunResult:
        """Запустить ``argv`` с обязательным таймаутом.

        Args:
            argv: аргументы команды (без ``shell=True``).
            env: переопределения окружения (Kopia env builder); базовый
                ``os.environ`` без ``KOPIA_*`` добавляется автоматически.
            timeout_s: обязательный таймаут в секундах (> 0).
            cancel_event: ``asyncio.Event``/``threading.Event`` для отмены.
            cwd: рабочий каталог (опционально).

        Returns:
            ``RunResult``; ``timed_out``/``cancelled`` выставляются вместо
            исключений. Внешний ``asyncio.CancelledError`` пробрасывается после
            убийства процесса.

        Raises:
            ValueError: если ``timeout_s`` не задан или не положителен.
        """
        if timeout_s is None:
            raise ValueError("timeout_s is required")
        timeout = float(timeout_s)
        if timeout <= 0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s!r}")

        argv_list = [str(item) for item in argv]
        start = time.monotonic()

        if _is_cancelled(cancel_event):
            return RunResult(
                argv=tuple(argv_list),
                returncode=None,
                stdout="",
                stderr_tail="",
                duration_s=round(time.monotonic() - start, 4),
                cancelled=True,
            )

        prepared_env = self._prepare_env(env)
        try:
            process = await asyncio.create_subprocess_exec(
                *argv_list,
                env=prepared_env,
                cwd=str(cwd) if cwd is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return RunResult(
                argv=tuple(argv_list),
                returncode=None,
                stdout="",
                stderr_tail="",
                duration_s=round(time.monotonic() - start, 4),
                error=str(exc) or type(exc).__name__,
            )

        comm_task = asyncio.create_task(
            asyncio.wait_for(
                process.communicate(),
                timeout=timeout + max(_KILL_GRACE_S, 1.0) + 2.0,
            )
        )
        timeout_task = asyncio.create_task(asyncio.sleep(timeout))
        cancel_task: asyncio.Task | None = None
        if cancel_event is not None:
            cancel_task = asyncio.create_task(_wait_for_cancel(cancel_event))

        timed_out = False
        cancelled = False
        stdout_text = ""
        stderr_text = ""

        async def _collect_communicate() -> tuple[str, str]:
            """Дождаться communicate после kill, вернуть stdout/stderr."""
            done2, _ = await asyncio.wait({comm_task}, timeout=2.0)
            if comm_task not in done2:
                comm_task.cancel()
                await asyncio.gather(comm_task, return_exceptions=True)
                return "", ""
            try:
                stdout_b, stderr_b = comm_task.result()
            except (asyncio.TimeoutError, asyncio.CancelledError):
                return "", ""
            except Exception:  # noqa: BLE001
                return "", ""
            return self._decode(stdout_b), self._decode(stderr_b)

        try:
            wait_set = {comm_task, timeout_task}
            if cancel_task is not None:
                wait_set.add(cancel_task)
            done, _ = await asyncio.wait(
                wait_set, return_when=asyncio.FIRST_COMPLETED
            )

            if comm_task in done:
                try:
                    stdout_b, stderr_b = comm_task.result()
                    stdout_text = self._decode(stdout_b)
                    stderr_text = self._decode(stderr_b)
                except asyncio.TimeoutError:
                    timed_out = True
                    await self._terminate_process_group(process)
                    stdout_text, stderr_text = await _collect_communicate()
                except Exception as exc:  # noqa: BLE001 — не бросаем из runner
                    await self._terminate_process_group(process)
                    for task in (timeout_task, cancel_task):
                        if task is not None and not task.done():
                            task.cancel()
                    await asyncio.gather(
                        *[t for t in (timeout_task, cancel_task) if t is not None],
                        return_exceptions=True,
                    )
                    return RunResult(
                        argv=tuple(argv_list),
                        returncode=process.returncode,
                        stdout="",
                        stderr_tail="",
                        duration_s=round(time.monotonic() - start, 4),
                        error=f"{type(exc).__name__}: {exc}",
                    )
            elif cancel_task is not None and cancel_task in done:
                cancelled = True
                await self._terminate_process_group(process)
                stdout_text, stderr_text = await _collect_communicate()
            elif timeout_task in done:
                timed_out = True
                await self._terminate_process_group(process)
                stdout_text, stderr_text = await _collect_communicate()
        except asyncio.CancelledError:
            # Внешняя отмена задачи: убиваем group и пробрасываем отмену.
            try:
                await self._terminate_process_group(process)
            finally:
                for task in (comm_task, cancel_task, timeout_task):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(
                    *[t for t in (comm_task, cancel_task, timeout_task) if t is not None],
                    return_exceptions=True,
                )
            raise

        for task in (timeout_task, cancel_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)

        returncode = process.returncode
        return RunResult(
            argv=tuple(argv_list),
            returncode=returncode,
            stdout=stdout_text,
            stderr_tail=self._tail(stderr_text),
            duration_s=round(time.monotonic() - start, 4),
            timed_out=timed_out,
            cancelled=cancelled,
        )


__all__ = ["DEFAULT_STDERR_TAIL_CHARS", "RunResult", "SubprocessRunner"]
