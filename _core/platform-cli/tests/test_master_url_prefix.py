"""Регрессия: ``master_url`` с путём ``/admin`` (приёмка стенда yoga, п.5).

Production не публикует порт Master на хост (дефолт CLI
``http://localhost:8001`` не работает); ``install-server.sh`` прописывает
``master_url: https://<PLATFORM_DOMAIN>/admin`` в gitignored
``.ops-config.local.yml`` (deep-merge поверх ``.ops-config.yml``).

Проверяется цепочка без сети:

- ``make_app_config`` берёт ``master_url`` с путём из deep-merge
  ``.ops-config.local.yml``;
- ``MasterAdapter`` клеит API-пути к ``master_url`` с путём
  (``rstrip('/')`` + ``/healthz`` → ``https://domain/admin/healthz``): Caddy
  ``uri strip_prefix /admin`` доводит запрос до Master как ``/healthz``,
  ``/api/...`` → ``/api/...``; завершающий слэш в ``master_url`` не ломает URL.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from apps_platform.config import make_app_config
from apps_platform.sources.master import (
    BACKUPS_PATH_TEMPLATE,
    HEALTH_SNAPSHOT_PATH,
    INFO_PATH,
    SERVICES_PATH,
    MasterAdapter,
)

_MASTER_URL = "https://apps.example.test/admin"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Чистое окружение: env-переменные конфига сняты, XDG — в tmp."""
    for var in (
        "OPS_PROJECT_ROOT",
        "OPS_CONFIG_PATH",
        "SERVICES_ROOT",
        "PLATFORM_ENV",
        "PLATFORM_SSL_VERIFY",
        "PLATFORM_API_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class _RecordingHTTP:
    """Подмена ``requests.get``: пишет URL каждого вызова."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.urls.append(url)
        if url.endswith(SERVICES_PATH):
            return _FakeResponse(200, [{"name": "support", "visibility": "public"}])
        return _FakeResponse(200, {"status": "ok", "api_version": "1.0"})


def _prod_project(tmp_path: Path) -> Path:
    """Корень проекта как на проде: tracked .ops-config.yml без master_url +
    gitignored .ops-config.local.yml с master_url через Caddy /admin."""
    root = tmp_path / "apps"
    root.mkdir()
    (root / ".ops-root").touch()
    (root / ".ops-config.yml").write_text(
        f"environment: server\nproject_root: {root}\ncore_path: _core\nservices_path: services\n",
        encoding="utf-8",
    )
    (root / ".ops-config.local.yml").write_text(
        f"master_url: {_MASTER_URL}\n",
        encoding="utf-8",
    )
    return root


class TestMasterUrlFromLocalOverride:
    def test_make_app_config_reads_master_url_with_path(self, tmp_path: Path) -> None:
        """master_url с путём приходит из deep-merge .ops-config.local.yml."""
        root = _prod_project(tmp_path)
        cfg = make_app_config(root, system_config_paths=[])
        assert cfg.master_url == _MASTER_URL

    def test_default_still_used_without_local_override(self, tmp_path: Path) -> None:
        """Без .ops-config.local.yml — прежний дефолт (регрессия не ломается)."""
        root = tmp_path / "plain"
        root.mkdir()
        (root / ".ops-config.yml").write_text(f"environment: server\nproject_root: {root}\n", encoding="utf-8")
        cfg = make_app_config(root, system_config_paths=[])
        assert cfg.master_url == "http://localhost:8001"


class TestMasterAdapterUrlJoin:
    @pytest.mark.parametrize(
        "base_url",
        [_MASTER_URL, _MASTER_URL + "/", _MASTER_URL.rstrip("/")],
    )
    def test_api_paths_joined_under_prefixed_master_url(self, tmp_path: Path, base_url: str) -> None:
        """``master_url.rstrip('/') + path``: Caddy strip_prefix /admin доводит
        до Master как /healthz, /api/... — путь без дублей и без потери /admin."""
        root = _prod_project(tmp_path)
        cfg = make_app_config(root, system_config_paths=[])
        # Тот же конфиг, но с завершающим слэшем — URL не должен меняться.
        cfg = _replace_master_url(cfg, base_url)
        http = _RecordingHTTP()
        adapter = MasterAdapter(cfg, http_get=http)

        adapter.info()
        adapter.health_snapshot()
        adapter.last_backups()

        assert http.urls == [
            base_url.rstrip("/") + INFO_PATH,
            base_url.rstrip("/") + HEALTH_SNAPSHOT_PATH,
            base_url.rstrip("/") + SERVICES_PATH,
            base_url.rstrip("/") + BACKUPS_PATH_TEMPLATE.format(service="support"),
        ]
        for url in http.urls:
            assert url.startswith(_MASTER_URL + "/"), url
            assert "//" not in url.removeprefix("https://"), url

    def test_end_to_end_local_override_to_request_url(self, tmp_path: Path) -> None:
        """Полная цепочка: .ops-config.local.yml → AppConfig → URL запроса."""
        root = _prod_project(tmp_path)
        cfg = make_app_config(root, system_config_paths=[])
        http = _RecordingHTTP()
        MasterAdapter(cfg, http_get=http).info()
        assert http.urls == [f"{_MASTER_URL}{INFO_PATH}"]


def _replace_master_url(cfg: Any, url: str) -> Any:
    """AppConfig (frozen) с другим master_url — через dataclasses.replace."""
    from dataclasses import replace

    return replace(cfg, master_url=url)
