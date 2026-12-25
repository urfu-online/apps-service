"""Тесты для APIClient (aiohttp + tenacity) — поведение v2.

Контракт v2 (``apps_platform/api_client.py``):

- сессия создаётся в :meth:`APIClient.start` (заголовки/timeout на уровне
  сессии), лениво — из ``_request``, если ``_session`` отсутствует или ``closed``;
- единый низкоуровневый :meth:`APIClient._request` (``method=``/``url=``/
  ``json=``/``params=``/``ssl=`` kwargs, ``raise_for_status()``, ответ —
  async-контекст-менеджер); публичные обёртки ``post``/``get``/``delete``;
- HTTP-статусные ошибки конвертируются в ``APIClientError`` **внутри**
  ``_request`` → tenacity их не ретраит; ретраи (3 попытки, exponential
  backoff) живут только на network-уровне (``aiohttp.ClientError``,
  ``asyncio.TimeoutError``) в ``_request_idempotent`` (GET/DELETE);
- ``create_backup(service)`` — без ``dry_run`` (dry_run убран из клиента;
  статус ``dry_run`` может приехать в ответе сервера как passthrough);
- ответы — ``dict`` (не атрибут-объекты); не-JSON ответ → ``{"text": ...}``.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import ClientResponseError, ClientSession, ClientTimeout

from apps_platform.api_client import APIClient as BackupAPIClient
from apps_platform.api_client import APIClientError

# APIClient возвращает dict[str, Any]; алиас для читаемости legacy-тестов
BackupResponse = dict

BASE_URL = "http://localhost:8000"


def _client_response_error(status: int, message: str) -> ClientResponseError:
    """Настоящий ``ClientResponseError`` — side_effect для ``raise_for_status``."""
    return ClientResponseError(
        request_info=MagicMock(),
        history=(),
        status=status,
        message=message,
    )


def _mock_response(
    *,
    status: int = 200,
    json_data: Any = None,
    text: str = "",
    content_type: str | None = "application/json",
    error: Exception | None = None,
) -> AsyncMock:
    """AsyncMock ответа aiohttp: async-CM + ``raise_for_status`` + заголовки.

    ``raise_for_status`` — синхронный :class:`Mock` (у ``_request`` он не
    await'ится); при ``error`` бросает его — как настоящий aiohttp на
    4xx/5xx.
    """
    response = AsyncMock()
    response.status = status
    response.headers = {"Content-Type": content_type} if content_type is not None else {}
    response.json = AsyncMock(return_value=json_data)
    response.text = AsyncMock(return_value=text)
    response.raise_for_status = Mock(side_effect=error) if error is not None else Mock()
    response.__aenter__.return_value = response
    response.__aexit__.return_value = None
    return response


class TestBackupAPIClient:
    """Тесты для Async HTTP клиента с ретраями."""

    @pytest.fixture
    def mock_session(self) -> AsyncMock:
        """Мок aiohttp.ClientSession.

        ``closed = False`` обязателен: ``_request`` проверяет
        ``self._session.closed`` и иначе пересоздаёт сессию через ``start()``
        (у AutoMock'а ``closed`` — truthy). ``request`` — :class:`MagicMock`:
        настоящий ``ClientSession.request`` не await'ится, а возвращает
        async-контекст-менеджер, и ``_request`` использует его через
        ``async with`` сразу.
        """
        session = AsyncMock(spec=ClientSession)
        session.closed = False
        session.request = MagicMock()
        session.close = AsyncMock()
        return session

    @pytest.fixture
    def api_client(self, mock_session: AsyncMock) -> BackupAPIClient:
        """Экземпляр BackupAPIClient с моком сессии."""
        client = BackupAPIClient(base_url=BASE_URL, api_key="test-key")
        client._session = mock_session
        return client

    @pytest.fixture
    def backup_response_success(self) -> dict[str, Any]:
        """Успешный ответ бэкапа."""
        return {
            "snapshot_id": "k123456789",
            "status": "success",
            "message": "Backup created",
            "dry_run": False,
        }

    @pytest.fixture
    def backup_response_dry_run(self) -> dict[str, Any]:
        """Ответ dry_run режима (passthrough с сервера; клиент dry_run не шлёт)."""
        return {
            "snapshot_id": None,
            "status": "dry_run",
            "message": "Dry run completed",
            "dry_run": True,
        }

    @pytest.fixture
    def backup_response_disabled(self) -> dict[str, Any]:
        """Ответ с отключённым бэкапом."""
        return {
            "snapshot_id": None,
            "status": "disabled",
            "message": "Backup disabled for service",
            "dry_run": False,
        }

    @pytest.fixture
    def backup_response_error(self) -> dict[str, Any]:
        """Ответ с ошибкой."""
        return {
            "snapshot_id": None,
            "status": "error",
            "message": "Failed to create backup",
            "error": "Permission denied",
        }

    @pytest.mark.asyncio
    async def test_context_manager(self) -> None:
        """Контекстный менеджер создаёт и закрывает сессию."""
        # Патч по месту линковки: api_client делает ``from aiohttp import ClientSession``
        with patch("apps_platform.api_client.ClientSession") as mock_session_class:
            mock_session_instance = AsyncMock()
            mock_session_instance.closed = False
            mock_session_class.return_value = mock_session_instance

            async with BackupAPIClient(base_url=BASE_URL) as client:
                assert client._session is mock_session_instance
                assert isinstance(client, BackupAPIClient)
                assert client.timeout == ClientTimeout(total=30)

            mock_session_instance.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_request_success(
        self, api_client: BackupAPIClient, mock_session: AsyncMock, backup_response_success: dict[str, Any]
    ) -> None:
        """Успешный запрос возвращает данные (JSON-ответ)."""
        mock_session.request.return_value = _mock_response(json_data=backup_response_success)

        result = await api_client._request("POST", "/api/backups/test/backup")

        assert result == backup_response_success
        mock_session.request.assert_called_once_with(
            method="POST",
            url=f"{BASE_URL}/api/backups/test/backup",
            json=None,
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_request_with_json_payload(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Запрос с JSON payload корректно передаётся."""
        mock_session.request.return_value = _mock_response(json_data={"status": "success"})

        payload = {"reason": "manual"}
        await api_client._request("POST", "/api/backups/test/backup", json_data=payload)

        call_kwargs = mock_session.request.call_args[1]
        assert call_kwargs["json"] == payload

    @pytest.mark.asyncio
    async def test_request_non_json_returns_text(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Не-JSON ответ (204/пустой body) → ``{"text": ...}``."""
        mock_session.request.return_value = _mock_response(status=204, content_type=None, text="")

        result = await api_client._request("DELETE", "/api/backups/snapshot/k1")

        assert result == {"text": ""}

    @pytest.mark.asyncio
    async def test_request_4xx_raises_immediately(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """4xx код → немедленный raise APIClientError (без ретраев)."""
        mock_session.request.return_value = _mock_response(
            status=404,
            error=_client_response_error(404, "Not Found"),
        )

        with pytest.raises(APIClientError) as exc_info:
            await api_client.get("/api/backups/nonexistent")

        assert "404" in str(exc_info.value)
        # Статусная ошибка конвертируется в APIClientError внутри _request → tenacity не ретраит
        assert mock_session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_request_5xx_raises_immediately(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """5xx код → APIClientError без ретраев.

        v2: ``raise_for_status`` → ``ClientResponseError`` → ``APIClientError``
        внутри ``_request``; tenacity ретраит только network-ошибки
        (``aiohttp.ClientError``/``TimeoutError``), а не статусные — см.
        ``test_request_timeout_retry``.
        """
        mock_session.request.return_value = _mock_response(
            status=503,
            error=_client_response_error(503, "Service Unavailable"),
        )

        with pytest.raises(APIClientError) as exc_info:
            await api_client.get("/api/backups/test")

        assert "503" in str(exc_info.value)
        assert mock_session.request.call_count == 1

    @pytest.mark.asyncio
    async def test_request_timeout_retry(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """TimeoutError → 3 попытки (network-ретрай), затем APIClientError."""
        mock_session.request.side_effect = TimeoutError("Connection timeout")

        with pytest.raises(APIClientError) as exc_info:
            await api_client.get("/api/backups/test")

        assert "timeout" in str(exc_info.value).lower()
        # MAX_RETRIES = 3 (stop_after_attempt), backoff exponential min=1s
        assert mock_session.request.call_count == 3

    @pytest.mark.asyncio
    async def test_backup_create_success(
        self, api_client: BackupAPIClient, mock_session: AsyncMock, backup_response_success: dict[str, Any]
    ) -> None:
        """Создание бэкапа возвращает BackupResponse (dict)."""
        mock_session.request.return_value = _mock_response(json_data=backup_response_success)

        result = await api_client.create_backup("test-service")

        assert isinstance(result, BackupResponse)
        assert result["snapshot_id"] == "k123456789"
        assert result["status"] == "success"
        assert not result["dry_run"]

        # v2: dry_run убран из клиента — тело запроса пустое
        mock_session.request.assert_called_once_with(
            method="POST",
            url=f"{BASE_URL}/api/backups/test-service/backup",
            json=None,
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_backup_create_dry_run_response_passthrough(
        self, api_client: BackupAPIClient, mock_session: AsyncMock, backup_response_dry_run: dict[str, Any]
    ) -> None:
        """Серверный dry_run-статус проходит сквозь клиент как passthrough.

        v2: ``create_backup`` не принимает ``dry_run``; если сервер ответил
        статусом ``dry_run`` — клиент отдаёт ответ как есть, тело запроса
        пустое.
        """
        mock_session.request.return_value = _mock_response(json_data=backup_response_dry_run)

        result = await api_client.create_backup("test-service")

        assert isinstance(result, BackupResponse)
        assert result["snapshot_id"] is None
        assert result["status"] == "dry_run"
        assert result["dry_run"]

        mock_session.request.assert_called_once_with(
            method="POST",
            url=f"{BASE_URL}/api/backups/test-service/backup",
            json=None,
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_backup_create_disabled(
        self, api_client: BackupAPIClient, mock_session: AsyncMock, backup_response_disabled: dict[str, Any]
    ) -> None:
        """Создание бэкапа, когда бэкап отключён."""
        mock_session.request.return_value = _mock_response(json_data=backup_response_disabled)

        result = await api_client.create_backup("test-service")

        assert isinstance(result, BackupResponse)
        assert result["snapshot_id"] is None
        assert result["status"] == "disabled"
        assert not result["dry_run"]

    @pytest.mark.asyncio
    async def test_list_backups_success(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Получение списка снапшотов."""
        mock_session.request.return_value = _mock_response(
            json_data=[
                {"snapshot_id": "k123456789", "created_at": "2024-01-01T12:00:00Z", "size_bytes": 1024 * 1024},
                {"snapshot_id": "k987654321", "created_at": "2024-01-02T12:00:00Z", "size_bytes": 2048 * 1024},
            ]
        )

        result = await api_client.list_backups("test-service")

        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["snapshot_id"] == "k123456789"
        assert result[1]["snapshot_id"] == "k987654321"

        mock_session.request.assert_called_once_with(
            method="GET",
            url=f"{BASE_URL}/api/backups/test-service",
            json=None,
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_list_backups_empty(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Получение пустого списка снапшотов."""
        mock_session.request.return_value = _mock_response(json_data=[])

        result = await api_client.list_backups("test-service")

        assert isinstance(result, list)
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_list_backups_non_list_returns_empty(
        self, api_client: BackupAPIClient, mock_session: AsyncMock
    ) -> None:
        """Не-список (dict-обёртка) → ``[]`` (защита v2)."""
        mock_session.request.return_value = _mock_response(json_data={"items": []})

        result = await api_client.list_backups("test-service")

        assert result == []

    @pytest.mark.asyncio
    async def test_restore_backup_with_force(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Восстановление снапшота с force=true."""
        mock_session.request.return_value = _mock_response(
            json_data={"success": True, "message": "Restoration started"}
        )

        result = await api_client.restore_backup("test-service", "k123456789", force=True)

        assert result == {"success": True, "message": "Restoration started"}

        mock_session.request.assert_called_once_with(
            method="POST",
            url=f"{BASE_URL}/api/backups/test-service/restore/k123456789",
            json={"force": True},
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_delete_backup_success(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Удаление снапшота."""
        mock_session.request.return_value = _mock_response(json_data={"success": True, "message": "Snapshot deleted"})

        result = await api_client.delete_backup("k123456789")

        assert result == {"success": True, "message": "Snapshot deleted"}

        mock_session.request.assert_called_once_with(
            method="DELETE",
            url=f"{BASE_URL}/api/backups/snapshot/k123456789",
            json=None,
            params=None,
            ssl=None,
        )

    @pytest.mark.asyncio
    async def test_delete_backup_204_no_content(self, api_client: BackupAPIClient, mock_session: AsyncMock) -> None:
        """Удаление снапшота с 204 No Content.

        v2: special-case 204 убран — не-JSON ответ (без Content-Type) даёт
        ``{"text": ""}``.
        """
        mock_session.request.return_value = _mock_response(status=204, content_type=None, text="")

        result = await api_client.delete_backup("k123456789")

        assert result == {"text": ""}
