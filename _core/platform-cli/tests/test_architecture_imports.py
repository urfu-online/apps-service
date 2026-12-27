"""Архитектурные тесты T3.1: границы composition root ↔ 8 адаптеров (ADR-007 §1).

Проверяют по AST (без импорта тяжёлых модулей) и по сигнатурам конструкторов:

- v2-адаптеры не импортируют ``legacy_cli`` (включая ``_Exit``/печать v1) и не
  вызывают ``make_app_config``/``_resolve_config`` — ``AppConfig`` приходит из
  composition root;
- v2-адаптеры не читают окружение (``os.environ``/``os.getenv``) — в частности
  ``SERVICES_ROOT``/``OPS_PROJECT_ROOT``: эти переменные читаются только в
  ``config.py``;
- конструкторы всех 8 адаптеров требуют обязательный ``config: AppConfig``.

``sources/compose.py`` — v1-обёртка (перенос в P3), в список 8 адаптеров не
входит; её импорт ``legacy_cli`` допустим и проверяется отдельно в
``test_sources.py``.
"""

from __future__ import annotations

import ast
import inspect
from importlib import import_module
from pathlib import Path

import pytest

from apps_platform.config import AppConfig

#: Модули 8 v2-адаптеров (закрытый список портов ADR-002, без v1-обёртки compose.py).
V2_ADAPTER_MODULES: tuple[str, ...] = (
    "filesystem.py",
    "caddy.py",
    "master.py",
    "docker.py",
    "probe.py",
    "locks.py",
    "cache.py",
    "journal.py",
)

#: Класс адаптера → модуль ``apps_platform.sources.*``.
ADAPTER_CLASSES: tuple[tuple[str, str], ...] = (
    ("FilesystemDiscovery", "filesystem"),
    ("CaddyAdapter", "caddy"),
    ("MasterAdapter", "master"),
    ("DockerAdapter", "docker"),
    ("ProbeAdapter", "probe"),
    ("LocksManager", "locks"),
    ("CacheAdapter", "cache"),
    ("JournalAdapter", "journal"),
)

#: Переменные окружения корня, которые запрещено читать адаптерам.
ROOT_ENV_VARS: tuple[str, ...] = ("SERVICES_ROOT", "OPS_PROJECT_ROOT")


def _sources_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "apps_platform" / "sources"


def _tree(module_name: str) -> ast.Module:
    return ast.parse((_sources_dir() / module_name).read_text(encoding="utf-8"))


def _imported_modules(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(полные имена модулей, имена в ``from apps_platform import ...``)."""
    modules: set[str] = set()
    from_apps_platform: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
            if node.module == "apps_platform":
                from_apps_platform.update(alias.name for alias in node.names)
    return modules, from_apps_platform


def _called_names(tree: ast.Module) -> set[str]:
    """Имена функций/методов, вызываемых в модуле (``f(...)`` и ``x.f(...)``)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            names.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            names.add(node.func.attr)
    return names


def _function_names(tree: ast.Module) -> set[str]:
    return {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


@pytest.mark.parametrize("module_name", V2_ADAPTER_MODULES)
def test_v2_adapter_does_not_import_legacy_cli(module_name: str) -> None:
    """Ни один v2-адаптер не импортирует ``legacy_cli`` (граница v1 — только entrypoint)."""
    tree = _tree(module_name)
    modules, from_apps_platform = _imported_modules(tree)

    assert "apps_platform.legacy_cli" not in modules, module_name
    assert "legacy_cli" not in from_apps_platform, module_name
    assert "legacy_cli" not in _imported_modules(tree)[0], module_name


@pytest.mark.parametrize("module_name", V2_ADAPTER_MODULES)
def test_v2_adapter_does_not_resolve_app_config_itself(module_name: str) -> None:
    """Адаптеры не вызывают ``make_app_config`` и не содержат lazy ``_resolve_config``."""
    tree = _tree(module_name)
    modules, from_apps_platform = _imported_modules(tree)
    names = _called_names(tree)
    defined = _function_names(tree)

    assert "make_app_config" not in modules, module_name
    assert "make_app_config" not in from_apps_platform, module_name
    assert "make_app_config" not in names, module_name
    assert "_resolve_config" not in names, module_name
    assert "_resolve_config" not in defined, module_name
    assert "_Exit" not in {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}, module_name


@pytest.mark.parametrize("module_name", V2_ADAPTER_MODULES)
def test_v2_adapter_does_not_read_environment(module_name: str) -> None:
    """Ни один v2-адаптер не читает env (``os.environ``/``os.getenv``/``environ``/``getenv``)."""
    tree = _tree(module_name)

    env_refs: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in {"environ", "getenv"}:
            env_refs.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
            env_refs.append(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in ROOT_ENV_VARS:
            env_refs.append(node.value)
    assert not env_refs, f"{module_name}: чтение окружения в адаптере: {sorted(env_refs)}"


@pytest.mark.parametrize(("class_name", "module_suffix"), ADAPTER_CLASSES)
def test_adapter_constructor_requires_config(class_name: str, module_suffix: str) -> None:
    """Конструктор каждого из 8 адаптеров требует обязательный ``config: AppConfig``."""
    module = import_module(f"apps_platform.sources.{module_suffix}")
    adapter_cls = getattr(module, class_name)
    signature = inspect.signature(adapter_cls.__init__)
    assert "config" in signature.parameters, class_name
    param = signature.parameters["config"]
    assert param.default is inspect.Parameter.empty, f"{class_name}: config не обязателен"
    assert param.annotation in {"AppConfig", AppConfig} or param.annotation is AppConfig, class_name
    with pytest.raises(TypeError):
        adapter_cls()  # type: ignore[call-arg]


def test_config_module_is_the_only_services_root_env_reader() -> None:
    """``SERVICES_ROOT`` читается только в config-слое (не в ``apps_platform`` вне config/legacy)."""
    apps_dir = Path(__file__).resolve().parents[1] / "apps_platform"
    offenders: list[str] = []
    for path in sorted(apps_dir.rglob("*.py")):
        rel = path.relative_to(apps_dir).as_posix()
        if rel == "config.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == "SERVICES_ROOT":
                offenders.append(rel)
                break
    assert not offenders, f"SERVICES_ROOT упоминается вне config-слоя: {offenders}"
