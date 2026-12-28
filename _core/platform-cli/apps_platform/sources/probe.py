"""Адаптер ``HealthProber`` (T6): прямая health-проба по стратегии Q6 (§4.3).

Прямая проба — единственная граница сети в P2: HTTP GET / TCP-connect
выполняются **только здесь** (домен ``core/`` без I/O; §14 tech spec).
Стратегия Q6 (§4.3 tech spec, §17.2 спеки):

- **HTTP** (``ProbeKind.HTTP``): ``GET <path>`` к переданной цели; 2xx → ``ok``,
  иначе (код, timeout, refused, недостижимость) → ``failing`` с причиной.
- **TCP** (``ProbeKind.TCP``) для порт-сервисов (``routing: none`` / запись
  типа ``port``): TCP-connect; успех → ``not_applicable`` (HTTP-роутинга нет,
  но порт жив), отказ → ``failing``.
- HTTP-цель без ``path`` (``health.endpoint`` не задан) → ``not_configured`` —
  это факт конфигурации, а не «не удалось проверить» (§5.2); ``unknown`` всегда
  несёт причину.
- Классификация отказа (``HealthResult.failure_kind``, ADR-007 §3, §3.3.3):

  ==========================================  =========================
  Симптом                                     ``failure_kind``
  ==========================================  =========================
  ``ConnectionRefusedError``/``OSError`` сети  ``transport_unreachable``
  ``TimeoutError``/``socket.timeout``/ctx      ``timeout``
  HTTP-код вне 2xx                             ``http_non_2xx``
  HTTP-цель без ``path``                       ``not_configured``
  прочее/неразобранное                         ``unknown``
  ==========================================  =========================

**Primary/fallback — ответственность use case (§4.6), не адаптера.** Цель
из манифеста и фактов Docker (IP контейнера + ``internal_port`` primary,
``127.0.0.1`` + published ``host_port`` fallback) собирает use case (T9);
``probe`` достоверно пробует **переданную** ``ProbeTarget`` — и primary-, и
fallback-цель проходят один и тот же путь. Решение о fallback (только
``state=FAILING`` и ``failure_kind in {transport_unreachable, timeout}``) —
в ``commands/status.py``.

Таймаут одной пробы — эффективный ``min(DEFAULT_PROBE_TIMEOUT_S, ctx.remaining())``;
при нулевом остатке ``ExecutionContext`` адаптер не делает I/O и возвращает
``failing``/``timeout``. Обогащение Master (история) — не здесь (§11.6.4, T7):
результат всегда несёт ``source=direct_probe``, ``observed_at`` и
``stale=false`` (§11.3).
"""

from __future__ import annotations

import http.client
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from apps_platform.config import AppConfig
from apps_platform.core.models import (
    ExecutionContext,
    FailureKind,
    HealthResult,
    HealthState,
    ObservationSource,
    ProbeKind,
    ProbeTarget,
)

#: Потолок таймаута одной пробы (§4.3 tech spec): ``min(2s, остаток deadline)``.
DEFAULT_PROBE_TIMEOUT_S: Final[float] = 2.0

#: Машинные причины отказа/неизвестности (английские закрытые, §14 tech spec).
REASON_TIMEOUT: Final[str] = "timeout"
REASON_REFUSED: Final[str] = "connection refused"
REASON_NOT_CONFIGURED: Final[str] = "health endpoint not configured"
REASON_DEADLINE: Final[str] = "deadline expired"

#: Подменяемые границы сети (принцип P1 №6: тесты подменяют их через конструктор).
HttpGetter = Callable[[str, int, str, float], int]
TcpConnector = Callable[[str, int, float], None]


