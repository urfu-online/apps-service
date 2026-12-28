"""Тесты ``ServicePathResolver`` (T2.2, ADR-006 §2).

Проверяют authoritative каталоги ``public``/``internal``/``core``, ошибки
``source_not_found``/``source_empty``, guard restore (явный target и
symlink-побег → ``path_traversal``) и отсутствие хардкода путей репозитория.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.kopia.models import KopiaOutcomeKind
from app.services.kopia.paths import (
    PathTraversalError,
    ServicePathResolver,
    has_regular_file,
)


def _service(name: str = "demo", visibility: str | None = "public", path=None):
    return SimpleNamespace(name=name, visibility=visibility, path=path)


@pytest.fixture
def resolver(tmp_path) -> ServicePathResolver:
    services_root = tmp_path / "services"
    core_root = tmp_path / "_core"
    services_root.mkdir()
    core_root.mkdir()
    return ServicePathResolver(services_root, core_root)


def _make_service_dir(resolver: ServicePathResolver, visibility: str, name: str) -> Path:
    if visibility == "core":
        path = resolver.core_root / name
    else:
        path = resolver.services_root / visibility / name
    path.mkdir(parents=True, exist_ok=True)
    return path


# ── resolve_service_dir ────────────────────────────────────────────────


def test_resolve_service_dir_public_internal_core(resolver):
    assert resolver.resolve_service_dir("demo", "public") == (
        resolver.services_root / "public" / "demo"
    ).resolve()
    assert resolver.resolve_service_dir("demo", "internal") == (
        resolver.services_root / "internal" / "demo"
    ).resolve()
    assert resolver.resolve_service_dir("master", "core") == (
        resolver.core_root / "master"
    ).resolve()
    # visibility регистронезависима
    assert resolver.resolve_service_dir("demo", "PUBLIC") == (
        resolver.services_root / "public" / "demo"
    ).resolve()


@pytest.mark.parametrize("name", ["../escape", "a/b", "..", ".", ""])
def test_resolve_service_dir_rejects_traversal_names(resolver, name):
    with pytest.raises(PathTraversalError):
        resolver.resolve_service_dir(name, "public")


def test_resolve_service_dir_allows_dots_inside_name(resolver):
    path = resolver.resolve_service_dir("my.app-1_2", "public")
    assert path == (resolver.services_root / "public" / "my.app-1_2").resolve()


# ── resolve_source ─────────────────────────────────────────────────────


def test_resolve_source_ok_with_nested_file(resolver):
    service_dir = _make_service_dir(resolver, "public", "demo")
    nested = service_dir / "sub" / "dir"
    nested.mkdir(parents=True)
    (nested / "data.txt").write_text("x", encoding="utf-8")

    outcome = resolver.resolve_source(_service("demo", "public"))

    assert outcome.is_ok
    assert outcome.kind == KopiaOutcomeKind.OK
    assert outcome.value == service_dir.resolve()


def test_resolve_source_uses_visibility_enum(resolver):
    service_dir = _make_service_dir(resolver, "internal", "demo")
    (service_dir / "file.txt").write_text("x", encoding="utf-8")
    service = SimpleNamespace(
        name="demo",
        visibility=SimpleNamespace(value="internal"),
    )
    outcome = resolver.resolve_source(service)
    assert outcome.is_ok
    assert outcome.value == service_dir.resolve()


def test_resolve_source_missing_directory(resolver):
    outcome = resolver.resolve_source(_service("missing", "public"))
    assert outcome.kind == KopiaOutcomeKind.SOURCE_NOT_FOUND
    assert outcome.value is None
    assert "not found" in (outcome.reason or "").lower()


def test_resolve_source_file_instead_of_directory(resolver):
    path = resolver.services_root / "public" / "demo"
    path.parent.mkdir(parents=True)
    path.write_text("not a directory", encoding="utf-8")
    outcome = resolver.resolve_source(_service("demo", "public"))
    assert outcome.kind == KopiaOutcomeKind.SOURCE_NOT_FOUND


def test_resolve_source_empty_directory(resolver):
    _make_service_dir(resolver, "public", "empty")
    outcome = resolver.resolve_source(_service("empty", "public"))
    assert outcome.kind == KopiaOutcomeKind.SOURCE_EMPTY
    assert outcome.value is None


def test_resolve_source_directory_with_only_empty_subdirs_is_empty(resolver):
    service_dir = _make_service_dir(resolver, "public", "empty")
    (service_dir / "nested").mkdir()
    outcome = resolver.resolve_source(_service("empty", "public"))
    assert outcome.kind == KopiaOutcomeKind.SOURCE_EMPTY


def test_resolve_source_symlink_file_is_not_regular_source(resolver, tmp_path):
    service_dir = _make_service_dir(resolver, "public", "linked")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (service_dir / "link.txt").symlink_to(outside)
    assert has_regular_file(service_dir) is False
    outcome = resolver.resolve_source(_service("linked", "public"))
    assert outcome.kind == KopiaOutcomeKind.SOURCE_EMPTY


def test_resolve_source_symlink_escape_is_path_traversal(resolver, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("x", encoding="utf-8")
    link_dir = resolver.services_root / "public" / "escape"
    link_dir.parent.mkdir(parents=True)
    link_dir.symlink_to(outside)

    outcome = resolver.resolve_source(_service("escape", "public"))
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL


def test_resolve_source_core_service(resolver):
    core_dir = _make_service_dir(resolver, "core", "master")
    (core_dir / "service.yml").write_text("name: master\n", encoding="utf-8")
    outcome = resolver.resolve_source(_service("master", "core"))
    assert outcome.is_ok
    assert outcome.value == core_dir.resolve()


def test_resolve_source_object_path_inside_roots(resolver):
    service_dir = _make_service_dir(resolver, "public", "demo")
    (service_dir / "file.txt").write_text("x", encoding="utf-8")
    outcome = resolver.resolve_source(
        _service("other-name", "public", path=service_dir)
    )
    assert outcome.is_ok
    assert outcome.value == service_dir.resolve()


def test_resolve_source_object_path_outside_roots_rejected(resolver, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("x", encoding="utf-8")
    outcome = resolver.resolve_source(
        _service("demo", "public", path=outside)
    )
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL


# ── resolve_restore_target ─────────────────────────────────────────────


def test_resolve_restore_target_default_is_service_dir(resolver):
    service_dir = _make_service_dir(resolver, "public", "demo")
    outcome = resolver.resolve_restore_target(_service("demo", "public"))
    assert outcome.is_ok
    assert outcome.value == service_dir.resolve()


def test_resolve_restore_target_explicit_inside_roots(resolver):
    target = resolver.services_root / "public" / "demo" / "restore-point"
    outcome = resolver.resolve_restore_target(_service("demo", "public"), str(target))
    assert outcome.is_ok
    assert outcome.value == target.resolve()


def test_resolve_restore_target_explicit_inside_core_root(resolver):
    target = resolver.core_root / "master" / "tmp-restore"
    outcome = resolver.resolve_restore_target(_service("master", "core"), str(target))
    assert outcome.is_ok
    assert outcome.value == target.resolve()


@pytest.mark.parametrize(
    "target",
    [
        "/etc",
        "/etc/passwd",
        "../../etc/passwd",
        "/projects/apps-service-opus/services/../etc",
    ],
)
def test_resolve_restore_target_outside_roots_is_path_traversal(resolver, target):
    outcome = resolver.resolve_restore_target(_service("demo", "public"), target)
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL
    assert outcome.value is None
    assert "target must be under" in (outcome.reason or "")


def test_resolve_restore_target_symlink_escape_is_path_traversal(resolver, tmp_path):
    service_dir = _make_service_dir(resolver, "public", "demo")
    outside = tmp_path / "outside-target"
    outside.mkdir()
    link = service_dir / "restore-link"
    link.symlink_to(outside)

    outcome = resolver.resolve_restore_target(_service("demo", "public"), str(link))
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL


def test_resolve_restore_target_path_through_symlink_parent_escape(
    resolver, tmp_path
):
    service_dir = _make_service_dir(resolver, "public", "demo")
    outside = tmp_path / "outside-target"
    outside.mkdir()
    link = service_dir / "link-dir"
    link.symlink_to(outside)

    outcome = resolver.resolve_restore_target(
        _service("demo", "public"), str(link / "child")
    )
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL


def test_resolve_restore_target_accepts_nonexistent_path_inside_roots(resolver):
    target = resolver.services_root / "public" / "demo" / "new-target"
    assert not target.exists()
    outcome = resolver.resolve_restore_target(_service("demo", "public"), target)
    assert outcome.is_ok
    assert outcome.value == target.resolve()


def test_resolve_restore_target_rejects_non_string_target(resolver):
    outcome = resolver.resolve_restore_target(_service("demo", "public"), 123)  # type: ignore[arg-type]
    assert outcome.kind == KopiaOutcomeKind.PATH_TRAVERSAL


# ── отсутствие хардкода путей ──────────────────────────────────────────


def test_no_hardcoded_project_paths():
    root = Path(__file__).resolve().parents[2] / "app" / "services"
    for path in (
        root / "kopia" / "paths.py",
        root / "kopia" / "connection.py",
        root / "kopia" / "gateway.py",
        root / "kopia_backup_manager.py",
        root / "backup_manager.py",
    ):
        source = path.read_text(encoding="utf-8")
        assert "/projects/apps-service-opus" not in source


def test_default_core_root_is_sibling_of_services(monkeypatch, tmp_path):
    """B4: единый резолвер — core_root = services_root.parent / '_core'."""
    from app.config import settings

    services_root = tmp_path / "services"
    services_root.mkdir()
    monkeypatch.setattr(settings, "SERVICES_PATH", services_root)
    monkeypatch.setattr(settings, "CORE_PATH", None)

    resolver = ServicePathResolver()

    assert resolver.services_root == services_root
    assert resolver.core_root == tmp_path / "_core"


def test_core_path_setting_overrides_core_root(monkeypatch, tmp_path):
    """B4: явный CORE_PATH из Settings имеет приоритет над sibling-эвристикой."""
    from app.config import settings

    services_root = tmp_path / "services"
    services_root.mkdir()
    custom_core = tmp_path / "custom-core"
    monkeypatch.setattr(settings, "SERVICES_PATH", services_root)
    monkeypatch.setattr(settings, "CORE_PATH", custom_core)

    resolver = ServicePathResolver()

    assert resolver.core_root == custom_core
