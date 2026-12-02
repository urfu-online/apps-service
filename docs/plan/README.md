# План работ

| GitHub | Задача | Приоритет | Статус | Детали |
|--------|--------|-----------|--------|--------|
| [#13](https://github.com/urfu-online/apps-service/issues/13) | Баги: `AttributeError` в deployments.py и docker_manager.py | 🔴 Критично | ⬜ | [→](1-deploy-bugs.md) |
| [#14](https://github.com/urfu-online/apps-service/issues/14) | pull/build результаты не проверяются | 🔴 Критично | ⬜ | [→](1-deploy-bugs.md) |
| [#15](https://github.com/urfu-online/apps-service/issues/15) | Мёртвые зависимости: aiodocker, python-multipart | 🟡 Низкий | ⬜ | [→](2-dead-deps.md) |
| [#16](https://github.com/urfu-online/apps-service/issues/16) | Login endpoint в API | 🔴 Критично | ⬜ | [→](3-login-endpoint.md) |
| [#17](https://github.com/urfu-online/apps-service/issues/17) | LogManager — заглушка | 🟠 Средний | ⬜ | [→](4-log-manager.md) |
| [#18](https://github.com/urfu-online/apps-service/issues/18) | Restic upload — скрипты отсутствуют | 🟠 Средний | ⬜ | [→](5-restic-upload.md) |
| [#19](https://github.com/urfu-online/apps-service/issues/19) | UI: детальная страница сервиса | 🟡 Низкий | ⬜ | [→](6-service-detail-page.md) |
| [#20](https://github.com/urfu-online/apps-service/issues/20) | UI: backup restore/delete — заглушки | 🟡 Низкий | ⬜ | [→](7-backup-restore-ui.md) |
| [#21](https://github.com/urfu-online/apps-service/issues/21) | Миграции БД (Alembic) | 🟠 Средний | ⬜ | [→](9-alembic-migrations.md) |
| [#22](https://github.com/urfu-online/apps-service/issues/22) | Monitoring stack — Loki/Prometheus/Grafana | ⚪ Отложить | ⬜ | [→](10-monitoring-stack.md) |
| [#31](https://github.com/urfu-online/apps-service/issues/31) | **Caddy integration** — аудит, тестирование, документация, валидация | 🔴 Критично | ⬜ | [→](11-caddy-integration-audit.md) |
| ↳ [#25](https://github.com/urfu-online/apps-service/issues/25) | ↳ 11a: Аудит кода Caddy integration | 🔴 Критично | ⬜ | |
| ↳ [#26](https://github.com/urfu-online/apps-service/issues/26) | ↳ 11b: Аудит реальных сервисов | 🟠 Средний | ⬜ | |
| ↳ [#27](https://github.com/urfu-online/apps-service/issues/27) | ↳ 11c: Тестирование сценариев | 🔴 Критично | ⬜ | |
| ↳ [#28](https://github.com/urfu-online/apps-service/issues/28) | ↳ 11d: Валидация конфигурации | 🟠 Средний | ⬜ | |
| ↳ [#29](https://github.com/urfu-online/apps-service/issues/29) | ↳ 11e: Обновить документацию | 🟡 Низкий | ⬜ | |
| ↳ [#30](https://github.com/urfu-online/apps-service/issues/30) | ↳ 11f: Ограничить legacy-режим | 🟠 Средний | ⬜ | |
| [#37](https://github.com/urfu-online/apps-service/issues/37) | **Auto-subdomain** — автоматические домены + SSL | 🔴 Критично | ⬜ | [→](12-auto-subdomain.md) |
| [#46](https://github.com/urfu-online/apps-service/issues/46) | Добавить точные описания команд на примере platform deploy | 🟡 Низкий | ⬜ | |
| [#47](https://github.com/urfu-online/apps-service/issues/47) | Автоматическая валидация конфигурации и интеграции сервисов (platform validate) | 🟡 Низкий | ⬜ | |
| [#48](https://github.com/urfu-online/apps-service/issues/48) | add service name index or alias | 🟡 Низкий | ⬜ | |
| [#49](https://github.com/urfu-online/apps-service/issues/49) | platform list TUI fixes and improvements | 🟡 Низкий | ⬜ | |
| [#50](https://github.com/urfu-online/apps-service/issues/50) | Привести к общему виду роутинг в service.yml. auto_subdomain: true -> type: auto_subdomain | 🟠 Средний | ⬜ | |
| — | Path-роутинг (`type: path`) для мостов /bridges/* | 🟠 Средний | 🟡 T1–T6 ✅, T7 (роулл аут на сервер) ⬜ | [→](13-path-routing.md) |
