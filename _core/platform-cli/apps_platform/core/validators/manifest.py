"""Проверки ``manifest/*`` (§3.4, §15.2 tech spec P2).

Чистые функции: вход — уже собранные факты discovery (``ServiceRef`` и
``ServiceManifest | None``), I/O запрещён (§14 п.7 tech spec P2). Битый YAML
не разбирается здесь: discovery передаёт ``manifest=None`` и текст ошибки
разбора (``yaml_error``), что различает ``manifest/missing`` и
``manifest/invalid-yaml``.

Check-id и уровни — реестр :mod:`apps_platform.core.validators` (§3.4).
"""

from __future__ import annotations

from pathlib import Path

from apps_platform.core.models import (
    Finding,
    FindingLevel,
    FixSuggestion,
    Routing,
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


def _manifest_path(service: ServiceRef) -> str:
    """Путь манифеста для поля ``object`` finding'а."""
    return str(service.path / MANIFEST_FILENAME)


def _one_line(text: str) -> str:
    """Схлопнуть многострочный текст ошибки YAML в одну строку (§7.6)."""
    return " ".join(text.split())


def check(service: ServiceRef, manifest: ServiceManifest | None, *, yaml_error: str | None = None) -> list[Finding]:
    """Проверить манифест сервиса → ``Finding[]`` (§15.2 tech spec P2).

    Проверки (уровни — реестр §3.4):

    - ``manifest/missing`` (error): ``manifest is None``, ``yaml_error is None`` —
      файл ``service.yml`` отсутствует; fix нет.
    - ``manifest/invalid-yaml`` (error): ``manifest is None``, ``yaml_error``
      задан discovery при отказе разбора YAML; fix нет.
    - ``manifest/name-mismatch`` (error): ``manifest.name`` не совпадает с
      именем каталога (``service.name``); fix нет.
    - ``manifest/visibility-dir`` (error): ``manifest.visibility`` не совпадает
      с видимостью каталога (``service.visibility``); fix содержит оба
      корректных варианта: ``mv`` каталога (argv; ``risky: true`` — сервис
      может быть запущен, §9.4) или смена ``visibility`` в ``service.yml``.
    - ``manifest/routing`` (warning): поле ``routing`` отсутствует или пусто —
      если сервис без HTTP-роутинга, задайте ``routing: none``; fix —
      текстом, без команд.
    - ``manifest/routing`` (note, явный уровень): осознанное ``routing: none`` —
      порт-сервис, норма; fix нет.
    - ``manifest/routing-entry`` (error): в записи routing нет ``container_name``
      или ``internal_port``; fix — заполнить поля в ``service.yml``.
    - ``manifest/health-endpoint`` (warning): ``health.endpoint`` задан, но не
      является путём, начинающимся с ``/``; fix — структура поля.

    Args:
        service: сервис (имя и каталог из discovery).
        manifest: разобранный манифест; None — файла нет или YAML битый.
        yaml_error: текст ошибки разбора YAML от discovery; None — ошибки нет.
    """
    findings: list[Finding] = []
    path = _manifest_path(service)

    if manifest is None:
        if yaml_error is None:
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

    if manifest.visibility != service.visibility:
        findings.append(_visibility_finding(service, manifest, path))

    findings.extend(_routing_findings(service, manifest, path))
    findings.extend(_health_findings(service, manifest, path))
    return findings


def _visibility_finding(service: ServiceRef, manifest: ServiceManifest, path: str) -> Finding:
    """``manifest/visibility-dir``: расхождение visibility манифеста и каталога (§9.4).

    Оба варианта исправления корректны, поэтому один ``FixSuggestion`` несёт оба
    текстом, а ``commands`` — только безопасно формулируемый вариант ``mv``.
    ``risky: true`` отражает предупреждение §9.4: mv запущенного сервиса — риск.
    """
    target_dir = _VISIBILITY_DIR[manifest.visibility]
    target = _move_target(service, manifest.visibility)
    if target is None:
        fix = FixSuggestion(
            description=(
                f"переместите каталог сервиса в каталог видимости {manifest.visibility.value} "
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
            f"visibility={manifest.visibility.value}, но сервис лежит в {service.path.parent.name}/ "
            f"({service.visibility.value})"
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


def _routing_findings(service: ServiceRef, manifest: ServiceManifest, path: str) -> list[Finding]:
    """``manifest/routing`` и ``manifest/routing-entry`` (§3.4, §15.2)."""
    findings: list[Finding] = []

    if manifest.routing_none:
        findings.append(
            make_finding(
                "manifest/routing",
                level=FindingLevel.NOTE,
                object=path,
                message="routing: none — порт-сервис, HTTP-роутинга нет (норма)",
                service=service,
            )
        )
        return findings

    if not manifest.routing:
        reason = "поле routing отсутствует" if manifest.routing is None else "секция routing пуста"
        findings.append(
            make_finding(
                "manifest/routing",
                object=path,
                message=f"{reason}: если сервис без HTTP-роутинга — задайте routing: none",
                service=service,
                fix=FixSuggestion(description="задайте routing: none, если сервис без HTTP-роутинга"),
            )
        )
        return findings

    for index, entry in enumerate(manifest.routing):
        missing: list[str] = []
        if entry.type is Routing.PATH and not entry.domain:
            missing.append("domain")
        if not entry.container_name:
            missing.append("container_name")
        if entry.internal_port is None:
            missing.append("internal_port")
        if missing:
            findings.append(
                make_finding(
                    "manifest/routing-entry",
                    object=f"routing[{index}]",
                    message=f"routing[{index}]: не задано поле {', '.join(missing)}",
                    service=service,
                    fix=FixSuggestion(
                        description=f"заполните {', '.join(missing)} в routing[{index}] файла {MANIFEST_FILENAME}"
                    ),
                )
            )
    return findings


def _health_findings(service: ServiceRef, manifest: ServiceManifest, path: str) -> list[Finding]:
    """``manifest/health-endpoint``: структурная корректность пути (§15.2)."""
    endpoint = manifest.health_endpoint
    if endpoint is None or endpoint.startswith("/"):
        return []
    return [
        make_finding(
            "manifest/health-endpoint",
            object=path,
            message=f"health.endpoint={endpoint!r} не является путём (ожидается /…)",
            service=service,
            fix=FixSuggestion(description="укажите health.endpoint путём, начинающимся с '/', например /health"),
        )
    ]
