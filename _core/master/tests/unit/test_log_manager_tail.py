"""Тесты ``LogManager``/``DockerManager`` с ``TailSpec`` (T2.5, ADR-006 §9).

Проверяется:
- ``DockerManager.get_logs`` транслирует ``TailSpec.All`` в Docker SDK
  ``tail="all"`` и ``TailSpec.Lines(n)`` в ``n``; ``tail=0`` не передаётся;
- ``LogManager.get_service_logs``/``search_logs``/``export_logs`` работают
  через ``TailSpec``, экспорт контейнера с логами создаёт непустой файл.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import docker_manager as docker_manager_module
from app.services import log_manager as log_manager_module
from app.services.docker_manager import DockerManager
from app.services.log_manager import LogManager
from app.services.tail_spec import TailSpec


class _FakeContainer:
    def __init__(self, name: str = "demo-1", payload: bytes = b"line-1\nline-2\nline-3\n"):
        self.name = name
        self.payload = payload
        self.log_calls: list[dict] = []

    def logs(self, **kwargs) -> bytes:
        self.log_calls.append(dict(kwargs))
        return self.payload


class _FakeContainers:
    def __init__(self, containers: list[_FakeContainer]):
        self._containers = containers
        self.list_calls: list[dict] = []

    def list(self, all: bool = False, filters: dict | None = None):
        self.list_calls.append({"all": all, "filters": filters})
        return list(self._containers)


class _FakeDockerClient:
    def __init__(self, containers: list[_FakeContainer]):
        self.containers = _FakeContainers(containers)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _RecordingDockerManager:
    """Fake ``DockerManager`` с записью аргумента ``tail``."""

    def __init__(self, payload: str = "line-1\nline-2\nline-3\n"):
        self.payload = payload
        self.calls: list[tuple] = []

    def get_logs(self, service, tail, since=None) -> str:
        self.calls.append((service.name, tail, since))
        return self.payload


def _service(name: str = "demo"):
    return SimpleNamespace(name=name)


class TestDockerManagerTailSpec:
    def test_all_translates_to_docker_tail_all(self, monkeypatch):
        container = _FakeContainer(payload=b"hello\nworld\n")
        client = _FakeDockerClient([container])
        monkeypatch.setattr(docker_manager_module, "docker_client", lambda: client)

        manager = DockerManager(notifier=AsyncMock())
        result = manager.get_logs(_service(), TailSpec.All)

        assert "hello" in result and "world" in result
        assert len(container.log_calls) == 1
        call = container.log_calls[0]
        assert call["tail"] == "all"
        assert call["tail"] != 0
        assert call["timestamps"] is True

    def test_lines_translates_to_n(self, monkeypatch):
        container = _FakeContainer(payload=b"hello\n")
        client = _FakeDockerClient([container])
        monkeypatch.setattr(docker_manager_module, "docker_client", lambda: client)

        manager = DockerManager(notifier=AsyncMock())
        manager.get_logs(_service(), TailSpec.Lines(25))

        assert container.log_calls[-1]["tail"] == 25
        assert container.log_calls[-1]["tail"] != 0

    @pytest.mark.parametrize("raw_tail", [0, -1, 10])
    def test_rejects_raw_int_tail(self, monkeypatch, raw_tail):
        container = _FakeContainer()
        client = _FakeDockerClient([container])
        monkeypatch.setattr(docker_manager_module, "docker_client", lambda: client)

        manager = DockerManager(notifier=AsyncMock())
        with pytest.raises(TypeError):
            manager.get_logs(_service(), raw_tail)  # type: ignore[arg-type]
        assert container.log_calls == []


class TestLogManagerTailSpec:
    @pytest.mark.asyncio
    async def test_get_service_logs_applies_tail_and_cache(self, tmp_path):
        fake_docker = _RecordingDockerManager()
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)
        service = _service()

        lines = await manager.get_service_logs(service, TailSpec.Lines(2))
        assert lines == ["line-2", "line-3"]
        assert fake_docker.calls == [("demo", TailSpec.Lines(2), None)]

        # Из кэша: без нового вызова Docker, срез применяется к запрошенному tail
        cached_lines = await manager.get_service_logs(service, TailSpec.Lines(1))
        assert cached_lines == ["line-3"]
        assert len(fake_docker.calls) == 1

        all_cached = await manager.get_service_logs(service, TailSpec.All)
        assert all_cached == ["line-1", "line-2", "line-3"]
        assert len(fake_docker.calls) == 1

        refreshed = await manager.get_service_logs(service, TailSpec.All, skip_cache=True)
        assert refreshed == ["line-1", "line-2", "line-3"]
        assert fake_docker.calls[-1][1] == TailSpec.All

    @pytest.mark.asyncio
    async def test_get_service_logs_rejects_raw_int_tail(self, tmp_path):
        fake_docker = _RecordingDockerManager()
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)

        with pytest.raises(TypeError):
            await manager.get_service_logs(_service(), 0)  # type: ignore[arg-type]
        assert fake_docker.calls == []

    @pytest.mark.asyncio
    async def test_search_full_scan_uses_tail_all(self, tmp_path):
        fake_docker = _RecordingDockerManager(payload="alpha\nerror-1\nerror-2\n")
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)

        result = await manager.search_logs(_service(), "error", full_scan=True)

        assert result == ["error-1", "error-2"]
        assert fake_docker.calls[-1][1] == TailSpec.All

    @pytest.mark.asyncio
    async def test_export_logs_default_all_writes_non_empty_file(self, tmp_path):
        fake_docker = _RecordingDockerManager()
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)

        export_path = await manager.export_logs(_service())

        assert export_path.exists()
        assert export_path.stat().st_size > 0
        content = export_path.read_text(encoding="utf-8")
        assert "line-1" in content
        assert "line-3" in content
        assert fake_docker.calls[-1][1] == TailSpec.All
        assert all(call[1] != 0 for call in fake_docker.calls)

    @pytest.mark.asyncio
    async def test_export_logs_with_lines_and_explicit_path(self, tmp_path):
        fake_docker = _RecordingDockerManager()
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)
        explicit = tmp_path / "custom_export.txt"

        export_path = await manager.export_logs(
            _service(),
            tail=TailSpec.Lines(2),
            export_path=explicit,
        )

        assert export_path == explicit.resolve()
        assert export_path.read_text(encoding="utf-8") == "line-2\nline-3\n"
        assert fake_docker.calls[-1][1] == TailSpec.Lines(2)

    @pytest.mark.asyncio
    async def test_export_logs_rejects_raw_int_tail(self, tmp_path):
        fake_docker = _RecordingDockerManager()
        manager = LogManager(docker_manager=fake_docker, safe_export_path=tmp_path)

        with pytest.raises(TypeError):
            await manager.export_logs(_service(), 0)  # type: ignore[arg-type]
        assert fake_docker.calls == []

    @pytest.mark.asyncio
    async def test_export_logs_end_to_end_fake_docker_sdk_no_tail_zero(self, monkeypatch, tmp_path):
        container = _FakeContainer(
            payload=b"2026-01-01T00:00:00Z INFO started\n2026-01-01T00:01:00Z ERROR boom\n"
        )
        client = _FakeDockerClient([container])
        monkeypatch.setattr(docker_manager_module, "docker_client", lambda: client)

        docker_manager = DockerManager(notifier=AsyncMock())
        manager = LogManager(docker_manager=docker_manager, safe_export_path=tmp_path)

        export_path = await manager.export_logs(_service())

        assert export_path.exists()
        assert export_path.stat().st_size > 0
        content = export_path.read_text(encoding="utf-8")
        assert "started" in content
        assert "boom" in content
        assert container.log_calls
        for call in container.log_calls:
            assert call["tail"] == "all"
            assert call["tail"] != 0
