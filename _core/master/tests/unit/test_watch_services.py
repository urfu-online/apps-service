"""watch_services_changes: watch_filter только для конфигов сервисов.

Регрессия приёмки стенда yoga (п.6): ``awatch(settings.SERVICES_PATH)`` без
фильтра — support пишет data/logs под /services, watchfiles спамит INFO
``N change detected`` каждые ~100 мс и дёргает полный rescan-цикл.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import watchfiles
from watchfiles import Change

import app.main as main_module


@pytest.fixture(autouse=True)
def _restore_watchfiles_loggers():
    """Тесты меняют уровни логгеров watchfiles — восстанавливаем исходные."""
    loggers = [logging.getLogger(name) for name in ("watchfiles", "watchfiles.main")]
    saved = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, saved):
        logger.setLevel(level)


class TestServiceConfigWatchFilter:
    def test_config_files_pass(self):
        watch_filter = main_module._make_service_config_watch_filter()
        for path in (
            "/services/public/support/service.yml",
            "/services/public/support/service.local.yml",
            "/services/public/support/docker-compose.yml",
            "/services/internal/demo/service.yml",
        ):
            assert watch_filter(Change.modified, path) is True, path

    def test_config_files_pass_for_any_change_type(self):
        watch_filter = main_module._make_service_config_watch_filter()
        path = "/services/public/support/service.yml"
        assert watch_filter(Change.added, path) is True
        assert watch_filter(Change.deleted, path) is True

    def test_data_and_logs_do_not_pass(self):
        watch_filter = main_module._make_service_config_watch_filter()
        for path in (
            "/services/public/support/data/logs/x.log",
            "/services/public/support/data/foo",
            "/services/public/support/data/logs/app.log",
        ):
            assert watch_filter(Change.modified, path) is False, path

    def test_other_files_do_not_pass(self):
        watch_filter = main_module._make_service_config_watch_filter()
        for path in (
            "/services/public/support/README.md",
            "/services/public/support/myservice.yml",
            "/services/public/support/service.yml.bak",
            "/services/public/support/.env",
        ):
            assert watch_filter(Change.modified, path) is False, path


class TestSilenceWatchfilesLoggers:
    def test_watchfiles_loggers_at_warning(self):
        main_module._silence_watchfiles_loggers()
        assert logging.getLogger("watchfiles").level == logging.WARNING
        assert logging.getLogger("watchfiles.main").level == logging.WARNING
        assert logging.getLogger("watchfiles.main").getEffectiveLevel() == logging.WARNING


class TestWatchServicesChanges:
    async def test_passes_watch_filter_and_reacts_only_to_config(
        self, monkeypatch
    ):
        captured = {}

        async def fake_awatch(*paths, watch_filter=None, **kwargs):
            captured["paths"] = paths
            captured["watch_filter"] = watch_filter
            # Сервис пишет логи — не должно будить scan/regenerate/notify.
            yield {(Change.modified, "/services/public/support/data/logs/x.log")}
            yield {(Change.modified, "/services/public/support/service.yml")}

        monkeypatch.setattr(watchfiles, "awatch", fake_awatch)
        monkeypatch.setattr(main_module.settings, "SERVICES_PATH", "/services")

        services = {"demo": SimpleNamespace(name="demo")}
        discovery = SimpleNamespace(services=services, scan_all=AsyncMock())
        caddy = SimpleNamespace(regenerate_all=AsyncMock())
        notifier = SimpleNamespace(send=AsyncMock())
        fake_app = SimpleNamespace(
            state=SimpleNamespace(
                discovery=discovery,
                caddy=caddy,
                telegram_notifier=notifier,
            )
        )

        await main_module.watch_services_changes(fake_app)

        # watch_filter передан awatch и работает как предикат конфигов.
        assert captured["paths"] == ("/services",)
        watch_filter = captured["watch_filter"]
        assert callable(watch_filter)
        assert watch_filter(Change.modified, "/services/public/support/service.yml") is True
        assert watch_filter(Change.modified, "/services/public/support/data/foo") is False

        # Только релевантное событие: scan_all → regenerate_all → notify, один раз.
        discovery.scan_all.assert_awaited_once()
        caddy.regenerate_all.assert_awaited_once_with(services)
        notifier.send.assert_awaited_once()

        # Спам watchfiles приглушён при старте цикла.
        assert logging.getLogger("watchfiles").getEffectiveLevel() == logging.WARNING
        assert (
            logging.getLogger("watchfiles.main").getEffectiveLevel() == logging.WARNING
        )

    async def test_no_scan_for_irrelevant_changes_only(self, monkeypatch):
        async def fake_awatch(*paths, watch_filter=None, **kwargs):
            yield {(Change.modified, "/services/public/support/data/logs/x.log")}
            yield {(Change.modified, "/services/public/support/data/foo")}

        monkeypatch.setattr(watchfiles, "awatch", fake_awatch)
        monkeypatch.setattr(main_module.settings, "SERVICES_PATH", "/services")

        discovery = SimpleNamespace(services={}, scan_all=AsyncMock())
        caddy = SimpleNamespace(regenerate_all=AsyncMock())
        notifier = SimpleNamespace(send=AsyncMock())
        fake_app = SimpleNamespace(
            state=SimpleNamespace(
                discovery=discovery,
                caddy=caddy,
                telegram_notifier=notifier,
            )
        )

        await main_module.watch_services_changes(fake_app)

        discovery.scan_all.assert_not_awaited()
        caddy.regenerate_all.assert_not_awaited()
        notifier.send.assert_not_awaited()
