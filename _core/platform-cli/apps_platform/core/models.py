"""Доменные типы platform-cli v2 (§10.4 спеки; скелет дедлайна — ADR-001).

Неизменяемые контракты данных: только frozen dataclass и закрытые enum'ы.
Без валидационной логики, без I/O и без вывода. Единственный владелец
моделей домена; новые типы — через ADR-ревью.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Generic, TypeVar


class Visibility(StrEnum):
    """Видимость сервиса: public / internal / core (§5.2, §10.4)."""

    PUBLIC = "public"
    INTERNAL = "internal"
    CORE = "core"


class Routing(StrEnum):
    """Тип маршрутизации сервиса: domain / subfolder / port / path / auto_subdomain / none (§5.3).

    ``auto_subdomain`` — канонический тип (домен ``<service>.<base_domain>``,
    legacy-форма ``auto_subdomain: true`` без ``type`` нормализуется до модели).
    ``path`` — дополнительный маршрут ``handle <path>/*`` внутри site-блока
    домена (мосты /bridges/*): всегда в паре с ``domain``-записью на тот же
    домен, сам по себе primary-URL не даёт.
    ``none`` — значение поля ``routing: none`` (не тип записи).
    """

    DOMAIN = "domain"
    SUBFOLDER = "subfolder"
    PORT = "port"
    PATH = "path"
    AUTO_SUBDOMAIN = "auto_subdomain"
    NONE = "none"


class SectionState(StrEnum):
    """Состояние собранной секции status: complete / partial / unavailable (§8.3)."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class FindingLevel(StrEnum):
    """Уровень Finding: error / warning / note (§10.4)."""

    ERROR = "error"
    WARNING = "warning"
    NOTE = "note"


class ObservationSource(StrEnum):
    """Источник Observation: filesystem / docker / caddy / master / direct_probe (§10.4)."""

    FILESYSTEM = "filesystem"
    DOCKER = "docker"
    CADDY = "caddy"
    MASTER = "master"
    DIRECT_PROBE = "direct_probe"


class OutcomeKind(StrEnum):
    """Исход запроса источника на границе портов (ADR-007 §2, §3.3.3).

    ``not_queried`` — источник не запрашивался (≠ успешный пустой);
    ``success`` — успешный непустой результат; ``empty`` — успешный пустой
    результат; ``partial`` — часть данных получена (``failed_items``);
    ``unavailable`` — данных нет (источник недоступен/не сконфигурирован).
    """

    NOT_QUERIED = "not_queried"
    SUCCESS = "success"
    EMPTY = "empty"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class FailureKind(StrEnum):
    """Закрытая классификация отказа источника/health (ADR-007 §3, §3.3.3).

    ``transport_unreachable`` — connection refused/DNS/нет сети/socket error;
    ``timeout`` — истёк timeout/deadline; ``http_non_2xx`` — HTTP-код вне 2xx;
    ``not_configured`` — health/цель не сконфигурированы; ``unknown`` — прочее.
    """

    TRANSPORT_UNREACHABLE = "transport_unreachable"
    TIMEOUT = "timeout"
    HTTP_NON_2XX = "http_non_2xx"
    NOT_CONFIGURED = "not_configured"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ServiceRef:
    """Доменная ссылка на сервис (Приложение E): имя, каталог, visibility, маршрут.

    Поля:
        name — имя сервиса.
        path — путь к каталогу сервиса (манифест рядом).
        visibility — видимость сервиса.
        routing — тип маршрута из манифеста; None — маршрут ещё не разобран (P2).
    """

    name: str
    path: Path
    visibility: Visibility
    routing: Routing | None = None


@dataclass(frozen=True)
class ScopeSelection:
    """Выбор scope отчёта status (§3.3.3, M5).

    Поля:
        services — выбранные сервисы (в порядке discovery).
        explicit_service — аргумент ``service`` был передан явно (а не
            вычислено по ``len(scope) == 1``); от него зависит фильтрация
            глобальных findings и атрибуция истории Master.
    """

    services: tuple[ServiceRef, ...]
    explicit_service: bool = False


@dataclass(frozen=True)
class Observation:
    """Происхождение данных по одному источнику (§10.4).

    Поля:
        source — источник наблюдения.
        observed_at — момент наблюдения (timezone-aware datetime).
        stale — результат устарел относительно порога свежести (§11.3).
        note — причина деградации/устаревания, если есть.
        failure_kind — классификация отказа источника (ADR-007 §3); None —
            успех/нет отказа.
    """

    source: ObservationSource
    observed_at: datetime
    stale: bool = False
    note: str | None = None
    failure_kind: FailureKind | None = None


@dataclass(frozen=True)
class FixSuggestion:
    """Подсказка исправления Finding (§10.4); замена прежнего плоского fix: str.

    Поля:
        description — что меняет предложенное исправление.
        root_cause — корневая причина, если fix — временное средство; иначе None.
        commands — готовые команды argv-массивами; НЕ исполняются.
        risky — исправление рискованно (mv запущенного сервиса и т.п.).
    """

    description: str
    root_cause: str | None = None
    commands: tuple[tuple[str, ...], ...] = ()
    risky: bool = False


@dataclass(frozen=True)
class Finding:
    """Единственная модель проблем/предупреждений (§10.4).

    Отдельного поля warnings нет: предупреждения — это Finding с
    level=warning.

    Поля:
        level — уровень: error / warning / note.
        check — стабильный id проверки (manifest, visibility-dir и т.п.).
        object — затронутый объект: манифест, контейнер, сеть, маршрут.
        message — человекочитаемый текст (§7.6).
        service — сервис, к которому относится finding; иначе None.
        fix — предложенное исправление; иначе None.
    """

    level: FindingLevel
    check: str
    object: str
    message: str
    service: ServiceRef | None = None
    fix: FixSuggestion | None = None


@dataclass(frozen=True)
class Diagnostic:
    """Диагностика manifest/routing-контракта (T3.2, ADR-008 §3.3.4).

    Поля:
        code — стабильный код (``manifest/routing-entry``, ``manifest/path-shadow``,
            ``manifest/visibility-dir``, ``manifest/unresolved-env``, ...).
        detail — человекочитаемая причина; сырые env-placeholder не включаются.
        level — уровень Finding (error / warning / note).
        index — индекс routing-записи для object ``routing[i]``; None — манифест.
    """

    code: str
    detail: str = ""
    level: FindingLevel = FindingLevel.WARNING
    index: int | None = None


@dataclass(frozen=True)
class ManifestIssue:
    """Структурированная диагностика неразобранного/отсутствующего манифеста (M7).

    Код не схлопывается в ``invalid-yaml``: ``missing``, ``invalid-yaml``,
    ``invalid-name``, ``invalid-visibility``, ``invalid-routing`` различаются,
    а ``detail`` сохраняет исходную причину (YAML syntax / not-mapping /
    no-access и т.п.).

    Поля:
        ref — сервис, к которому относится issue.
        code — маркер из закрытого набора (``ISSUE_*`` в ``sources/filesystem``).
        detail — деталь причины; никогда не содержит сырой ``${...}``.
    """

    ref: ServiceRef
    code: str
    detail: str = ""


@dataclass(frozen=True)
class Deadline:
    """Бюджет времени на monotonic-часах (ADR-001; применение — с P2, §8.2).

    Поля:
        budget_s — исходный бюджет в секундах.
        _expires_at — внутренний момент истечения (time.monotonic), не задаётся
            вызывающим: вычисляется из now + budget_s.

    Параметры конструктора:
        budget_s — бюджет в секундах.
        now — точка отсчёта на monotonic-шкале; по умолчанию time.monotonic().
    """

    budget_s: float
    now: InitVar[float | None] = None
    _expires_at: float = field(init=False, repr=False)

    def __post_init__(self, now: float | None) -> None:
        started = time.monotonic() if now is None else now
        object.__setattr__(self, "_expires_at", started + self.budget_s)

    @classmethod
    def after(cls, seconds: float) -> Deadline:
        """Дедлайн, отсчитывающий `seconds` от текущего monotonic-момента."""
        return cls(seconds)

    def remaining(self) -> float:
        """Остаток бюджета в секундах; никогда не опускается ниже 0."""
        return max(0.0, self._expires_at - time.monotonic())

    def expired(self) -> bool:
        """Бюджет исчерпан."""
        return self._expires_at <= time.monotonic()


@dataclass(frozen=True)
class DeadlinePolicy:
    """Политика общего бюджета сбора (§8.2: deadline 2s; скелет ADR-001).

    Поля:
        budget_s — бюджет нового Deadline в секундах (дефолт 2.0).
    """

    budget_s: float = 2.0

    def new_deadline(self) -> Deadline:
        """Новый Deadline на весь бюджет от текущего момента."""
        return Deadline(self.budget_s)


@dataclass(frozen=True)
class FailedItem:
    """Частичный отказ источника (ADR-007 §2, §3.3.3).

    Поля:
        item_id — идентификатор элемента (сервис/файл/цель пробы).
        reason — человекочитаемая причина отказа элемента.
        failure_kind — классификация отказа; None — не определена.
    """

    item_id: str
    reason: str
    failure_kind: FailureKind | None = None


T = TypeVar("T")


def _utc_now() -> datetime:
    """Текущий момент в UTC (timezone-aware)."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class SourceOutcome(Generic[T]):
    """Типизированный исход порта-источника (ADR-007 §2, §3.3.3).

    Поля:
        kind — исход: not_queried / success / empty / partial / unavailable.
        data — данные результата; None при unavailable/not_queried.
        reason — человекочитаемая причина деградации/отказа.
        failure_kind — классификация отказа (``FailureKind``).
        observed_at — момент наблюдения (timezone-aware datetime).
        stale — результат устарел относительно порога свежести (§11.3).
        failed_items — частичные отказы (например, сервисы Master).

    Фабрики :meth:`success`, :meth:`empty`, :meth:`partial`,
    :meth:`unavailable`, :meth:`not_queried` фиксируют согласованные
    комбинации ``kind``/``data`` и не теряют причину на границе порта.
    """

    kind: OutcomeKind
    data: T | None = None
    reason: str | None = None
    failure_kind: FailureKind | None = None
    observed_at: datetime = field(default_factory=_utc_now)
    stale: bool = False
    failed_items: tuple[FailedItem, ...] = ()

    @classmethod
    def success(cls, data: T, *, observed_at: datetime | None = None, stale: bool = False) -> SourceOutcome[T]:
        """Успешный непустой результат."""
        return cls(
            kind=OutcomeKind.SUCCESS,
            data=data,
            observed_at=observed_at if observed_at is not None else _utc_now(),
            stale=stale,
        )

    @classmethod
    def empty(
        cls,
        data: T | None = None,
        *,
        reason: str | None = None,
        observed_at: datetime | None = None,
    ) -> SourceOutcome[T]:
        """Успешный пустой результат (не ошибка и не unavailable)."""
        return cls(
            kind=OutcomeKind.EMPTY,
            data=data,
            reason=reason,
            observed_at=observed_at if observed_at is not None else _utc_now(),
        )

    @classmethod
    def partial(
        cls,
        data: T,
        *,
        reason: str | None = None,
        failure_kind: FailureKind | None = None,
        failed_items: tuple[FailedItem, ...] = (),
        observed_at: datetime | None = None,
        stale: bool = False,
    ) -> SourceOutcome[T]:
        """Часть данных получена, часть элементов не опрошена."""
        return cls(
            kind=OutcomeKind.PARTIAL,
            data=data,
            reason=reason,
            failure_kind=failure_kind,
            observed_at=observed_at if observed_at is not None else _utc_now(),
            stale=stale,
            failed_items=tuple(failed_items),
        )

    @classmethod
    def unavailable(
        cls,
        *,
        reason: str | None = None,
        failure_kind: FailureKind | None = None,
        observed_at: datetime | None = None,
        failed_items: tuple[FailedItem, ...] = (),
    ) -> SourceOutcome[T]:
        """Данных нет: источник недоступен/не сконфигурирован."""
        return cls(
            kind=OutcomeKind.UNAVAILABLE,
            data=None,
            reason=reason,
            failure_kind=failure_kind,
            observed_at=observed_at if observed_at is not None else _utc_now(),
            failed_items=tuple(failed_items),
        )

    @classmethod
    def not_queried(cls, *, observed_at: datetime | None = None) -> SourceOutcome[T]:
        """Источник не запрашивался (≠ успешный пустой результат)."""
        return cls(
            kind=OutcomeKind.NOT_QUERIED,
            data=None,
            observed_at=observed_at if observed_at is not None else _utc_now(),
        )


@dataclass(frozen=True)
class ExecutionContext:
    """Сквозной контекст выполнения: deadline + отмена (ADR-007 §4, §3.3.3).

    Создаётся в начале команды/use case до любых FS-операций и передаётся во
    все I/O-порты. Поля:
        deadline — общий бюджет сбора (``Deadline``).
        cancel_event — событие отмены; ``remaining()==0`` и ``expired()==True``
            при установленном событии.
    """

    deadline: Deadline
    cancel_event: threading.Event = field(default_factory=threading.Event, compare=False, repr=False)

    def remaining(self) -> float:
        """Остаток бюджета; 0 при отмене или истёкшем deadline."""
        if self.cancel_event.is_set():
            return 0.0
        return self.deadline.remaining()

    def expired(self) -> bool:
        """Бюджет исчерпан или запрошена отмена."""
        return self.cancel_event.is_set() or self.deadline.expired()


class ServiceState(StrEnum):
    """Агрегатное состояние сервиса (§3.1, Приложение D).

    Машинные значения используются дословно в `--json`; приходят из агрегации
    контейнеров (T2, §4.2 tech spec P2). Человеческий текст (`crash-loop`,
    `not deployed`), маркер и цвет — презентация `ui/` (T11). `unknown`
    всегда несёт причину.
    """

    RUNNING = "running"
    DEGRADED = "degraded"
    STARTING = "starting"
    RESTARTING = "restarting"
    NOT_DEPLOYED = "not_deployed"
    EXITED = "exited"
    UNHEALTHY = "unhealthy"
    CRASH_LOOP = "crash_loop"
    UNKNOWN = "unknown"


class HealthState(StrEnum):
    """Состояние health-проверки (§3.1, Приложение D).

    `unknown` несёт `reason` (§5.2); `not_configured` — факт конфигурации
    (нет `health.endpoint`); `not_applicable` — порт-сервис, TCP-проверка
    пройдена (§4.3 tech spec P2).
    """

    OK = "ok"
    FAILING = "failing"
    UNKNOWN = "unknown"
    NOT_CONFIGURED = "not_configured"
    NOT_APPLICABLE = "not_applicable"


class ProbeKind(StrEnum):
    """Вид прямой health-пробы (§3.2 tech spec P2): HTTP GET или TCP-connect."""

    HTTP = "http"
    TCP = "tcp"


class ProjectRootSource(StrEnum):
    """Источник определения project root для `platform2 info` (§3.3, §7 tech spec P2)."""

    FLAG = "flag"
    ENV = "env"
    MARKER = "marker"
    CONFIG = "config"
    CWD = "cwd"


@dataclass(frozen=True)
class RoutingEntry:
    """Запись routing из манифеста сервиса (Приложение B, §3.2 tech spec P2).

    Поля:
        type — тип маршрута: domain / subfolder / port / path / auto_subdomain.
        domain — домен для типа domain (и path).
        base_domain — базовый домен для subfolder/auto_subdomain.
        path — путь для subfolder (и path).
        port — внешний порт для типа port.
        internal_port — порт контейнера, на который проксирует Caddy.
        container_name — имя контейнера-бэкенда (обязательное в манифесте,
            кроме type: port).
        auto_subdomain — legacy-флаг из манифеста (в канонической записи False:
            тип хранится в ``type``).
        strip_prefix — удалять ли префикс пути при проксировании (default true).
    """

    type: Routing
    domain: str | None = None
    base_domain: str | None = None
    path: str | None = None
    port: int | None = None
    internal_port: int | None = None
    container_name: str | None = None
    auto_subdomain: bool = False
    strip_prefix: bool = True


@dataclass(frozen=True)
class ServiceManifest:
    """Полный манифест сервиса (Приложение B, §3.2 tech spec P2).

    Различает два разных состояния routing:
        routing is None — поле в манифесте забыто (warning `manifest/routing`);
        routing_none is True — осознанное `routing: none` (note, порт-сервис).

    Поля:
        name — имя сервиса (равно имени каталога).
        visibility — видимость из манифеста.
        routing — список записей routing; None — поле отсутствует.
        routing_none — манифест явно задаёт `routing: none`.
        health_endpoint — путь `health.endpoint`; None — health не настроен.
        backup_enabled — `backup.enabled`; None — секция backup отсутствует.
        declared_visibility — visibility, объявленная в service.yml (для
            finding ``manifest/visibility-dir``); None — брать ``visibility``.
        unresolved_env — имена неразрешённых env-placeholder'ов (без сырых
            ``${...}``): URL не выводится, finding ``manifest/unresolved-env``.
        diagnostics — сохранённые диагностики нормализации/валидации
            (коды и детали не теряются, M7).
    """

    name: str
    visibility: Visibility
    routing: list[RoutingEntry] | None = None
    routing_none: bool = False
    health_endpoint: str | None = None
    backup_enabled: bool | None = None
    declared_visibility: Visibility | None = None
    unresolved_env: tuple[str, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True)
class ContainerFact:
    """Факт одного контейнера Docker из пакетного сбора (§3.2 tech spec P2).

    Поля:
        id — идентификатор контейнера.
        name — имя контейнера.
        compose_project — значение метки `com.docker.compose.project`; None — метки нет.
        labels — все метки контейнера.
        state — сырое состояние Docker (`running`, `exited`, `created`, …).
        health — сырое health-состояние (`healthy`, `unhealthy`, `starting`); None — не задано.
        exit_code — код выхода; None для работающего контейнера.
        restart_count — число рестартов контейнера.
        networks — карта «имя сети → IP контейнера».
        published_ports — пары `(host_port, container_port)`.
        mem_usage — потребление памяти в байтах; None при недоступности stats.
        mem_limit — лимит памяти в байтах; None при недоступности stats.
        log_size — размер логов в байтах; None при недоступности.
    """

    id: str
    name: str
    compose_project: str | None
    labels: Mapping[str, str]
    state: str
    health: str | None
    exit_code: int | None
    restart_count: int
    networks: Mapping[str, str]
    published_ports: list[tuple[int, int]]
    mem_usage: int | None = None
    mem_limit: int | None = None
    log_size: int | None = None


@dataclass(frozen=True)
class ProbeTarget:
    """Цель прямой health-пробы (§3.2 tech spec P2, стратегия Q6 §4.3).

    Поля:
        host — хост пробы (IP контейнера или 127.0.0.1).
        port — порт пробы.
        kind — вид пробы: http / tcp.
        path — путь HTTP GET; None для TCP.
    """

    host: str
    port: int
    kind: ProbeKind
    path: str | None = None


@dataclass(frozen=True)
class HealthResult:
    """Результат health-проверки с provenance (§3.2 tech spec P2).

    Поля:
        state — состояние health.
        reason — причина для `unknown`/`failing`; иначе None.
        source — источник наблюдения (direct_probe или master).
        observed_at — момент наблюдения (timezone-aware datetime).
        stale — результат устарел относительно порога свежести (§11.3).
        history — человекочитаемая история из Master («падает 12 мин»); None — нет.
        failure_kind — классификация отказа пробы (ADR-007 §3); None для
            ``ok``/``not_applicable``.
        history_source — источник истории (``master``); наличие истории не
            меняет ``source`` результата (остаётся ``direct_probe``, M6).
        history_observed_at — момент наблюдения истории из Master; None — нет.
        history_stale — история устарела относительно ``health.stale_after``.
    """

    state: HealthState
    source: ObservationSource
    observed_at: datetime
    reason: str | None = None
    stale: bool = False
    history: str | None = None
    failure_kind: FailureKind | None = None
    history_source: ObservationSource | None = None
    history_observed_at: datetime | None = None
    history_stale: bool = False


@dataclass(frozen=True)
class ServiceMatch:
    """Сопоставление сервиса с его контейнерами (§3.2 tech spec P2, §11.6.1).

    Поля:
        service — сервис.
        containers — сопоставленные ему контейнеры.
    """

    service: ServiceRef
    containers: list[ContainerFact]


@dataclass(frozen=True)
class ComposeFacts:
    """Факты docker-compose сервиса для network-проверок (T8, §3.2, §5.3 tech spec P2).

    Собираются адаптером заранее: I/O в ``core/validators`` запрещён.
    ``present`` различает отсутствие compose-файла и отсутствие объявления
    сети — иначе ``network/external`` ложно срабатывал бы у сервисов без
    compose (v1 в этом случае давал note, не error).

    Поля:
        project — имя compose-проекта сервиса (обычно равно имени сервиса).
        platform_network_external — в ``networks`` объявлена
            ``platform_network: external: true``.
        present — файл ``docker-compose.yml`` существует и разобран.
    """

    project: str
    platform_network_external: bool
    present: bool = True


@dataclass(frozen=True)
class ContainerRef:
    """Краткая ссылка на контейнер внутри строки status (§3.3 tech spec P2).

    Поля:
        name — имя контейнера.
        state — сырое состояние Docker.
        health — сырое health-состояние; None — не задано.
        restart_count — число рестартов.
    """

    name: str
    state: str
    health: str | None = None
    restart_count: int = 0


@dataclass(frozen=True)
class SectionResult:
    """Результат одной секции отчёта (§3.3, §10.4 спеки).

    Отдельного поля `warnings` нет: предупреждения — это `Finding` с
    `level=warning`.

    Поля:
        state — состояние сборки секции: complete / partial / unavailable.
        data — типизированные данные секции; None — данных нет.
        observations — наблюдения по каждому источнику секции.
        findings — проблемы и предупреждения секции.
    """

    state: SectionState
    data: object | None = None
    observations: list[Observation] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


@dataclass(frozen=True)
class ValidationSummary:
    """Сводка ValidationReport (§3.3, §10.4 спеки).

    Поля:
        errors — число findings уровня error.
        warnings — число findings уровня warning.
        notes — число findings уровня note.
        services_ok — число сервисов без findings.
        services_with_findings — число сервисов хотя бы с одним finding.
    """

    errors: int = 0
    warnings: int = 0
    notes: int = 0
    services_ok: int = 0
    services_with_findings: int = 0


@dataclass(frozen=True)
class ValidationReport:
    """Полный отчёт проверок (§3.3, §10.4 спеки); JSON-вид — §7 tech spec P2.

    Поля:
        started_at — начало проверки.
        finished_at — завершение проверки.
        scope — выбранные сервисы; None — вся платформа (all).
        observations — опрошенные источники и их свежесть.
        findings — найденные проблемы и предупреждения.
        summary — агрегаты по findings.
        schema_version — версия JSON-схемы (в P2 — 1).
    """

    started_at: datetime
    finished_at: datetime
    scope: list[ServiceRef] | None = None
    observations: list[Observation] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    summary: ValidationSummary = field(default_factory=ValidationSummary)
    schema_version: int = 1


@dataclass(frozen=True)
class StatusSummary:
    """Сводка StatusReport (§3.3 tech spec P2, формула §4.2).

    Поля:
        services_total — всего сервисов в scope.
        services_running — сервисов в состоянии running.
        attention — сервисов, требующих внимания (§8.3).
        problems — число проблем секции problems.
    """

    services_total: int = 0
    services_running: int = 0
    attention: int = 0
    problems: int = 0


@dataclass(frozen=True)
class StatusReport:
    """Отчёт команды `platform2 status` (§3.3, §10.4 спеки); JSON-вид — §7 tech spec P2.

    Поля:
        scope — выбранные сервисы; None — вся платформа (all).
        complete — все секции собраны как complete.
        sections — карта «имя секции → результат» (канонический порядок — ui/).
        summary — агрегаты сводки.
        sources — источники, задействованные в сборе.
        elapsed_s — длительность сбора в секундах.
    """

    scope: list[ServiceRef] | None = None
    complete: bool = True
    sections: Mapping[str, SectionResult] = field(default_factory=dict)
    summary: StatusSummary = field(default_factory=StatusSummary)
    sources: list[ObservationSource] = field(default_factory=list)
    elapsed_s: float = 0.0


@dataclass(frozen=True)
class ServiceStatusRow:
    """Строка секции `services` (§3.3 tech spec P2).

    Поля:
        service — сервис.
        visibility — видимость сервиса.
        state — агрегатное состояние.
        routing_label — человекочитаемая метка роутинга.
        url — URL из манифеста; None — URL нет (порт-сервис/забытое поле).
        containers — контейнеры сервиса.
        reason — причина ``unknown``/деградации (issue манифеста, Docker
            недоступен, состояние контейнеров); иначе None (M7/X11).
    """

    service: ServiceRef
    visibility: Visibility
    state: ServiceState
    routing_label: str
    url: str | None = None
    containers: list[ContainerRef] = field(default_factory=list)
    reason: str | None = None


@dataclass(frozen=True)
class HealthRow:
    """Строка секции `health` (§3.3 tech spec P2).

    Поля:
        service — сервис.
        result — результат health с provenance (source/observed_at/stale/history).
    """

    service: ServiceRef
    result: HealthResult


@dataclass(frozen=True)
class ResourceRow:
    """Строка секции `resources` (§3.3 tech spec P2).

    Поля без источника отсутствуют (None) — соответствующая колонка не рисуется
    (§5.8, регрессии ⁵⁻⁶).

    Поля:
        service — сервис.
        container — имя контейнера.
        mem_usage — потребление памяти в байтах.
        mem_limit — лимит памяти в байтах.
        log_size — размер логов в байтах.
        cpu_pct — загрузка CPU в процентах.
        disk — занимаемое место в байтах.
    """

    service: ServiceRef
    container: str
    mem_usage: int | None = None
    mem_limit: int | None = None
    log_size: int | None = None
    cpu_pct: float | None = None
    disk: int | None = None


@dataclass(frozen=True)
class BackupRow:
    """Строка секции `backups` (§3.3 tech spec P2), данные из Master.

    Без Master секция `unavailable`, строк нет.

    Поля:
        service — сервис.
        snapshot_id — идентификатор последнего снапшота.
        created_at — время создания снапшота.
        age_s — возраст снапшота в секундах.
        size — размер снапшота в байтах.
    """

    service: ServiceRef
    snapshot_id: str | None = None
    created_at: datetime | None = None
    age_s: float | None = None
    size: int | None = None


@dataclass(frozen=True)
class CatalogEntry:
    """Запись офлайн-каталога сервисов (§3.3 tech spec P2, JSON §7).

    Поля:
        name — имя сервиса.
        visibility — видимость сервиса.
        routing_label — человекочитаемая метка роутинга.
        path — каталог сервиса.
        manifest_path — путь к `service.yml`.
        url — URL из манифеста; None — URL нет.
        routes — записи routing из манифеста.
    """

    name: str
    visibility: Visibility
    routing_label: str
    path: Path
    manifest_path: Path
    url: str | None = None
    routes: list[RoutingEntry] = field(default_factory=list)


@dataclass(frozen=True)
class ServiceCatalog:
    """Отчёт команды `platform2 service list` (§3.3 tech spec P2).

    Поля:
        observed_at — момент чтения каталога.
        entries — записи каталога.
        source — источник каталога (filesystem).
    """

    observed_at: datetime
    entries: list[CatalogEntry] = field(default_factory=list)
    source: ObservationSource = ObservationSource.FILESYSTEM


@dataclass(frozen=True)
class DependencyStatus:
    """Статус внешней зависимости для `platform2 info` (§3.3, §5.1 tech spec P2).

    Поля:
        name — имя зависимости (docker, caddy, master, …).
        available — зависимость доступна.
        version — версия; None — неизвестна/недоступна.
        note — причина недоступности/деградации; иначе None.
        failure_kind — классификация отказа зависимости (ADR-007 §3).
        http_status — HTTP-код ответа зависимости (для Master); None — n/a.
    """

    name: str
    available: bool
    version: str | None = None
    note: str | None = None
    failure_kind: FailureKind | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class InfoPaths:
    """Пути окружения в InfoReport (§3.3, JSON §7 tech spec P2).

    Поля:
        ops_config — путь к ops-конфигу.
        user_config — путь к пользовательскому конфигу.
        cache_dir — каталог кэша.
        locks_dir — каталог lock-файлов.
        services_root — корень сервисов из резолвленного ``AppConfig``.
        core_root — корень ядра из ``AppConfig``.
        caddy_conf_d — каталог маршрутов Caddy из ``AppConfig``.
    """

    ops_config: Path | None = None
    user_config: Path | None = None
    cache_dir: Path | None = None
    locks_dir: Path | None = None
    services_root: Path | None = None
    core_root: Path | None = None
    caddy_conf_d: Path | None = None


@dataclass(frozen=True)
class EnvironmentFacts:
    """Факты окружения в InfoReport (§3.3, JSON §7 tech spec P2).

    Поля:
        no_color — вывод без цвета.
        term — значение TERM.
        platform_env — значение PLATFORM_ENV.
        ssl_verify — проверка TLS при обращении к Master.
        containerized — запуск из контейнера.
    """

    no_color: bool = False
    term: str | None = None
    platform_env: str | None = None
    ssl_verify: bool = True
    containerized: bool = False


@dataclass(frozen=True)
class InfoReport:
    """Отчёт команды `platform2 info` (§3.3, §5.2 tech spec P2; F14).

    Поля:
        cli_version — версия CLI.
        project_root — корень проекта.
        project_root_source — откуда определён корень.
        paths — пути конфигов/кэша/lock'ов.
        dependencies — статусы внешних зависимостей.
        environment — факты окружения.
    """

    cli_version: str
    project_root: Path
    project_root_source: ProjectRootSource
    paths: InfoPaths = field(default_factory=InfoPaths)
    dependencies: list[DependencyStatus] = field(default_factory=list)
    environment: EnvironmentFacts = field(default_factory=EnvironmentFacts)


class CaddyRouteOrigin(StrEnum):
    """Происхождение маршрута Caddy (M7, ADR-008 §6)."""

    GENERATED = "generated"
    SYNTHETIC = "synthetic"
    MANUAL = "manual"


class CaddyRouteKind(StrEnum):
    """Вид маршрута Caddy (M7): proxy-маршрут или synthetic site-обёртка."""

    PROXY_ROUTE = "proxy_route"
    SYNTHETIC_SITE = "synthetic_site"


@dataclass(frozen=True)
class CaddyRoute:
    """Маршрут из конфигов Caddy (§5.1 tech spec P2).

    Поля:
        domain — домен маршрута.
        path — путь маршрута.
        upstream — адрес бэкенда.
        source_file — файл `conf.d`, откуда прочитан маршрут; None у чистого парсера.
        origin — происхождение: generated / synthetic / manual (M7).
        kind — proxy_route / synthetic_site; synthetic site не участвует в
            ``caddy/orphan-route`` и не считается proxy-маршрутом.
    """

    domain: str
    path: str
    upstream: str
    source_file: Path | None = None
    origin: CaddyRouteOrigin = CaddyRouteOrigin.MANUAL
    kind: CaddyRouteKind = CaddyRouteKind.PROXY_ROUTE


@dataclass(frozen=True)
class MasterInfo:
    """Ответ Master API о себе для `platform2 info` (§5.1 tech spec P2).

    Поля:
        available — Master доступен.
        version — версия Master.
        api_version — версия API Master.
        compatible — совместимость major-версии API; None — не определена.
        note — причина недоступности/несовместимости; иначе None.
        http_status — HTTP-код ответа Master; None — сетевой отказ/нет ответа.
        failure_kind — классификация отказа (transport/timeout/http_non_2xx/
            unknown); None — успешный ответ.
    """

    available: bool
    version: str | None = None
    api_version: str | None = None
    compatible: bool | None = None
    note: str | None = None
    http_status: int | None = None
    failure_kind: FailureKind | None = None


@dataclass(frozen=True)
class HealthSnapshot:
    """Обёртка данных обогащения health от Master (§5.1, §11.6.4, §15.1 tech spec P2).

    Роут Master для снапшота — заглушка: до появления контракта сюда попадают
    только доступные поля; при 404/недоступности Master возвращается None.

    Поля:
        state — состояние health из Master; None — неизвестно.
        history — человекочитаемая история; None — нет данных.
        observed_at — время снапшота; None — неизвестно.
        probe_match — совпадает ли снапшот с результатом прямой пробы; None — неизвестно.
        note — причина отсутствия/частичности данных; иначе None.
    """

    state: HealthState | None = None
    history: str | None = None
    observed_at: datetime | None = None
    probe_match: bool | None = None
    note: str | None = None
