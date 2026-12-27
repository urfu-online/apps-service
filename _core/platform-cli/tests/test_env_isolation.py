"""M10/T3.9: изоляция окружения subprocess-тестов ``platform2``.

Sentinel-прогоны доказывают, что выставленные в окружении тестового процесса
``SERVICES_ROOT``, ``HOME``/XDG-пути и proxy-переменные не влияют на результат
``platform2``: ``tests/fixtures/support.py::make_env`` снимает их из
родительского окружения и перенаправляет домашний/XDG-каталоги в tmp-корень
прогона (реальные каталог сервисов, пользовательский конфиг и кэш не читаются).
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.fixtures.support import ISOLATE_VARS, make_env, make_ops_project, run_platform2

#: Корень пакета этой рабочей копии — ``PYTHONPATH`` subprocess-прогонов.
PKG_ROOT: Path = Path(__file__).resolve().parent.parent

#: Префикс sentinel-значений: не должен попасть в окружение дочернего процесса.
_SENTINEL_PREFIX: str = "/sentinel"

#: Переменные, которые ``make_env`` обязан удалить (не наследовать).
_STRIPPED_VARS: tuple[str, ...] = (
    "SERVICES_ROOT",
    "OPS_PROJECT_ROOT",
    "OPS_CONFIG_PATH",
    "PLATFORM_ENV",
    "PLATFORM_SSL_VERIFY",
    "PLATFORM_API_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

#: Пути, которые ``make_env`` перенаправляет внутрь tmp-каталога прогона.
_ISOLATED_PATH_VARS: tuple[str, ...] = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)


def _env_overrides() -> dict[str, str | None]:
    return {"PYTHONPATH": str(PKG_ROOT)}


def _set_sentinels(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _STRIPPED_VARS + _ISOLATED_PATH_VARS:
        monkeypatch.setenv(key, f"{_SENTINEL_PREFIX}/{key.lower()}")


def _unused_port() -> int:
    """Свободный локальный порт (закрывается сразу после bind)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _local_master() -> Iterator[int]:
    """Локальный HTTP-сервер Master: ``GET /healthz`` → 200 JSON."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                body = json.dumps({"version": "1.2.3", "api_version": "1.0"}).encode("utf-8")
                self.send_response(200)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Без шума в stderr тестов."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_make_env_strips_sentinels_and_isolates_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``make_env``: sentinel-env снят, HOME/XDG существуют внутри tmp-прогона."""
    _set_sentinels(monkeypatch)
    assert set(ISOLATE_VARS) >= set(_STRIPPED_VARS) | set(_ISOLATED_PATH_VARS)

    env = make_env(tmp_path)

    for key in _STRIPPED_VARS:
        assert key not in env, key
    for key in _ISOLATED_PATH_VARS:
        path = Path(env[key])
        assert path.is_dir(), (key, path)
        assert path.is_relative_to(tmp_path), (key, path)
    assert not any(_SENTINEL_PREFIX in value for value in env.values())
    assert env["NO_COLOR"] == "1"
    assert env["PYTHONUTF8"] == "1"


def test_services_root_sentinel_does_not_affect_platform2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SERVICES_ROOT`` из окружения тестов не подменяет каталог сервисов."""
    project = make_ops_project(tmp_path / "proj")
    (project / "services" / "public" / "demo" / "service.yml").write_text(
        "name: demo\nvisibility: public\nrouting: none\n", encoding="utf-8"
    )

    poisoned = tmp_path / "poisoned-services" / "public" / "poisoned"
    poisoned.mkdir(parents=True)
    (poisoned / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (poisoned / "service.yml").write_text("name: poisoned\nvisibility: public\nrouting: none\n", encoding="utf-8")
    monkeypatch.setenv("SERVICES_ROOT", str(tmp_path / "poisoned-services"))

    result = run_platform2(
        ("service", "list", "--json"),
        cwd=project,
        env=make_env(tmp_path / "run", _env_overrides()),
    )

    assert result.returncode == 0, result.stderr
    names = {entry["name"] for entry in json.loads(result.stdout)["services"]}
    assert names == {"demo"}


def test_home_and_xdg_sentinels_do_not_affect_platform2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``HOME``/XDG из окружения тестов не читаются: user config и кэш — в tmp."""
    project = make_ops_project(tmp_path / "proj")
    (project / "services" / "public" / "demo" / "service.yml").write_text(
        "name: demo\nvisibility: public\nrouting: none\n", encoding="utf-8"
    )
    master_port = _unused_port()
    (project / ".ops-config.yml").write_text(f"master_url: http://127.0.0.1:{master_port}\n", encoding="utf-8")

    poisoned_home = tmp_path / "poisoned-home"
    poisoned_config = poisoned_home / ".config" / "platform" / "config.yml"
    poisoned_config.parent.mkdir(parents=True)
    # Если конфиг из poisoned HOME/XDG просочится — status оставит только resources.
    poisoned_config.write_text("status:\n  sections: [resources]\n", encoding="utf-8")
    for key, value in {
        "HOME": poisoned_home,
        "XDG_CONFIG_HOME": poisoned_home / ".config",
        "XDG_CACHE_HOME": poisoned_home / ".cache",
        "XDG_RUNTIME_DIR": poisoned_home / "run",
    }.items():
        monkeypatch.setenv(key, str(value))

    run_dir = tmp_path / "run"
    env = make_env(
        run_dir,
        {"PYTHONPATH": str(PKG_ROOT), "PATH": str(tmp_path / "no-bin")},
    )

    info = run_platform2(("info", "--json", "--project-dir", str(project)), cwd=project, env=env)
    assert info.returncode == 0, info.stderr
    paths = json.loads(info.stdout)["paths"]
    assert Path(paths["user_config"]).is_relative_to(run_dir)
    assert Path(paths["cache_dir"]).is_relative_to(run_dir)
    assert not Path(paths["user_config"]).is_relative_to(poisoned_home)

    status = run_platform2(("status", "--json", "--project-dir", str(project)), cwd=project, env=env)
    assert status.returncode == 0, status.stderr
    sections = set(json.loads(status.stdout)["sections"])
    assert "services" in sections
    assert "resources" not in sections


def test_proxy_sentinels_do_not_affect_platform2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Proxy-переменные из окружения тестов не перенаправляют HTTP-запросы CLI."""
    with _local_master() as port:
        project = make_ops_project(tmp_path / "proj")
        (project / ".ops-config.yml").write_text(f"master_url: http://127.0.0.1:{port}\n", encoding="utf-8")
        dead_proxy = f"http://127.0.0.1:{_unused_port()}"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(key, dead_proxy)
        monkeypatch.setenv("NO_PROXY", "example.invalid")
        monkeypatch.setenv("no_proxy", "example.invalid")

        result = run_platform2(
            ("info", "--json", "--project-dir", str(project)),
            cwd=project,
            env=make_env(
                tmp_path / "run",
                {"PYTHONPATH": str(PKG_ROOT), "PATH": str(tmp_path / "no-bin")},
            ),
        )

    assert result.returncode == 0, result.stderr
    deps = {item["name"]: item for item in json.loads(result.stdout)["dependencies"]}
    assert deps["master"]["available"] is True
    assert deps["master"].get("version") == "1.2.3"
