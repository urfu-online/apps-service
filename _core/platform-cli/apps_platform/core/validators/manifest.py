"""Проверки ``manifest/*`` (§3.4, §15.2 tech spec P2; T3.2/M7).

Чистые функции: вход — уже собранные факты discovery (``ServiceRef`` и
``ServiceManifest | None`` / ``ManifestIssue``), I/O запрещён (§14 п.7 tech
spec P2). Битый YAML не разбирается здесь: discovery передаёт ``manifest=None``
и ``ManifestIssue(ref, code, detail)`` — исходный код и detail сохраняются
(M7: ``invalid-name``/``invalid-visibility``/``invalid-routing`` не
схлопываются в ``invalid-yaml``).

Полный набор правил routing берётся из
:mod:`apps_platform.core.manifest_contract` (``validate``): ``manifest/routing``,
``manifest/routing-entry``, ``manifest/path-for-internal``,
``manifest/visibility-dir``, ``manifest/path-shadow``, ``manifest/unresolved-env``
и др. Дополнительно проверяются обязательные ``container_name`` (кроме
``type: port``) и ``internal_port`` в записях.

Check-id и уровни — реестр :mod:`apps_platform.core.validators` (§3.4).
"""

from __future__ import annotations

from pathlib import Path

from apps_platform.core import manifest_contract
from apps_platform.core.models import (
    Diagnostic,
    Finding,
    FindingLevel,
    FixSuggestion,
    ManifestIssue,
    ServiceManifest,
    ServiceRef,
    Visibility,
)
from apps_platform.core.validators import make_finding

#: Имя файла манифеста сервиса (Приложение B спеки).
MANIFEST_FILENAME = "service.yml"

#: Каталог-владелец видимости в раскладке ``services/{public,internal}`` + ``_core`` (§5.2).
_VISIBILITY_DIR: dict[Visibility, str] = {
    Visibility.PUBLIC: "public",
    Visibility.INTERNAL: "internal",
    Visibility.CORE: "_core",
}

#: Каталоги сервисов внутри ``services/``.
_SERVICES_PARENTS = frozenset({"public", "internal"})

#: Issue code → check-id (M7: разные причины не схлопываются).
_ISSUE_CHECK: dict[str, str] = {
    manifest_contract.ISSUE_MISSING: "manifest/missing",
    manifest_contract.ISSUE_INVALID_YAML: "manifest/invalid-yaml",
    manifest_contract.ISSUE_INVALID_NAME: "manifest/invalid-name",
    manifest_contract.ISSUE_INVALID_VISIBILITY: "manifest/invalid-visibility",
    manifest_contract.ISSUE_INVALID_ROUTING: "manifest/routing-entry",
}


def _manifest_path(service: ServiceRef) -> str:
    """Путь манифеста для поля ``object`` finding'а."""
    return str(service.path / MANIFEST_FILENAME)


def _one_line(text: str) -> str:
    """Схлопнуть многострочный текст ошибки YAML в одну строку (§7.6)."""
    return " ".join(text.split())


def _visibility_class(visibility: Visibility) -> str:
    """Класс видимости: core — internal-эквивалент (ADR-008 §3)."""
    return "internal" if visibility in (Visibility.INTERNAL, Visibility.CORE) else visibility.value


