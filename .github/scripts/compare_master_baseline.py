#!/usr/bin/env python3
"""Сравнить падения unit-тестов Master с явным baseline.

Скрипт читает JUnit XML (``pytest --junitxml=...``) и baseline-файл со списком
известных падений (один pytest node ID на строку). Политика гейта:

* падение, которого нет в baseline (``failed_new``), — ошибка;
* запись baseline, которая больше не падает (``failed_fixed``), — ошибка с
  подсказкой удалить исправленный ID из baseline-файла;
* skipped-тесты и ошибки сбора/выполнения (``<error>``) — отдельная ошибка.

Exit codes:
    0 — падения совпадают с baseline, skipped/collection errors отсутствуют;
    1 — нарушение baseline-политики;
    2 — ошибка аргументов, чтения или разбора JUnit XML.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_BASELINE = (
    Path(__file__).resolve().parents[1] / "ci" / "master-test-baseline.txt"
)


def _localname(tag: str) -> str:
    """Локальное имя XML-тега без namespace."""
    return tag.rsplit("}", 1)[-1]


def _int_attr(element: ET.Element, name: str) -> int:
    """Прочитать целочисленный атрибут, считая отсутствие/мусор нулём."""
    try:
        return int(element.get(name, "0"))
    except (TypeError, ValueError):
        return 0


def _testcase_id(testcase: ET.Element) -> str:
    """Идентификатор теста в формате JUnit: ``classname::name``."""
    classname = (testcase.get("classname") or "").strip()
    name = (testcase.get("name") or "").strip()
    if classname and name:
        return f"{classname}::{name}"
    return name or classname or "<unknown>"


def parse_junit(
    junit_path: Path,
) -> tuple[set[str], set[str], set[str], str | None]:
    """Разобрать JUnit XML.

    Возвращает ``(failed, errors, skipped, parse_error)``. Множества содержат
    ID в JUnit-формате ``classname::name``.
    """
    try:
        root = ET.parse(junit_path).getroot()
    except (OSError, ET.ParseError) as exc:
        message = f"не удалось прочитать JUnit XML {junit_path}: {exc}"
        return set(), set(), set(), message

    failed: set[str] = set()
    errors: set[str] = set()
    skipped: set[str] = set()

    suite_errors = 0
    suite_failures = 0
    suite_skipped = 0

    for element in root.iter():
        tag = _localname(element.tag)
        if tag == "testsuite":
            suite_errors += _int_attr(element, "errors")
            suite_failures += _int_attr(element, "failures")
            suite_skipped += _int_attr(element, "skipped")
        elif tag == "testcase":
            test_id = _testcase_id(element)
            child_tags = {_localname(child.tag) for child in element}
            if "failure" in child_tags:
                failed.add(test_id)
            if "error" in child_tags:
                errors.add(test_id)
            if "skipped" in child_tags:
                skipped.add(test_id)

    # На случай JUnit XML, где счётчики в <testsuite> есть, а testcase-деталей нет.
    if suite_errors > len(errors):
        errors.add(f"<testsuite: ещё {suite_errors - len(errors)} error(s)>")
    if suite_failures > len(failed):
        failed.add(f"<testsuite: ещё {suite_failures - len(failed)} failure(s)>")
    if suite_skipped > len(skipped):
        skipped.add(f"<testsuite: ещё {suite_skipped - len(skipped)} skipped>")

    return failed, errors, skipped, None


def canonical_id(raw_id: str) -> str:
    """Привести pytest node ID и JUnit ID к одному ключу сравнения.

    ``tests/unit/test_x.py::Class::test`` и
    ``tests.unit.test_x.Class::test`` дают одинаковый ключ
    ``tests.unit.test_x.Class::test``.
    """
    raw_id = raw_id.strip()
    if "::" not in raw_id:
        return raw_id

    parts = raw_id.split("::")
    head = parts[0]
    if "/" in head or head.endswith(".py"):
        module_path = head.removesuffix(".py").lstrip("./")
        module = module_path.replace("/", ".")
        class_parts = [part for part in parts[1:-1] if part]
        method = parts[-1]
        return f"{'.'.join([module, *class_parts])}::{method}"
    return raw_id


def load_baseline(path: Path) -> tuple[list[str], str | None]:
    """Прочитать baseline: по одному node ID на строку, пустые строки игнорируются."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [], f"не удалось прочитать baseline {path}: {exc}"

    entries = [line.strip() for line in content.splitlines() if line.strip()]
    return entries, None


def junit_to_nodeid(raw_id: str, rootdir: Path | None) -> str:
    """Попытаться показать JUnit ID как pytest node ID (для читаемых сообщений)."""
    if rootdir is None or "::" not in raw_id:
        return raw_id
    classname, name = raw_id.split("::", 1)
    parts = classname.split(".")
    for index in range(len(parts), 0, -1):
        candidate = rootdir.joinpath(*parts[:index]).with_suffix(".py")
        try:
            if candidate.is_file():
                relative = candidate.relative_to(rootdir).as_posix()
                classes = parts[index:]
                return "::".join([relative, *classes, name])
        except ValueError:
            continue
    return raw_id