def _default_http_get(host: str, port: int, path: str, timeout: float) -> int:
    """HTTP GET через stdlib ``http.client``: вернуть код ответа (без редиректов)."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path)
        return conn.getresponse().status
    finally:
        conn.close()


def _default_tcp_connect(host: str, port: int, timeout: float) -> None:
    """TCP-connect через stdlib ``socket``: успех — соединение открыто и закрыто."""
    with socket.create_connection((host, port), timeout=timeout):
        pass


class ProbeAdapter:
    """Адаптер порта ``HealthProber`` (T6): HTTP GET / TCP-connect прямой пробы.

    Контракт порта §4.3: ``probe(target, ctx) -> HealthResult`` с
    ``failure_kind``. Стратегия Q6 (§4.3) и семантика состояний — в docstring
    модуля. Результат всегда несёт ``source=ObservationSource.DIRECT_PROBE``,
    ``observed_at`` (timezone-aware) и ``stale=false``; ``reason`` заполнен для
    ``failing``/``not_configured`` (и, при неожиданном сбое транспорта, для
    ``unknown``).

    Бюджет: одна проба ограничена ``min(timeout_s, ctx.remaining())`` (потолок
    2 с, §4.3); нулевой остаток — без I/O. Сетевые границы
    (``http_get``/``tcp_connect``) подменяемы для тестов, по умолчанию —
    stdlib ``http.client``/``socket``. ``config`` обязателен (``AppConfig`` из
    composition root, ADR-007 §1), чтобы все I/O-адаптеры получали конфиг
    единообразно.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        http_get: HttpGetter | None = None,
        tcp_connect: TcpConnector | None = None,
    ) -> None:
        """Адаптер с обязательным ``AppConfig``, потолком таймаута и сетевыми границами.

        По умолчанию — ``http.client`` / ``socket.create_connection``; тесты
        подменяют ``http_get``/``tcp_connect`` через конструктор, не патчами
        внутренних имён (принцип P1 №6).
        """
        self._config = config
        self._timeout_s = timeout_s
        self._http_get: HttpGetter = http_get if http_get is not None else _default_http_get
        self._tcp_connect: TcpConnector = tcp_connect if tcp_connect is not None else _default_tcp_connect

    def probe(self, target: ProbeTarget, ctx: ExecutionContext | None = None) -> HealthResult:
        """Проба одной цели: ``HealthResult`` с provenance и ``failure_kind``.

        HTTP: 2xx → ``ok``; не-2xx/отказ/timeout → ``failing``; HTTP-цель без
        ``path`` → ``not_configured``. TCP: успех → ``not_applicable``; отказ →
        ``failing``. Никогда не бросает на сетевом отказе: причина уходит в
        ``reason``, классификация — в ``failure_kind`` (§4.3).
        """
        observed_at = datetime.now(UTC)
        remaining = self._effective_timeout(ctx)
        if remaining is not None and remaining <= 0:
            return HealthResult(
                state=HealthState.FAILING,
                source=ObservationSource.DIRECT_PROBE,
                observed_at=observed_at,
                reason=REASON_DEADLINE,
                stale=False,
                failure_kind=FailureKind.TIMEOUT,
            )
        timeout_s = self._timeout_s if remaining is None else min(self._timeout_s, remaining)
        if target.kind is ProbeKind.HTTP:
            state, reason, kind = self._probe_http(target, timeout_s)
        elif target.kind is ProbeKind.TCP:
            state, reason, kind = self._probe_tcp(target, timeout_s)
        else:  # pragma: no cover — ProbeKind закрыт (http|tcp)
            state, reason, kind = HealthState.UNKNOWN, f"unsupported probe kind: {target.kind}", FailureKind.UNKNOWN
        return HealthResult(
            state=state,
            source=ObservationSource.DIRECT_PROBE,
            observed_at=observed_at,
            reason=reason,
            stale=False,
            failure_kind=kind,
        )

    def _effective_timeout(self, ctx: ExecutionContext | None) -> float | None:
        """Остаток бюджета ``ctx``; ``None`` без контекста (только потолок адаптера)."""
        if ctx is None:
            return None
        return ctx.remaining()

    def _probe_http(
        self,
        target: ProbeTarget,
        timeout_s: float,
    ) -> tuple[HealthState, str | None, FailureKind | None]:
        """HTTP GET: 2xx → ``ok``, иначе ``failing``; нет ``path`` → ``not_configured``."""
        if not target.path:
            return HealthState.NOT_CONFIGURED, REASON_NOT_CONFIGURED, FailureKind.NOT_CONFIGURED
        path = target.path if target.path.startswith("/") else f"/{target.path}"
        try:
            status = self._http_get(target.host, target.port, path, timeout_s)
        except TimeoutError:
            return HealthState.FAILING, REASON_TIMEOUT, FailureKind.TIMEOUT
        except ConnectionRefusedError:
            return HealthState.FAILING, REASON_REFUSED, FailureKind.TRANSPORT_UNREACHABLE
        except http.client.HTTPException as exc:
            return HealthState.FAILING, f"http error: {exc or type(exc).__name__}", FailureKind.UNKNOWN
        except OSError as exc:
            return HealthState.FAILING, _connection_reason(exc), FailureKind.TRANSPORT_UNREACHABLE
        except Exception as exc:  # неизвестный сбой транспорта → unknown с причиной
            return HealthState.UNKNOWN, f"probe error: {type(exc).__name__}", FailureKind.UNKNOWN
        if 200 <= status < 300:
            return HealthState.OK, None, None
        return HealthState.FAILING, f"HTTP {status}", FailureKind.HTTP_NON_2XX

    def _probe_tcp(self, target: ProbeTarget, timeout_s: float) -> tuple[HealthState, str | None, FailureKind | None]:
        """TCP-connect: успех → ``not_applicable`` (порт-сервис), отказ → ``failing``."""
        try:
            self._tcp_connect(target.host, target.port, timeout_s)
        except TimeoutError:
            return HealthState.FAILING, REASON_TIMEOUT, FailureKind.TIMEOUT
        except ConnectionRefusedError:
            return HealthState.FAILING, REASON_REFUSED, FailureKind.TRANSPORT_UNREACHABLE
        except OSError as exc:
            return HealthState.FAILING, _connection_reason(exc), FailureKind.TRANSPORT_UNREACHABLE
        except Exception as exc:  # неизвестный сбой транспорта → unknown с причиной
            return HealthState.UNKNOWN, f"probe error: {type(exc).__name__}", FailureKind.UNKNOWN
        return HealthState.NOT_APPLICABLE, None, None


def _connection_reason(exc: OSError) -> str:
    """Причина сетевого отказа: ``connection error: <strerror|текст>``."""
    return f"connection error: {exc.strerror or exc}"