def check(
    service: ServiceRef,
    manifest: ServiceManifest | None,
    *,
    yaml_error: str | None = None,
    issue: ManifestIssue | None = None,
) -> list[Finding]:
    """Проверить манифест сервиса → ``Finding[]`` (§15.2 tech spec P2).

    Проверки (уровни — реестр §3.4):

    - ``manifest/missing`` (error): ``manifest is None``, файла нет; fix нет.
    - ``manifest/invalid-yaml`` (error): YAML syntax / not-mapping / no-access;
      ``yaml_error`` или ``issue.detail`` сохраняются в message.
    - ``manifest/invalid-name`` / ``manifest/invalid-visibility`` (error):
      фатально битые поля манифеста — исходный issue code не схлопывается.
    - ``manifest/name-mismatch`` (error): ``manifest.name`` ≠ имя каталога.
    - ``manifest/visibility-dir`` (error): declaration visibility расходится с
      effective visibility каталога (``_core`` + ``internal`` не расходятся).
    - ``manifest/routing`` (warning/note): забытое/пустое поле — warning;
      ``routing: none`` — note.
    - ``manifest/routing-entry`` / ``manifest/path-for-internal`` /
      ``manifest/path-shadow`` / ``manifest/unknown-route-type`` /
      ``manifest/legacy-*`` / ``manifest/unresolved-env`` (T3.2): полный набор
      диагностик ``manifest_contract``; для записей дополнительно требуется
      ``container_name`` (кроме ``type: port``) и ``internal_port``.
    - ``manifest/health-endpoint`` (warning): ``health.endpoint`` не путь.

    Args:
        service: сервис (имя и каталог из discovery).
        manifest: разобранный манифест; None — файла нет или манифест битый.
        yaml_error: текст ошибки разбора YAML от discovery; None — ошибки нет.
        issue: структурированный ``ManifestIssue`` от discovery (M7).
    """
    findings: list[Finding] = []
    path = _manifest_path(service)

    if manifest is None:
        if issue is not None:
            findings.append(_issue_finding(service, issue, path))
        elif yaml_error is None:
            findings.append(
                make_finding(
                    "manifest/missing",
                    object=path,
                    message=f"отсутствует {MANIFEST_FILENAME}",
                    service=service,
                )
            )
        else:
            findings.append(
                make_finding(
                    "manifest/invalid-yaml",
                    object=path,
                    message=f"{MANIFEST_FILENAME} не разобран: {_one_line(yaml_error)}",
                    service=service,
                )
            )
        return findings

    if manifest.name != service.name:
        findings.append(
            make_finding(
                "manifest/name-mismatch",
                object=path,
                message=f"name: {manifest.name!r} не совпадает с именем каталога {service.name!r}",
                service=service,
            )
        )

    declared = manifest.declared_visibility or manifest.visibility
    if _visibility_class(declared) != _visibility_class(service.visibility):
        findings.append(_visibility_finding(service, manifest, path, declared))

    findings.extend(_routing_findings(service, manifest, path))
    return findings


def _issue_finding(service: ServiceRef, issue: ManifestIssue, path: str) -> Finding:
    """Преобразовать ``ManifestIssue`` в Finding без схлопывания кодов (M7)."""
    check_id = _ISSUE_CHECK.get(issue.code, "manifest/invalid-yaml")
    if check_id == "manifest/missing":
        return make_finding(
            check_id,
            object=path,
            message=f"отсутствует {MANIFEST_FILENAME}",
            service=service,
        )
    detail = issue.detail or issue.code
    return make_finding(
        check_id,
        object=path,
        message=f"{MANIFEST_FILENAME} не разобран: {_one_line(detail)}",
        service=service,
    )


def _visibility_finding(
    service: ServiceRef,
    manifest: ServiceManifest,
    path: str,
    declared: Visibility,
) -> Finding:
    """``manifest/visibility-dir``: расхождение visibility манифеста и каталога (§9.4).

    Оба варианта исправления корректны, поэтому один ``FixSuggestion`` несёт оба
    текстом, а ``commands`` — только безопасно формулируемый вариант ``mv``.
    ``risky: true`` отражает предупреждение §9.4: mv запущенного сервиса — риск.
    """
    target_dir = _VISIBILITY_DIR[declared]
    target = _move_target(service, declared)
    if target is None:
        fix = FixSuggestion(
            description=(
                f"переместите каталог сервиса в каталог видимости {declared.value} "
                f"или измените visibility в {MANIFEST_FILENAME} на {service.visibility.value} (вариант 2); "
                f"оба варианта корректны"
            )
        )
    else:
        fix = FixSuggestion(
            description=(
                f"переместить каталог в {target_dir}/{service.path.name}/ (вариант 1) "
                f"или изменить visibility в {MANIFEST_FILENAME} на {service.visibility.value} (вариант 2); "
                f"оба варианта корректны"
            ),
            commands=(("mv", str(service.path), str(target)),),
            risky=True,
        )
    return make_finding(
        "manifest/visibility-dir",
        object=path,
        message=(
            f"visibility={declared.value}, но сервис лежит в {service.path.parent.name}/ ({service.visibility.value})"
        ),
        service=service,
        fix=fix,
    )