def _print_failures(
    failed: set[str],
    baseline_entries: list[str],
    rootdir: Path | None,
) -> bool:
    """Сравнить failed с baseline и напечатать отчёт.

    Возвращает True, если падения совпадают с baseline.
    """
    baseline_map: dict[str, str] = {}
    duplicates: list[str] = []
    for entry in baseline_entries:
        key = canonical_id(entry)
        if key in baseline_map:
            duplicates.append(entry)
        else:
            baseline_map[key] = entry

    failed_map: dict[str, str] = {}
    for raw_id in sorted(failed):
        failed_map.setdefault(canonical_id(raw_id), raw_id)

    failed_new = sorted(set(failed_map) - set(baseline_map))
    failed_fixed = sorted(set(baseline_map) - set(failed_map))

    print(f"Baseline записей: {len(baseline_entries)}")
    if duplicates:
        print("ОШИБКА: дубликаты в baseline:")
        for entry in duplicates:
            print(f"  {entry}")
        return False

    print(f"Падений в JUnit XML: {len(failed)}")

    if failed_new:
        print(
            "НОВЫЕ ПАДЕНИЯ (нет в baseline; исправьте тест/код, "
            "baseline расширять нельзя):"
        )
        for key in failed_new:
            print(f"  {junit_to_nodeid(failed_map[key], rootdir)}")

    if failed_fixed:
        print(
            "ИСПРАВЛЕННЫЕ ПАДЕНИЯ (ID всё ещё в baseline): "
            "удалите эти строки из .github/ci/master-test-baseline.txt:"
        )
        for key in failed_fixed:
            print(f"  {baseline_map[key]}")

    if not failed_new and not failed_fixed:
        print(f"OK: падения совпадают с baseline ({len(failed)} ID)")
        return True

    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сравнить failed node ID из JUnit XML с baseline Master.",
    )
    parser.add_argument(
        "junit_xml_pos",
        nargs="?",
        help="Путь к JUnit XML (альтернатива --junit-xml).",
    )
    parser.add_argument(
        "baseline_pos",
        nargs="?",
        help="Путь к baseline-файлу (альтернатива --baseline).",
    )
    parser.add_argument(
        "--junit-xml",
        "--junitxml",
        "--junit",
        dest="junit_xml",
        help="Путь к JUnit XML из pytest --junitxml=...",
    )
    parser.add_argument(
        "--baseline",
        "-b",
        dest="baseline",
        help=f"Путь к baseline-файлу (по умолчанию {DEFAULT_BASELINE})",
    )
    parser.add_argument(
        "--rootdir",
        "-r",
        dest="rootdir",
        help="Корень проекта Master для читаемого вывода node ID.",
    )
    parser.add_argument(
        "--pytest-exit-code",
        type=int,
        default=None,
        help="Код возврата pytest (0 или 1 допустимы; остальные — ошибка).",
    )
    args = parser.parse_args(argv)

    junit_arg = args.junit_xml or args.junit_xml_pos
    if not junit_arg:
        parser.error("не указан путь к JUnit XML (--junit-xml)")
    baseline_arg = args.baseline or args.baseline_pos
    baseline_path = Path(baseline_arg) if baseline_arg else DEFAULT_BASELINE
    junit_path = Path(junit_arg)
    rootdir = Path(args.rootdir).resolve() if args.rootdir else None

    failed, errors, skipped, parse_error = parse_junit(junit_path)
    if parse_error:
        print(f"ОШИБКА: {parse_error}", file=sys.stderr)
        return 2

    baseline_entries, baseline_error = load_baseline(baseline_path)
    if baseline_error:
        print(f"ОШИБКА: {baseline_error}", file=sys.stderr)
        return 2

    ok = True

    if args.pytest_exit_code is not None and args.pytest_exit_code not in (0, 1):
        print(
            f"ОШИБКА: pytest завершился с кодом {args.pytest_exit_code} "
            f"(ожидается только 0 или 1; проверьте collection/runtime ошибки)"
        )
        ok = False

    if errors:
        print(f"ОШИБКИ СБОРА/ВЫПОЛНЕНИЯ (errors): {len(errors)}")
        for raw_id in sorted(errors):
            print(f"  {junit_to_nodeid(raw_id, rootdir)}")
        ok = False

    if skipped:
        print(
            f"ПРОПУЩЕННЫЕ ТЕСТЫ (skipped): {len(skipped)} — "
            f"пропуски не входят в baseline-политику"
        )
        for raw_id in sorted(skipped):
            print(f"  {junit_to_nodeid(raw_id, rootdir)}")
        ok = False

    if args.pytest_exit_code == 0 and (failed or errors):
        print("ОШИБКА: pytest вернул 0, но в JUnit XML есть падения/ошибки")
        ok = False
    if args.pytest_exit_code == 1 and not failed and not errors:
        print("ОШИБКА: pytest вернул 1, но в JUnit XML нет падений/ошибок")
        ok = False

    if not _print_failures(failed, baseline_entries, rootdir):
        ok = False

    if not ok:
        print("ИТОГ: гейт Master не пройден (см. сообщения выше).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
