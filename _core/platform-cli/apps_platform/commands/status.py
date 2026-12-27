"""Команда ``platform2 status``: тонкий Typer-обработчик и ``StatusUseCase`` (T9).

Сбор секций — §4.5 tech spec P2: параллельный опрос источников через
``ThreadPoolExecutor`` (N10) с **общим** дедлайном (``ctx.deadline_policy`` →
``UserPrefs.deadline_s``, §8.2); пробы — §4.6; матрица деградации — §9 tech
spec и §11.2 спеки. Use case не печатает (ADR-003): результат — ``StatusReport``,
рендер — реестр ``ctx.renderers`` (T11), запись в потоки — только ``cli.py``.

Сквозной ``ExecutionContext`` (ADR-007 §4, T3.3): создаётся в **начале** ``run``
до любых FS-операций и передаётся во все I/O-порты. Результат источника —
``SourceOutcome[T]`` (ADR-007 §2): секции маппятся по outcome-таблице
(``success``/``empty`` → COMPLETE, ``partial`` → PARTIAL, ``unavailable`` →
UNAVAILABLE, ``not_queried`` → секция/источник не строится); ``complete``
отчёта — только если все запрошенные секции COMPLETE; ``sources`` — только
запрошенные источники (outcome ≠ not_queried) в устойчивом порядке.
``_await_one``/``_await_all`` проверяют deadline/cancel **до** принятия даже
завершённого future, ждут ``max(0, remaining)``, отменяют future; пул
останавливается ``shutdown(wait=False, cancel_futures=True)``.

Матрица деградации §11.2 (status × источник):

===========  ==========  =================================================
Источник     Роль        Отказ → поведение секции
===========  ==========  =================================================
filesystem   обязателен  ``config_not_found``, exit 3 (не деградирует)
docker       опциональный  секции partial/unavailable, ``Observation`` с
                         причиной/failure_kind, exit 0; ``--strict`` → exit 3
caddy        опциональный  ``problems`` partial (проверки caddy/*
                         пропущены), exit 0; ``--strict`` → exit 3
master       опциональный  ``backups`` unavailable/partial; ``health``
                         собирается прямыми пробами без обогащения (C1, §2)
direct_probe опциональный  ``health`` partial/unavailable, причина в
                         ``Observation`` и в ``HealthResult.reason``
===========  ==========  =================================================

T3.4 (M4–M7, X11): отказ Docker stats деградирует только секцию ``resources``
(``partial``/``unavailable``, строки без метрик), не теряя факты
``services``/``health``/``problems``; ``ScopeSelection.explicit_service`` —
факт наличия аргумента ``service`` (не ``len(scope)==1``); ``--sections``
дедуплицируется в каноническом порядке, пустой/неизвестный ввод → exit 2;
``summary`` считается только по собранным секциям; история Master несёт
``history_source``/``history_observed_at``/``history_stale`` и не подменяет
``source=direct_probe``; ``ServiceStatusRow.reason`` заполняется из
issue/причины ``unknown``/деградации.

Правила состояния секции (``SectionResult.state``): ``unavailable`` — данных
нет ни от одного источника секции; ``partial`` — есть данные, но источник или
дедлайн не дали полного сбора; ``complete`` — сбор полон. ``complete: false``
отчёта — любая не-``complete`` секция (§8.3). Для ``health``: дедлайн →
``partial`` («незавершённые → unknown "дедлайн исчерпан"», §4.3); пробы
требовались, но невозможны и обогащения Master нет → ``unavailable``; только
конфигурационные/структурные факты (``not_configured``, «не задеплоен») →
``complete``.

Политика exit (§8.3, §12.4; владелец — :func:`exit_code`): по умолчанию
partial → exit 0 (с явным ``complete: false`` и причинами); ``--strict`` и
хотя бы одна ``unavailable``-секция → exit 3; partial даже под ``--strict`` —
exit 0; findings не влияют на exit status'а. Ошибки аргументов —
``section_unknown`` / ``service_not_found`` (exit 2, подсказка в hint). Команда
не вызывает prompt (``--yes``/``--no-input`` не нужны, §12.5).

Канонический порядок секций (§6): ``services, health, problems, resources,
backups``; порядок печати всегда канонический, ``resources`` собирается только
при явном ``--sections resources`` (дорогая: ``docker stats``, §8.1). Дефолт
секций — ``UserPrefs.sections`` (``services, health, problems``); неизвестная
секция в ``--sections`` → exit 2, в конфиге — терпимо (§8.2).

Пробы (§4.3/§4.6): цель — манифест (``container_name``, ``internal_port``,
``health.endpoint``) + факты Docker (IP, published); primary — IP контейнера +
``internal_port``, fallback — ``127.0.0.1:<host_port>``; HTTP-сервис с
``health.endpoint`` → GET (2xx → ok, иначе failing); запись ``routing`` типа
``port`` с ``internal_port`` → TCP-connect (``not_applicable``/failing);
``routing: none`` без заявленного порта и HTTP без ``health.endpoint`` →
``not_configured`` (пробы нет, §9.1: «health не настроен»); сервис без
контейнеров → ``unknown: сервис не задеплоен``; Docker недоступен →
``unknown: Docker недоступен``. ``unknown`` всегда несёт причину (§5.2).
Fallback-цель выполняется **только** если primary ``state=FAILING`` и
``failure_kind in {transport_unreachable, timeout}`` (HTTP 500 fallback не
запускает; ADR-007 §3).

URL-колонка — только из манифеста (§4.4): правило реализует
``sources/filesystem.url_columns`` и отдаётся портом в ``catalog()``; Caddy в
вычислении URL не участвует (§2 п.5). ``problems`` — строгое подмножество T8
по флагам реестра ``core.validators.CHECKS`` (``manifest/*``,
``caddy/duplicate-domain``, ``caddy/orphan-route``, ``network/membership``,
``runtime/running``; §15.1). Факты ``ComposeFacts`` для ``network.check`` status
не разбирает (вне бюджета §8.1): передаётся ``present=False`` —
``network/external`` в подмножество problems не входит.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import typer

from apps_platform.core import matching
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CatalogEntry,
    ComposeFacts,
    ContainerFact,
    ContainerRef,
    ExecutionContext,
    FailureKind,
    Finding,
    FindingLevel,
    HealthResult,
    HealthRow,
    HealthState,
    ManifestIssue,
    Observation,
    ObservationSource,
    OutcomeKind,
    ProbeKind,
    ProbeTarget,
    ResourceRow,
    Routing,
    ScopeSelection,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    ServiceState,
    ServiceStatusRow,
    SourceOutcome,
    StatusReport,
    StatusSummary,
)
from apps_platform.core.validators import CHECKS
from apps_platform.core.validators import caddy as caddy_validators
from apps_platform.core.validators import manifest as manifest_validators
from apps_platform.core.validators import network as network_validators
from apps_platform.core.validators import runtime as runtime_validators
from apps_platform.ui import widgets
from apps_platform.ui.renderers import RendererRegistry, RenderFormat

if TYPE_CHECKING:
    from apps_platform.cli import Ctx, GlobalOpts
    from apps_platform.ui.console import ColorPolicy

logger = logging.getLogger(__name__)

#: Канонический порядок секций status (§6 tech spec P2) — порядок печати.
CANONICAL_SECTIONS: tuple[str, ...] = ("services", "health", "problems", "resources", "backups")

#: Число потоков параллельного опроса источников/проб (N10, §17.1).
_MAX_WORKERS: int = 10

#: Причина ``unknown``/``Observation`` при исчерпании общего дедлайна (§4.3).
_REASON_DEADLINE: str = "дедлайн исчерпан"

#: Причина ``unknown``/``Observation`` при отмене сбора.
_REASON_CANCELLED: str = "сбор отменён"

#: Причина ``unknown`` при недоступном Docker (§4.3 п.8, дословно).
_REASON_DOCKER: str = "Docker недоступен"

#: Причина ``unknown`` для сервиса без контейнеров (§4.3 п.7, дословно).
_REASON_NOT_DEPLOYED: str = "сервис не задеплоен"

#: ``Observation.note`` health при отсутствии обогащения Master (§7 tech spec).
_NOTE_NO_SNAPSHOT: str = "health-snapshot недоступен, обогащения нет"

#: ``Observation.note`` backups при пустом ответе Master (порт ``last_backups``).
_NOTE_NO_BACKUPS: str = "нет данных о снапшотах (Master недоступен или снапшотов нет)"

#: ``Observation.note`` успешного пустого результата (``OutcomeKind.EMPTY``).
_NOTE_EMPTY_SOURCE: str = "источник пуст"

#: Секционные заметки для ``empty`` (ADR-008 §7 / §3.3.3).
_NOTE_CADDY_EMPTY: str = "маршрутов нет"
_NOTE_BACKUPS_EMPTY: str = "снапшотов нет"
_NOTE_CONTAINERS_EMPTY: str = "контейнеров нет"

#: Человеческие причины маркеров ``ManifestIssue`` — fallback, если detail пуст.
_ISSUE_TEXT: dict[str, str] = {
    "invalid-yaml": "YAML не разобран",
    "invalid-name": "поле name отсутствует или не проходит правила имени",
    "invalid-visibility": "поле visibility отсутствует или вне закрытого набора",
    "invalid-routing": "поле routing структурно некорректно",
}

#: Маркер T3/M7: ``service.yml`` отсутствует (совпадает с ``ISSUE_MISSING``).
_ISSUE_MISSING: str = "missing"


@dataclass(frozen=True)
class _ProbePlan:
    """Заявленная в манифесте цель пробы (§4.6): вид, порт, путь, контейнер."""

    kind: ProbeKind
    port: int
    path: str | None
    container_name: str | None


@dataclass(frozen=True)
class _Call:
    """Итог одного вызова опционального источника (§9): значение/outcome либо причина."""

    ok: bool
    value: Any = None
    error: BaseException | None = None
    timed_out: bool = False
    cancelled: bool = False

    @classmethod
    def empty(cls) -> _Call:
        """Источник не запрашивался (его секция не в ``--sections``)."""
        return cls(ok=True, value=SourceOutcome.not_queried())


@dataclass
class _ProbeFlags:
    """Флаги сбора health-секции для состояния ``partial``/``unavailable``."""

    probe_intent: int = 0
    probes_ran: int = 0
    probe_deadline: bool = False
    probe_cancelled: bool = False
    degraded: bool = False
    degraded_reason: str | None = None


def exit_code(report: StatusReport, *, strict: bool) -> int:
    """Политика exit status'а (§8.3, §12.4).

    Partial (``complete: false``) → exit 0 с явно описанными причинами;
    ``--strict`` и хотя бы одна ``unavailable``-секция → exit 3; partial даже
    под ``--strict`` — exit 0 (полный контроль полноты — ``complete`` в JSON).
    Findings не влияют на exit (для гейта — ``diag validate --fail-on``).
    """
    if strict and any(section.state is SectionState.UNAVAILABLE for section in report.sections.values()):
        return 3
    return 0


class StatusUseCase:
    """Сбор ``StatusReport`` по §4.5 tech spec P2 без печати (ADR-003).

    Порты берутся из ``Ctx`` (принцип §10.6: тесты подменяют адаптеры через
    конструктор ``build_ctx(adapters=…)``, не патч). Файловая система —
    обязательный источник: её отказ — ``config_not_found`` (exit 3) и не
    деградирует в partial (матрица §11.2). ``ExecutionContext`` создаётся в
    начале ``run`` до FS-операций (ADR-007 §4).
    """

    def __init__(self, ctx: Ctx) -> None:
        self._ctx = ctx

    def run(
        self,
        *,
        service: str | None = None,
        sections: str | Sequence[str] | None = None,
    ) -> StatusReport:
        """Собрать отчёт: секции, deadline, partial (§4.5–§4.6, §8.3).

        Args:
            service: имя одного сервиса (``platform2 status <SERVICE>``, §4);
                ``None`` — все сервисы discovery (core + public + internal).
            sections: запрошенные секции — строка через запятую или
                последовательность; ``None`` — ``UserPrefs.sections``.
                Неизвестная секция → ``PlatformError(section_unknown)``,
                exit 2 (в конфиге неизвестные секции терпимы, §8.2).

        Returns:
            ``StatusReport``: секции в каноническом порядке, provenance у
            каждой секции (``Observation`` обязателен для каждого опрошенного
            источника — и успех, и отказ), ``complete: false`` при любой
            не-complete секции.

        Raises:
            PlatformError: ``invalid_value`` / ``section_unknown`` /
                ``service_not_found`` (exit 2); ``config_not_found`` (exit 3) —
                файловая система недоступна.
        """
        started = time.monotonic()
        now = datetime.now(UTC)
        # ADR-007 §4: контекст создаётся в начале run ДО любых FS-операций.
        exec_ctx = ExecutionContext(deadline=self._ctx.deadline_policy.new_deadline())
        requested = self._requested_sections(sections)
        refs = self._list_refs(exec_ctx)
        selection = self._resolve_scope(refs, service)
        manifests, issues, catalog = self._read_filesystem(exec_ctx)
        return self._collect(
            selection,
            requested,
            manifests,
            issues,
            catalog,
            now=now,
            started=started,
            exec_ctx=exec_ctx,
        )

    # --- аргументы и файловая система (обязательный источник) ---------------

    def _requested_sections(self, sections: str | Sequence[str] | None) -> tuple[str, ...]:
        """Запрошенные секции в каноническом порядке; пустой/неизвестный ввод → exit 2.

        CLI ``--sections``: пустая строка/``,``/пробелы → ``PlatformError``
        (``invalid_value``, exit 2), без «успешного ``complete: true``»;
        неизвестная секция → ``section_unknown``; валидные секции
        дедуплицируются в каноническом порядке. Конфиг (``None``) терпим к
        неизвестным именам (§8.2); пустой выбор из конфига → дефолтные секции.
        """
        if sections is None:
            known = {name for name in self._ctx.config.user_prefs.sections if name in CANONICAL_SECTIONS}
            if not known:
                known = {"services", "health", "problems"}
            return tuple(name for name in CANONICAL_SECTIONS if name in known)
        raw_items = [sections] if isinstance(sections, str) else list(sections)
        raw = [piece.strip() for item in raw_items for piece in str(item).split(",")]
        if not any(raw):
            raise PlatformError(
                code="invalid_value",
                message="Пустой список секций: укажите хотя бы одну секцию.",
                object="--sections",
                hint=f"допустимые секции: {', '.join(CANONICAL_SECTIONS)}",
            )
        unknown = [name for name in raw if name and name not in CANONICAL_SECTIONS]
        if unknown:
            name = unknown[0]
            raise PlatformError(
                code="section_unknown",
                message=f"Неизвестная секция: {name!r}",
                object=name,
                hint=f"допустимые секции: {', '.join(CANONICAL_SECTIONS)}",
            )
        chosen = {name for name in raw if name}
        return tuple(name for name in CANONICAL_SECTIONS if name in chosen)

    def _list_refs(self, exec_ctx: ExecutionContext) -> list[ServiceRef]:
        """Все сервисы проекта; отказ ФС → ``config_not_found`` (exit 3, §11.2)."""
        try:
            return self._ctx.discovery.list_services(exec_ctx)
        except PlatformError as exc:
            if exc.code == "config_not_found":
                raise
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc.message}",
                cause=exc,
            ) from exc
        except Exception as exc:
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc}",
                cause=exc,
            ) from exc

    def _resolve_scope(self, refs: Sequence[ServiceRef], service: str | None) -> ScopeSelection:
        """Scope отчёта: один сервис (exit 2 при отсутствии) или все сервисы.

        ``ScopeSelection.explicit_service`` — факт наличия аргумента ``service``
        (M5), а не ``len(scope) == 1``: платформа с одним сервисом без
        аргумента не должна терять глобальные findings/историю.
        """
        if service is None:
            return ScopeSelection(services=tuple(refs), explicit_service=False)
        for ref in refs:
            if ref.name == service:
                return ScopeSelection(services=(ref,), explicit_service=True)
        raise PlatformError(
            code="service_not_found",
            message=f"Сервис {service!r} не найден",
            object=service,
            hint="platform2 service list --json",
        )

    def _read_filesystem(
        self,
        exec_ctx: ExecutionContext,
    ) -> tuple[list[tuple[ServiceRef, ServiceManifest]], list[ManifestIssue], ServiceCatalog]:
        """Манифесты, ``ManifestIssue`` битых манифестов и каталог URL (§4.4)."""
        try:
            manifests = self._ctx.discovery.list_manifests(exec_ctx)
            issues = self._ctx.discovery.manifest_issues()
            catalog = self._ctx.discovery.catalog(exec_ctx)
        except PlatformError as exc:
            if exc.code == "config_not_found":
                raise
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc.message}",
                cause=exc,
            ) from exc
        except Exception as exc:
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc}",
                cause=exc,
            ) from exc
        return manifests, issues, catalog

    # --- параллельный сбор (N10) с общим дедлайном ---------------------------

    def _collect(
        self,
        selection: ScopeSelection,
        requested: Sequence[str],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[ManifestIssue],
        catalog: ServiceCatalog,
        *,
        now: datetime,
        started: float,
        exec_ctx: ExecutionContext,
    ) -> StatusReport:
        """Параллельный опрос источников (§4.5) → секции → сводка → отчёт."""
        scope = list(selection.services)
        explicit_service = selection.explicit_service
        wanted = set(requested)
        need_docker = bool(wanted & {"services", "health", "problems", "resources"})
        need_caddy = "problems" in wanted
        need_probe_wave = "health" in wanted
        need_stats = "resources" in wanted
        need_snapshot = "health" in wanted
        need_backups = "backups" in wanted

        pool = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
        try:
            futures: dict[str, Any] = {}
            if need_docker:
                futures["docker"] = pool.submit(self._ctx.docker.container_facts, exec_ctx)
            if need_caddy:
                futures["caddy"] = pool.submit(self._ctx.caddy.routes, exec_ctx)
            if need_snapshot:
                futures["snapshot"] = pool.submit(self._ctx.master.health_snapshot, exec_ctx)
            if need_backups:
                futures["backups"] = pool.submit(self._ctx.master.last_backups, exec_ctx)
            calls = _await_all(futures, exec_ctx)

            facts_result = calls.get("docker", _Call.empty())
            caddy_result = calls.get("caddy", _Call.empty())
            snapshot_result = calls.get("snapshot", _Call.empty())
            backups_result = calls.get("backups", _Call.empty())

            facts_outcome = _outcome_from_call(facts_result, now)
            facts = _outcome_data(facts_outcome)
            facts_list = list(facts) if isinstance(facts, list) else []
            matches, _unmatched = matching.match_containers(facts_list, scope)
            probe_rows, probe_flags = self._probe_wave(
                pool,
                exec_ctx,
                scope,
                manifests,
                issues,
                matches,
                docker_ok=_usable(facts_outcome),
                enabled=need_probe_wave,
                now=now,
            )
            if need_stats:
                stats_result = _await_one(pool.submit(self._ctx.docker.service_stats, matches, exec_ctx), exec_ctx)
            else:
                stats_result = _Call.empty()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        sections, summary, sources = self._build_sections(
            scope=scope,
            explicit_service=explicit_service,
            requested=requested,
            manifests=manifests,
            issues=issues,
            catalog=catalog,
            matches=matches,
            facts_result=facts_result,
            caddy_result=caddy_result,
            snapshot_result=snapshot_result,
            backups_result=backups_result,
            stats_result=stats_result,
            probe_rows=probe_rows,
            probe_flags=probe_flags,
            now=now,
        )
        complete = all(section.state is SectionState.COMPLETE for section in sections.values())
        return StatusReport(
            scope=list(scope) if explicit_service else None,
            complete=complete,
            sections=sections,
            summary=summary,
            sources=sources,
            elapsed_s=time.monotonic() - started,
        )

    def _probe_wave(
        self,
        pool: ThreadPoolExecutor,
        exec_ctx: ExecutionContext,
        scope: Sequence[ServiceRef],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[ManifestIssue],
        matches: Sequence[ServiceMatch],
        *,
        docker_ok: bool,
        enabled: bool,
        now: datetime,
    ) -> tuple[dict[str, HealthResult], _ProbeFlags]:
        """Пробы по сервисам параллельно (§4.6) → результаты и флаги сбора."""
        flags = _ProbeFlags()
        if not enabled:
            return {}, flags
        manifest_by_name = {ref.name: manifest for ref, manifest in manifests}
        issue_by_name = {issue.ref.name: issue for issue in issues}
        match_by_name = {match.service.name: match for match in matches}
        rows: dict[str, HealthResult] = {}
        futures: dict[str, Any] = {}
        for ref in scope:
            # ADR-007 §4: per-service цикл проверяет ctx перед каждой итерацией
            # и прекращает набор новых задач при истечении/отмене.
            if exec_ctx.expired():
                _mark_stopped(flags, exec_ctx)
                reason = _context_stop_reason(exec_ctx)
                _degrade(flags, reason)
                rows[ref.name] = _unknown_row(
                    reason,
                    ObservationSource.DIRECT_PROBE,
                    failure_kind=_context_stop_kind(exec_ctx),
                )
                continue
            manifest = manifest_by_name.get(ref.name)
            if manifest is None:
                rows[ref.name] = _unknown_row(
                    self._unknown_manifest_reason(ref, issue_by_name),
                    ObservationSource.FILESYSTEM,
                    failure_kind=FailureKind.UNKNOWN,
                )
                continue
            plan, issue = _probe_plan(manifest)
            if issue is not None:
                rows[ref.name] = _unknown_row(issue, ObservationSource.FILESYSTEM, failure_kind=FailureKind.UNKNOWN)
                continue
            if plan is None:
                rows[ref.name] = HealthResult(
                    state=HealthState.NOT_CONFIGURED,
                    source=ObservationSource.FILESYSTEM,
                    observed_at=now,
                    failure_kind=FailureKind.NOT_CONFIGURED,
                )
                continue
            flags.probe_intent += 1
            if not docker_ok:
                _degrade(flags, _REASON_DOCKER)
                rows[ref.name] = _unknown_row(
                    _REASON_DOCKER,
                    ObservationSource.DOCKER,
                    failure_kind=FailureKind.UNKNOWN,
                )
                continue
            match = match_by_name.get(ref.name)
            if match is None or not match.containers:
                rows[ref.name] = _unknown_row(
                    _REASON_NOT_DEPLOYED,
                    ObservationSource.DOCKER,
                    failure_kind=FailureKind.UNKNOWN,
                )
                continue
            primary, fallback, target_error = _targets(plan, match)
            if primary is None and fallback is None:
                reason = target_error or "цель пробы не определена"
                _degrade(flags, reason)
                rows[ref.name] = _unknown_row(
                    reason,
                    ObservationSource.DIRECT_PROBE,
                    failure_kind=FailureKind.NOT_CONFIGURED,
                )
                continue
            if exec_ctx.expired():
                _mark_stopped(flags, exec_ctx)
                reason = _context_stop_reason(exec_ctx)
                _degrade(flags, reason)
                rows[ref.name] = _unknown_row(
                    reason,
                    ObservationSource.DIRECT_PROBE,
                    failure_kind=_context_stop_kind(exec_ctx),
                )
                continue
            futures[ref.name] = pool.submit(_run_probe, self._ctx.prober, primary, fallback, exec_ctx)
        for name, future in futures.items():
            call = _await_one(future, exec_ctx)
            if call.timed_out or call.cancelled:
                if call.cancelled:
                    flags.probe_cancelled = True
                    reason = _REASON_CANCELLED
                    kind = FailureKind.UNKNOWN
                else:
                    flags.probe_deadline = True
                    reason = _REASON_DEADLINE
                    kind = FailureKind.TIMEOUT
                _degrade(flags, reason)
                rows[name] = _unknown_row(reason, ObservationSource.DIRECT_PROBE, failure_kind=kind)
            elif call.ok:
                flags.probes_ran += 1
                rows[name] = call.value
            else:
                reason = f"проба не удалась: {_reason(call.error)}"
                _degrade(flags, reason)
                rows[name] = _unknown_row(
                    reason,
                    ObservationSource.DIRECT_PROBE,
                    failure_kind=_exception_failure_kind(call.error),
                )
        return rows, flags

    @staticmethod
    def _unknown_manifest_reason(ref: ServiceRef, issue_by_name: Mapping[str, ManifestIssue]) -> str:
        """Причина ``unknown`` для неразобранного/отсутствующего манифеста (M7)."""
        issue = issue_by_name.get(ref.name)
        if issue is None or issue.code == _ISSUE_MISSING:
            return "манифест отсутствует"
        return _issue_reason(issue)

    # --- секции, сводка, источники ------------------------------------------

    def _build_sections(
        self,
        *,
        scope: Sequence[ServiceRef],
        explicit_service: bool,
        requested: Sequence[str],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[ManifestIssue],
        catalog: ServiceCatalog,
        matches: Sequence[ServiceMatch],
        facts_result: _Call,
        caddy_result: _Call,
        snapshot_result: _Call,
        backups_result: _Call,
        stats_result: _Call,
        probe_rows: Mapping[str, HealthResult],
        probe_flags: _ProbeFlags,
        now: datetime,
    ) -> tuple[dict[str, SectionResult], StatusSummary, list[ObservationSource]]:
        """Секции в каноническом порядке + сводка §4.2 + задействованные источники."""
        match_by_name = {match.service.name: match for match in matches}
        manifest_by_name = {ref.name: manifest for ref, manifest in manifests}
        issue_by_name = {issue.ref.name: issue for issue in issues}
        catalog_by_name = {entry.name: entry for entry in catalog.entries}

        facts_outcome = _outcome_from_call(facts_result, now)
        caddy_outcome = _outcome_from_call(caddy_result, now)
        snapshot_outcome = _outcome_from_call(snapshot_result, now)
        backups_outcome = _outcome_from_call(backups_result, now)
        stats_outcome = _outcome_from_call(stats_result, now)

        service_rows = [
            _service_row(
                ref,
                match_by_name.get(ref.name),
                catalog_by_name.get(ref.name),
                issue=issue_by_name.get(ref.name),
                docker_ok=_usable(facts_outcome),
            )
            for ref in scope
        ]
        health_rows = [HealthRow(service=ref, result=probe_rows[ref.name]) for ref in scope if ref.name in probe_rows]
        if explicit_service and snapshot_outcome.kind is OutcomeKind.SUCCESS:
            health_rows = _enrich_history(
                health_rows,
                snapshot_outcome,
                now=now,
                stale_after_s=self._ctx.config.user_prefs.stale_after_s,
            )
        problems_findings = self._problems_findings(
            scope=scope,
            manifest_by_name=manifest_by_name,
            issue_by_name=issue_by_name,
            matches=matches,
            caddy_outcome=caddy_outcome,
            facts_outcome=facts_outcome,
            explicit_service=explicit_service,
        )
        stats_data = _outcome_data(stats_outcome)
        stats_rows: list[ResourceRow] = list(stats_data) if isinstance(stats_data, list) else []
        backups_data = _outcome_data(backups_outcome)
        if isinstance(backups_data, list):
            backup_rows = [row for row in backups_data if _in_scope(row.service, scope, explicit_service)]
        else:
            backup_rows: list[BackupRow] = []

        builders: dict[str, Callable[[], SectionResult]] = {
            "services": lambda: _services_section(service_rows, facts_outcome, now),
            "health": lambda: _health_section(health_rows, probe_flags, snapshot_outcome, now, self._ctx),
            "problems": lambda: _problems_section(problems_findings, facts_outcome, caddy_outcome, now),
            "resources": lambda: _resources_section(stats_rows, stats_outcome, now),
            "backups": lambda: _backups_section(backup_rows, backups_outcome, now),
        }
        sections = {name: builders[name]() for name in CANONICAL_SECTIONS if name in requested}

        requested_set = set(requested)
        summary = _summary(
            service_rows if "services" in requested_set else (),
            health_rows if "health" in requested_set else (),
            problems_findings if "problems" in requested_set else (),
            services_collected="services" in requested_set,
        )
        docker_queried = (
            facts_outcome.kind is not OutcomeKind.NOT_QUERIED or stats_outcome.kind is not OutcomeKind.NOT_QUERIED
        )
        caddy_queried = caddy_outcome.kind is not OutcomeKind.NOT_QUERIED
        probes_queried = probe_flags.probe_intent > 0 or probe_flags.probes_ran > 0
        master_queried = (
            snapshot_outcome.kind is not OutcomeKind.NOT_QUERIED or backups_outcome.kind is not OutcomeKind.NOT_QUERIED
        )
        sources = _sources(
            docker_queried=docker_queried,
            caddy_queried=caddy_queried,
            probes_queried=probes_queried,
            master_queried=master_queried,
        )
        return sections, summary, sources

    def _problems_findings(
        self,
        *,
        scope: Sequence[ServiceRef],
        manifest_by_name: Mapping[str, ServiceManifest],
        issue_by_name: Mapping[str, ManifestIssue],
        matches: Sequence[ServiceMatch],
        caddy_outcome: SourceOutcome[list[Any]],
        facts_outcome: SourceOutcome[list[ContainerFact]],
        explicit_service: bool,
    ) -> list[Finding]:
        """Problems — строгое подмножество T8 по флагам ``CHECKS`` (§15.1)."""
        findings: list[Finding] = []
        for ref in scope:
            if ref.name in manifest_by_name:
                findings.extend(manifest_validators.check(ref, manifest_by_name[ref.name]))
            elif ref.name in issue_by_name:
                findings.extend(manifest_validators.check(ref, None, issue=issue_by_name[ref.name]))
        caddy_data = _outcome_data(caddy_outcome)
        if isinstance(caddy_data, list):
            findings.extend(caddy_validators.check(caddy_data, scope))
        if _usable(facts_outcome):
            for match in matches:
                findings.extend(runtime_validators.check(match))
                compose = ComposeFacts(project=match.service.name, platform_network_external=False, present=False)
                findings.extend(network_validators.check(match, compose))
        selected = [finding for finding in findings if _problems_check(finding.check)]
        if explicit_service:
            selected = [finding for finding in selected if _in_scope(finding.service, scope, explicit_service)]
        return selected


def _usable(outcome: SourceOutcome[Any]) -> bool:
    """Источник дал данные (успех/пусто/частично) — ``data`` можно использовать."""
    return outcome.kind in {OutcomeKind.SUCCESS, OutcomeKind.EMPTY, OutcomeKind.PARTIAL}


def _outcome_data(outcome: SourceOutcome[Any]) -> Any:
    """Данные outcome, если они есть (иначе ``None``)."""
    if not _usable(outcome):
        return None
    return outcome.data


def _outcome_from_call(call: _Call, now: datetime) -> SourceOutcome[Any]:
    """Свести ``_Call`` (future/исключение/таймаут) к ``SourceOutcome``."""
    if call.timed_out:
        return SourceOutcome.unavailable(failure_kind=FailureKind.TIMEOUT, reason=_REASON_DEADLINE, observed_at=now)
    if call.cancelled:
        return SourceOutcome.unavailable(failure_kind=FailureKind.UNKNOWN, reason=_REASON_CANCELLED, observed_at=now)
    if not call.ok:
        return SourceOutcome.unavailable(failure_kind=FailureKind.UNKNOWN, reason=_reason(call.error), observed_at=now)
    value = call.value
    if isinstance(value, SourceOutcome):
        return value
    if value is None:
        return SourceOutcome.empty(data=None, observed_at=now)
    if isinstance(value, (list, tuple)):
        items = list(value)
        if items:
            return SourceOutcome.success(items, observed_at=now)
        return SourceOutcome.empty(data=[], observed_at=now)
    return SourceOutcome.success(value, observed_at=now)


def _outcome_note(outcome: SourceOutcome[Any], *, empty_note: str | None = None) -> str | None:
    """``Observation.note`` из outcome: причина + failed_items для partial/unavailable."""
    if outcome.kind is OutcomeKind.SUCCESS:
        return None
    if outcome.kind is OutcomeKind.EMPTY:
        return outcome.reason or empty_note or _NOTE_EMPTY_SOURCE
    parts: list[str] = []
    if outcome.reason:
        parts.append(outcome.reason)
    for item in outcome.failed_items:
        if any(item.item_id in part for part in parts):
            continue
        parts.append(f"{item.item_id}: {item.reason}")
    if not parts:
        parts.append("источник недоступен")
    return "; ".join(parts)


def _observation_from_outcome(
    source: ObservationSource,
    outcome: SourceOutcome[Any],
    now: datetime,
    *,
    empty_note: str | None = None,
) -> Observation:
    """``Observation`` с причиной/failure_kind/stale из ``SourceOutcome``."""
    observed_at = outcome.observed_at if outcome.observed_at is not None else now
    return Observation(
        source=source,
        observed_at=observed_at,
        stale=outcome.stale,
        note=_outcome_note(outcome, empty_note=empty_note),
        failure_kind=outcome.failure_kind,
    )


def _mark_stopped(flags: _ProbeFlags, exec_ctx: ExecutionContext) -> None:
    """Зафиксировать остановку сбора проб (deadline или отмена)."""
    if exec_ctx.cancel_event.is_set():
        flags.probe_cancelled = True
    else:
        flags.probe_deadline = True


def _context_stop_reason(exec_ctx: ExecutionContext) -> str:
    """Человеческая причина остановки по контексту."""
    return _REASON_CANCELLED if exec_ctx.cancel_event.is_set() else _REASON_DEADLINE


def _context_stop_kind(exec_ctx: ExecutionContext) -> FailureKind:
    """Классификация отказа при остановке по контексту."""
    if exec_ctx.cancel_event.is_set():
        return FailureKind.UNKNOWN
    return FailureKind.TIMEOUT


def _exception_failure_kind(exc: BaseException | None) -> FailureKind:
    """Классификация неожиданного исключения пробы."""
    if isinstance(exc, TimeoutError):
        return FailureKind.TIMEOUT
    if isinstance(exc, ConnectionError):
        return FailureKind.TRANSPORT_UNREACHABLE
    return FailureKind.UNKNOWN


def _degrade(flags: _ProbeFlags, reason: str) -> None:
    """Зафиксировать деградацию сбора health с первой причиной (Observation)."""
    flags.degraded = True
    if flags.degraded_reason is None:
        flags.degraded_reason = reason


def _unknown_row(
    reason: str,
    source: ObservationSource,
    *,
    failure_kind: FailureKind | None = None,
) -> HealthResult:
    """``HealthResult``-``unknown`` с обязательной причиной (§5.2)."""
    return HealthResult(
        state=HealthState.UNKNOWN,
        source=source,
        observed_at=datetime.now(UTC),
        reason=reason,
        failure_kind=failure_kind,
    )


def _reason(exc: BaseException | None) -> str:
    """Человеческая причина отказа источника для ``Observation.note``."""
    if exc is None:
        return "источник недоступен"
    if isinstance(exc, PlatformError):
        return exc.message
    return f"{type(exc).__name__}: {exc}"


def _stopped_call(exec_ctx: ExecutionContext) -> _Call:
    """Типизированный итог остановки по контексту (deadline или отмена)."""
    if exec_ctx.cancel_event.is_set():
        return _Call(
            ok=False,
            cancelled=True,
            error=PlatformError(code="internal_error", message=_REASON_CANCELLED),
        )
    return _Call(
        ok=False,
        timed_out=True,
        error=PlatformError(code="internal_error", message=_REASON_DEADLINE),
    )


def _await_one(future: Any, exec_ctx: ExecutionContext) -> _Call:
    """Один future с остатком бюджета; deadline/cancel проверяются до принятия результата.

    Даже завершённый future отклоняется, если бюджет истёк или запрошена
    отмена; ожидание — ``timeout=max(0, remaining)``; при таймауте/отмене
    future отменяется (ADR-007 §4).
    """
    if exec_ctx.expired():
        future.cancel()
        return _stopped_call(exec_ctx)
    try:
        value = future.result(timeout=max(0.0, exec_ctx.remaining()))
    except TimeoutError:
        future.cancel()
        return _stopped_call(exec_ctx)
    except Exception as exc:
        return _Call(ok=False, error=exc)
    if exec_ctx.expired():
        future.cancel()
        return _stopped_call(exec_ctx)
    return _Call(ok=True, value=value)


def _await_all(futures: Mapping[str, Any], exec_ctx: ExecutionContext) -> dict[str, _Call]:
    """Все futures с общим дедлайном (N10, §17.1); остановка отменяет остальные."""
    return {name: _await_one(future, exec_ctx) for name, future in futures.items()}


def _probe_plan(manifest: ServiceManifest) -> tuple[_ProbePlan | None, str | None]:
    """План пробы из манифеста (§4.6): ``(план, причина «проба невозможна»)``.

    ``(None, None)`` — health не настроен (HTTP без ``health.endpoint`` либо
    ``routing: none`` без заявленного порта — пробы нет, §9.1).
    """
    entries = manifest.routing or ()
    if manifest.health_endpoint is not None:
        entry = next((item for item in entries if item.internal_port is not None), None)
        if entry is None or entry.container_name is None:
            return None, "health.endpoint задан, но цель пробы не определена (internal_port/container_name)"
        plan = _ProbePlan(
            kind=ProbeKind.HTTP,
            port=entry.internal_port,
            path=manifest.health_endpoint,
            container_name=entry.container_name,
        )
        return plan, None
    entry = next((item for item in entries if item.type is Routing.PORT and item.internal_port is not None), None)
    if entry is not None:
        plan = _ProbePlan(kind=ProbeKind.TCP, port=entry.internal_port, path=None, container_name=entry.container_name)
        return plan, None
    return None, None


def _targets(plan: _ProbePlan, match: ServiceMatch) -> tuple[ProbeTarget | None, ProbeTarget | None, str | None]:
    """Цели пробы: primary IP контейнера, fallback ``127.0.0.1:<host_port>`` (§4.3)."""
    container = _target_container(match, plan.container_name)
    if container is None:
        return None, None, f"контейнер {plan.container_name!r} не найден среди контейнеров сервиса"
    ip = _container_ip(container)
    primary = ProbeTarget(host=ip, port=plan.port, kind=plan.kind, path=plan.path) if ip is not None else None
    host_port = next((host for host, container_port in container.published_ports if container_port == plan.port), None)
    fallback = None
    if host_port is not None:
        fallback = ProbeTarget(host="127.0.0.1", port=host_port, kind=plan.kind, path=plan.path)
    if primary is None and fallback is None:
        return None, None, "цель пробы не определена (нет IP контейнера и published-порта)"
    return primary, fallback, None


def _target_container(match: ServiceMatch, container_name: str | None) -> ContainerFact | None:
    """Контейнер цели пробы: по имени из routing либо единственный контейнер сервиса."""
    if container_name is not None:
        for container in match.containers:
            if container.name == container_name:
                return container
        return None
    return match.containers[0] if len(match.containers) == 1 else None


def _container_ip(container: ContainerFact) -> str | None:
    """IP контейнера из фактов: предпочтительно ``platform_network``, иначе первая сеть."""
    if container.networks.get("platform_network"):
        return container.networks["platform_network"]
    for name in sorted(container.networks):
        if container.networks[name]:
            return container.networks[name]
    return None


def _run_probe(
    prober: Any,
    primary: ProbeTarget | None,
    fallback: ProbeTarget | None,
    exec_ctx: ExecutionContext,
) -> HealthResult:
    """Проба primary → fallback только для transport/timeout (ADR-007 §3).

    HTTP 500 (``http_non_2xx``) и прочие ``failure_kind`` fallback не запускают:
    сервис ответил, сохраняется primary-результат. Если fallback выполнен и
    упал — итоговый ``reason`` содержит обе причины, ``failure_kind`` —
    итогового отказа.
    """
    result = prober.probe(primary, exec_ctx) if primary is not None else None
    if result is not None:
        if result.state is not HealthState.FAILING:
            return result
        if result.failure_kind not in {FailureKind.TRANSPORT_UNREACHABLE, FailureKind.TIMEOUT}:
            return result
    if fallback is None:
        if result is not None:
            return result
        return _unknown_row(
            "цель пробы не определена",
            ObservationSource.DIRECT_PROBE,
            failure_kind=FailureKind.NOT_CONFIGURED,
        )
    fallback_result = prober.probe(fallback, exec_ctx)
    if result is not None and fallback_result.state in {HealthState.FAILING, HealthState.UNKNOWN}:
        primary_reason = result.reason or result.state.value
        fallback_reason = fallback_result.reason or fallback_result.state.value
        return replace(
            fallback_result,
            reason=f"{primary_reason}; fallback: {fallback_reason}",
        )
    return fallback_result


def _issue_reason(issue: ManifestIssue) -> str:
    """Человеческая причина по ``ManifestIssue`` (M7: код/деталь сохраняются)."""
    if issue.code == _ISSUE_MISSING:
        return "манифест отсутствует"
    detail = issue.detail or _ISSUE_TEXT.get(issue.code, issue.code)
    return f"манифест не разобран ({detail})"


def _enrich_history(
    rows: Sequence[HealthRow],
    snapshot_outcome: SourceOutcome[Any],
    *,
    now: datetime,
    stale_after_s: float,
) -> list[HealthRow]:
    """Обогащение истории Master (§4.3, §11.6.4): только при однозначной атрибуции.

    Снапшот-заглушка не несёт имени сервиса: история дописывается в строку
    только для явно выбранного одного сервиса, где атрибуция однозначна
    (§5.8 — ничего не выдумываем). Состояние и ``source`` строки остаются
    результатом прямой пробы (``direct_probe``), а происхождение истории
    фиксируется отдельно: ``history_source``/``history_observed_at``/
    ``history_stale`` (M6: наличие истории не подменяет source пробы).
    """
    snapshot = snapshot_outcome.data
    if snapshot is None or not getattr(snapshot, "history", None):
        return list(rows)
    observed_at = getattr(snapshot, "observed_at", None) or snapshot_outcome.observed_at or now
    stale = snapshot_outcome.stale or (now - observed_at).total_seconds() > stale_after_s
    enriched: list[HealthRow] = []
    for row in rows:
        result = replace(
            row.result,
            history=snapshot.history,
            history_source=ObservationSource.MASTER,
            history_observed_at=observed_at,
            history_stale=stale,
        )
        enriched.append(replace(row, result=result))
    return enriched


def _service_row(
    ref: ServiceRef,
    match: ServiceMatch | None,
    entry: CatalogEntry | None,
    *,
    issue: ManifestIssue | None = None,
    docker_ok: bool,
) -> ServiceStatusRow:
    """Строка секции services (§3.3): URL только из манифеста (§4.4).

    ``reason`` заполняется из issue манифеста / причины ``aggregate_service_state``
    / недоступности Docker (M7/X11): ``unknown`` всегда несёт причину (§5.2).
    """
    containers = [
        ContainerRef(name=c.name, state=c.state, health=c.health, restart_count=c.restart_count)
        for c in (match.containers if match is not None else [])
    ]
    reason: str | None = None
    if docker_ok and match is not None:
        state, state_reason = matching.aggregate_service_state(match.containers)
        if state is ServiceState.UNKNOWN:
            reason = state_reason or "состояние контейнеров не определено"
    else:
        state = ServiceState.UNKNOWN
        reason = _REASON_DOCKER
    if issue is not None:
        reason = _issue_reason(issue)
    return ServiceStatusRow(
        service=ref,
        visibility=ref.visibility,
        state=state,
        routing_label=entry.routing_label if entry is not None else widgets.NO_URL_LABEL,
        url=entry.url if entry is not None else None,
        containers=containers,
        reason=reason,
    )


def _in_scope(ref: ServiceRef | None, scope: Sequence[ServiceRef], explicit_service: bool = False) -> bool:
    """Принадлежит ли finding/строка scope (явный сервис — строго по имени).

    Глобальные findings (``service=None``) отбрасываются только при явном
    ``service``-аргументе, а не при ``len(scope) == 1`` (M5).
    """
    if ref is None:
        return not explicit_service
    return any(item.name == ref.name for item in scope)


def _problems_check(check_id: str) -> bool:
    """``True`` для проверок, входящих в секцию problems (реестр §3.4/§15.1)."""
    spec = CHECKS.get(check_id)
    return bool(spec is not None and spec.in_problems)


def _services_section(
    rows: Sequence[ServiceStatusRow],
    facts_outcome: SourceOutcome[Any],
    now: datetime,
) -> SectionResult:
    """Секция services (§3.3): ФС + Docker; отказ Docker → partial с причиной."""
    observations = [
        Observation(source=ObservationSource.FILESYSTEM, observed_at=now),
        _observation_from_outcome(
            ObservationSource.DOCKER,
            facts_outcome,
            now,
            empty_note=_NOTE_CONTAINERS_EMPTY,
        ),
    ]
    if facts_outcome.kind in {OutcomeKind.SUCCESS, OutcomeKind.EMPTY, OutcomeKind.NOT_QUERIED}:
        state = SectionState.COMPLETE
    else:
        state = SectionState.PARTIAL
    return SectionResult(state=state, data=list(rows), observations=observations)


def _health_section(
    rows: Sequence[HealthRow],
    flags: _ProbeFlags,
    snapshot_outcome: SourceOutcome[Any],
    now: datetime,
    ctx: Ctx,
) -> SectionResult:
    """Секция health (§4.6, C1): пробы primary, Master — обогащение с provenance."""
    observations: list[Observation] = []
    if flags.probe_intent or flags.probes_ran or flags.probe_deadline or flags.probe_cancelled:
        note = None
        failure_kind = None
        if flags.probe_deadline:
            note = _REASON_DEADLINE
            failure_kind = FailureKind.TIMEOUT
        elif flags.probe_cancelled:
            note = _REASON_CANCELLED
            failure_kind = FailureKind.UNKNOWN
        elif flags.degraded and flags.probes_ran == 0:
            note = f"проба не выполнена: {flags.degraded_reason or _REASON_DOCKER}"
        observations.append(
            Observation(
                source=ObservationSource.DIRECT_PROBE,
                observed_at=now,
                note=note,
                failure_kind=failure_kind,
            )
        )
    if snapshot_outcome.kind is not OutcomeKind.NOT_QUERIED:
        observations.append(_master_observation(snapshot_outcome, now=now, ctx=ctx))

    snapshot = snapshot_outcome.data if snapshot_outcome.kind is OutcomeKind.SUCCESS else None
    master_data = snapshot is not None
    if flags.probe_deadline or flags.probe_cancelled:
        state = SectionState.PARTIAL
    elif flags.probes_ran > 0 or master_data:
        state = SectionState.PARTIAL if flags.degraded else SectionState.COMPLETE
    elif flags.probe_intent > 0 and flags.degraded:
        state = SectionState.UNAVAILABLE
    else:
        state = SectionState.COMPLETE
    data = list(rows) if state is not SectionState.UNAVAILABLE else None
    return SectionResult(state=state, data=data, observations=observations)


def _master_observation(snapshot_outcome: SourceOutcome[Any], *, now: datetime, ctx: Ctx) -> Observation:
    """Наблюдение Master секции health: обогащение либо причина его отсутствия."""
    if snapshot_outcome.kind is OutcomeKind.SUCCESS and snapshot_outcome.data is not None:
        snapshot = snapshot_outcome.data
        observed_at = getattr(snapshot, "observed_at", None) or snapshot_outcome.observed_at or now
        stale = snapshot_outcome.stale or (now - observed_at).total_seconds() > ctx.config.user_prefs.stale_after_s
        return Observation(
            source=ObservationSource.MASTER,
            observed_at=observed_at,
            stale=stale,
            note=getattr(snapshot, "note", None),
            failure_kind=snapshot_outcome.failure_kind,
        )
    return _observation_from_outcome(
        ObservationSource.MASTER,
        snapshot_outcome,
        now,
        empty_note=_NOTE_EMPTY_SOURCE,
    )


def _problems_section(
    findings: Sequence[Finding],
    facts_outcome: SourceOutcome[Any],
    caddy_outcome: SourceOutcome[Any],
    now: datetime,
) -> SectionResult:
    """Секция problems (§15.1): проверки по данным; отказ источника → partial."""
    observations = [
        Observation(source=ObservationSource.FILESYSTEM, observed_at=now),
        _observation_from_outcome(
            ObservationSource.DOCKER,
            facts_outcome,
            now,
            empty_note=_NOTE_CONTAINERS_EMPTY,
        ),
        _observation_from_outcome(
            ObservationSource.CADDY,
            caddy_outcome,
            now,
            empty_note=_NOTE_CADDY_EMPTY,
        ),
    ]
    degraded = facts_outcome.kind in {OutcomeKind.PARTIAL, OutcomeKind.UNAVAILABLE} or caddy_outcome.kind in {
        OutcomeKind.PARTIAL,
        OutcomeKind.UNAVAILABLE,
    }
    state = SectionState.PARTIAL if degraded else SectionState.COMPLETE
    return SectionResult(state=state, data=list(findings), observations=observations)


def _resources_section(
    rows: Sequence[ResourceRow],
    stats_outcome: SourceOutcome[Any],
    now: datetime,
) -> SectionResult:
    """Секция resources (§8.1, дорогая): единственный источник — Docker."""
    observations = [
        _observation_from_outcome(
            ObservationSource.DOCKER,
            stats_outcome,
            now,
            empty_note=_NOTE_CONTAINERS_EMPTY,
        )
    ]
    if stats_outcome.kind is OutcomeKind.SUCCESS:
        return SectionResult(state=SectionState.COMPLETE, data=list(rows), observations=observations)
    if stats_outcome.kind is OutcomeKind.EMPTY:
        return SectionResult(state=SectionState.COMPLETE, data=[], observations=observations)
    if stats_outcome.kind is OutcomeKind.PARTIAL:
        return SectionResult(state=SectionState.PARTIAL, data=list(rows), observations=observations)
    return SectionResult(state=SectionState.UNAVAILABLE, observations=observations)


def _backups_section(
    rows: Sequence[BackupRow],
    backups_outcome: SourceOutcome[Any],
    now: datetime,
) -> SectionResult:
    """Секция backups (§8.1): Master — единственный источник; маппинг outcome → state."""
    observations = [
        _observation_from_outcome(
            ObservationSource.MASTER,
            backups_outcome,
            now,
            empty_note=_NOTE_BACKUPS_EMPTY,
        )
    ]
    if backups_outcome.kind is OutcomeKind.SUCCESS:
        return SectionResult(state=SectionState.COMPLETE, data=list(rows), observations=observations)
    if backups_outcome.kind in {OutcomeKind.EMPTY, OutcomeKind.NOT_QUERIED}:
        return SectionResult(state=SectionState.COMPLETE, data=[], observations=observations)
    if backups_outcome.kind is OutcomeKind.PARTIAL:
        return SectionResult(state=SectionState.PARTIAL, data=list(rows), observations=observations)
    return SectionResult(state=SectionState.UNAVAILABLE, observations=observations)


def _summary(
    rows: Sequence[ServiceStatusRow],
    health_rows: Sequence[HealthRow],
    problems: Sequence[Finding],
    *,
    services_collected: bool,
) -> StatusSummary:
    """Сводка §4.2 только по собранным данным (M5).

    Если секция не запрашивалась, её вклад нулевой: ``problems`` не считаются
    без секции ``problems``, ``services_total``/``services_running`` — без
    секции ``services``; ``attention`` учитывает только собранные health/
    problems/services.
    """
    state_by_name = {row.service.name: row.state for row in rows}
    failing = {row.service.name for row in health_rows if row.result.state is HealthState.FAILING}
    error_names = {
        finding.service.name
        for finding in problems
        if finding.level is FindingLevel.ERROR and finding.service is not None
    }
    attention_states = {ServiceState.EXITED, ServiceState.UNHEALTHY, ServiceState.CRASH_LOOP}
    attention = 0
    running = 0
    names = list(dict.fromkeys([*state_by_name, *failing, *error_names]))
    for name in names:
        state = state_by_name.get(name)
        if state is ServiceState.RUNNING:
            running += 1
        if name in failing or name in error_names or state in attention_states:
            attention += 1
    return StatusSummary(
        services_total=len(rows) if services_collected else 0,
        services_running=running,
        attention=attention,
        problems=len(problems),
    )


def _sources(
    *,
    docker_queried: bool,
    caddy_queried: bool,
    probes_queried: bool,
    master_queried: bool,
) -> list[ObservationSource]:
    """Запрошенные источники (outcome ≠ not_queried) в устойчивом порядке (§3.3.3)."""
    used: list[ObservationSource] = [ObservationSource.FILESYSTEM]
    if docker_queried:
        used.append(ObservationSource.DOCKER)
    if caddy_queried:
        used.append(ObservationSource.CADDY)
    if probes_queried:
        used.append(ObservationSource.DIRECT_PROBE)
    if master_queried:
        used.append(ObservationSource.MASTER)
    return used


def register_renderers(
    registry: RendererRegistry,
    *,
    fmt: RenderFormat = "text",
    color_policy: ColorPolicy | None = None,
    width: int | None = None,
    compact: bool = False,
    interactive: bool = False,
) -> None:
    """Зарегистрировать рендер ``StatusReport`` (composition root, ADR-009 §1).

    Формат/цвет/ширина/``compact`` приходят из ``GlobalOpts``/``UserPrefs``
    через ``cli._build_renderers``. ``interactive=True`` (интерактивный TTY,
    text) выбирает :class:`IncrementalStatusRenderer` вместо batch-рендера;
    non-TTY/``--json`` остаются на ``render_status``/JSON. Глобального реестра
    нет — регистрация идёт только в переданный экземпляр.
    """
    from apps_platform.ui.renderers import json as json_renderer
    from apps_platform.ui.renderers import text as text_renderer

    if fmt == "json":
        registry.register(StatusReport, json_renderer.render_status)
    elif fmt == "text":
        if interactive:
            registry.register(
                StatusReport,
                text_renderer.IncrementalStatusRenderer(
                    width=width,
                    compact=compact,
                    color_policy=color_policy,
                ),
            )
        else:
            registry.register(
                StatusReport,
                partial(text_renderer.render_status, color_policy=color_policy, width=width, compact=compact),
            )
    else:
        raise ValueError(f"неизвестный формат рендера status: {fmt!r} (допустимо: 'text', 'json')")


def _handle(*, service: str | None, sections: str | None, strict: bool, opts: GlobalOpts | None) -> int:
    """Тонкий обработчик Typer: сбор → рендер из ``Ctx`` → exit-политика §8.3.

    Рендерер (batch или ``IncrementalStatus`` для интерактивного TTY) выбран
    композицией при сборке ``Ctx``; команда лишь достаёт его из
    ``ctx.renderers`` и отдаёт результат ``emit`` (печатает только ``cli.py``).
    """
    from apps_platform.cli import GlobalOpts as _GlobalOpts
    from apps_platform.cli import build_ctx, emit

    active = opts if opts is not None else _GlobalOpts()
    ctx = build_ctx(active)
    report = StatusUseCase(ctx).run(service=service, sections=sections)
    emit(ctx.renderers.get(StatusReport).render(report))
    return exit_code(report, strict=strict)


def register(app: typer.Typer, opts: GlobalOpts | None = None) -> None:
    """Регистрирует команду ``platform2 status``.

    Вызывается после заглушек §7.5: поздняя регистрация в Typer перезаписывает
    дубль ``status``. Так как ``status`` в P2 — настоящая команда (§7.2), она
    **видима** в ``platform2 --help``; скрытыми остаются только заглушки §7.5.
    """

    @app.command(name="status")
    def status(
        service: str | None = typer.Argument(None, metavar="SERVICE", help="Имя сервиса; без аргумента — все сервисы"),
        sections: str | None = typer.Option(
            None, "--sections", metavar="LIST", help=f"Секции через запятую: {', '.join(CANONICAL_SECTIONS)}"
        ),
        strict: bool = typer.Option(False, "--strict", help="Exit 3 при недоступной секции (для cron/CI)"),
    ) -> int:
        """Обзор состояния платформы: сервисы, health, проблемы (секции §8.1)."""
        return _handle(service=service, sections=sections, strict=strict, opts=opts)
