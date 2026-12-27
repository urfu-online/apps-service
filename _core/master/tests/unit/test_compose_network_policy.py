"""Тесты сетевой политики Master (T1.3, ADR-004 §4).

Production compose не публикует порт Master на хост (только internal
``expose: ["8000"]`` для ``platform_network``); dev-compose допускает порт
исключительно на loopback ``127.0.0.1:8001:8000``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

MASTER_DIR = Path(__file__).resolve().parents[2]


def _load_compose(name: str) -> tuple[dict, str]:
    path = MASTER_DIR / name
    assert path.is_file(), f"не найден compose-файл {path}"
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data, text


def _master_service(data: dict) -> dict:
    services = data.get("services") or {}
    assert "master" in services, "в compose нет сервиса master"
    return services["master"]


def test_production_compose_does_not_publish_master_port():
    data, text = _load_compose("docker-compose.yml")
    master = _master_service(data)

    assert "ports" not in master, "production compose не должен публиковать порты Master"
    assert "8001:8000" not in text
    assert "8000:8000" not in text
    assert master.get("expose") == ["8000"]


def test_dev_compose_publishes_port_only_on_loopback():
    data, text = _load_compose("docker-compose.dev.yml")
    master = _master_service(data)

    ports = master.get("ports") or []
    assert ports == ["127.0.0.1:8001:8000"], f"ожидается только loopback-порт, получено: {ports!r}"
    assert not any(str(port).startswith("8001:") for port in ports)
    assert not any(str(port).startswith("8000:") for port in ports)
    assert all(str(port).startswith("127.0.0.1:") for port in ports)
    assert "8001:8000" in text


def test_production_compose_sets_required_ui_auth_mode_default():
    data, _text = _load_compose("docker-compose.yml")
    master = _master_service(data)
    environment = master.get("environment") or []

    assert isinstance(environment, list)
    assert "MASTER_UI_AUTH_MODE=${MASTER_UI_AUTH_MODE:-required}" in environment