def _move_target(service: ServiceRef, declared: Visibility) -> Path | None:
    """Каталог назначения для ``mv`` по раскладке проекта; None — нестандартная раскладка.

    Стандартная раскладка: ``services/{public,internal}/<name>`` и ``_core/<name>``;
    для неё вычисляется путь от текущего каталога сервиса (абсолютный или
    относительный — как у discovery), без I/O.
    """
    path = service.path
    parent = path.parent.name
    if parent in _SERVICES_PARENTS:
        services_root = path.parent.parent
        if declared is Visibility.CORE:
            return services_root.parent / _VISIBILITY_DIR[Visibility.CORE] / path.name
        return services_root / _VISIBILITY_DIR[declared] / path.name
    if parent == _VISIBILITY_DIR[Visibility.CORE]:
        if declared is Visibility.CORE:
            return None
        project_root = path.parent.parent
        return project_root / "services" / _VISIBILITY_DIR[declared] / path.name
    return None


def _diagnostic_finding(service: ServiceRef, diagnostic: Diagnostic, path: str) -> Finding:
    """Diagnostic контракта → Finding с сохранением check-id/уровня/object."""
    object_label = f"routing[{diagnostic.index}]" if diagnostic.index is not None else path
    fix: FixSuggestion | None = None
    if diagnostic.code == manifest_contract.DIAG_ROUTING:
        fix = None
    return make_finding(
        diagnostic.code,
        level=diagnostic.level,
        object=object_label,
        message=diagnostic.detail,
        service=service,
        fix=fix,
    )


def _routing_findings(service: ServiceRef, manifest: ServiceManifest, path: str) -> list[Finding]:
    """Полный набор ``manifest/routing*`` + обязательные поля записей (T3.2)."""
    findings: list[Finding] = []
    diagnostics = manifest_contract.validate(manifest)
    for diagnostic in diagnostics:
        finding = _diagnostic_finding(service, diagnostic, path)
        if (
            diagnostic.code == manifest_contract.DIAG_ROUTING
            and diagnostic.level is FindingLevel.WARNING
            and not manifest.routing_none
            and not manifest.routing
        ):
            finding = make_finding(
                diagnostic.code,
                level=diagnostic.level,
                object=path,
                message=diagnostic.detail,
                service=service,
                fix=FixSuggestion(description="задайте routing: none, если сервис без HTTP-роутинга"),
            )
        elif diagnostic.code == manifest_contract.DIAG_HEALTH_ENDPOINT:
            finding = make_finding(
                diagnostic.code,
                level=diagnostic.level,
                object=path,
                message=diagnostic.detail,
                service=service,
                fix=FixSuggestion(description="укажите health.endpoint путём, начинающимся с '/', например /health"),
            )
        elif diagnostic.code == manifest_contract.DIAG_ROUTING_ENTRY and "не задано поле" in diagnostic.detail:
            missing_text = diagnostic.detail.split("не задано поле ", 1)[1]
            target_ref = f"routing[{diagnostic.index}]" if diagnostic.index is not None else path
            finding = make_finding(
                diagnostic.code,
                level=diagnostic.level,
                object=target_ref,
                message=diagnostic.detail,
                service=service,
                fix=FixSuggestion(description=f"заполните {missing_text} в {target_ref} файла {MANIFEST_FILENAME}"),
            )
        findings.append(finding)
    return findings
