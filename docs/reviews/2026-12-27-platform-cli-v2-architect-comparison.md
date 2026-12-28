# Сравнение двух независимых архитектурных разборов — 2026-12-27

**Разбор A (первый):** [`2026-12-27-platform-cli-v2-architect-review.md`](2026-12-27-platform-cli-v2-architect-review.md)
**Разбор B (parallel, DeepSeek V4.1 Flash 1214 #max):** [`2026-12-27-platform-cli-v2-architect-review-parallel-deepseek.md`](2026-12-27-platform-cli-v2-architect-review-parallel-deepseek.md)
**Условие:** B не открывал A; оба опирались на review и tech-lead assessment + код.

---

## 1. Итог сравнения

**Ядро выводов совпадает полностью:**

- оба поддерживают **REQUEST CHANGES**;
- оба выделяют одни и те же системные корни: auth/UI как вторая точка входа, отсутствие источника истины service/backup-конфига, отсутствие Kopia-порта, composition root без владения конфигом/выводом, нетипизированные контракты деградации источников, дублирование routing-схемы Master/CLI, deadline вне контракта;
- оба требуют ADR-решений до кода, staging E2E, contract-теста manager↔script и переноса master/Caddy CI-гейта в начало работ;
- оба предлагают одинаковые ключевые решения: FS-манифест как источник декларативного конфига + SQL-проекция с backfill, `KopiaConnection`/KopiaGateway, единый `AppConfig` во все адаптеры, `SourceOutcome`/типизированная деградация, `ExecutionContext` с бюджетом, обновление spec/ADR по routing и v1 exit-кодам.

**Расхождения — не в вердикте, а в глубине и объёме:**

| Аспект | Разбор A | Разбор B (parallel) |
|---|---|---|
| Структура | 6 системных причин (A–F) + deadline, компактно | 7 разделов, подробнее по файлам и строкам, audit-style |
| Причины | Конфигурация+visibility объединены в одну причину A | Разделяет «источник истины service/backup» (§1.2) и «routing/visibility/manifest schema» (§1.6) |
| Безопасность | H2 — граница/модуль + решение; отмечает отсутствие threat model | Добавляет trust boundary UI-событий, `app.state` как обход фасада, необходимость principal/audit, хрупкость защиты internal через порядок директив Caddy |
| Kopia/backup | H3–H5, M1, M13 одним workstream + два пропущенных дефекта | То же + god-object, отсутствие таймаутов restore/delete/retention, lock/конкуренция UI/планировщика/API, неиспользуемый `KOPIA_SERVER_URL`, backfill существующего `master.db`, staged acceptance включает scheduled path |
| Routing/Caddy | H7 spec↔runtime, M2, M3, M7 | То же + владелец path-маршрута теряется при группировке по domain, защита internal зависит от порядка директив, общий нормативный набор правил Master↔CLI |
| CLI | H6, H8, H9, H10, M8, M9; ADR-003 объединяет CLI-контракты | То же + M9 разбивает на три разных корня, отмечает N+1/частичность `last_backups`, lru_cache и legacy-печать в JSON-канале, `SERVICES_ROOT` должен уйти в AppConfig |
| План | 4 поправки: M2 с H1, CI-гейт в начало, M13 в Фазу 0, bounded vs redesign | Соглашается с направлением, добавляет: H5 координировать с auth-контрактом и Kopia, H7/M3 после spec/ADR, H8–H10 одним пакетом, staging harness с владельцем |
| ADR | Три ADR: auth, source of truth/Kopia, CLI contracts | Три блокирующих решения, но перечисляет 6 ADR/контрактных решений (отдельно Kopia boundary и manifest/routing contract); плюс v1 exit-коды как параллельное продуктовое решение |
| Минимальный фикс vs редизайн | Есть явные примеры по H2/H3 | Есть таблица по всем Findings, включая H1, CLI H6–H10, с границей редизайна |

## 2. Что добавил разбор B (чего нет или слабее в A)

1. **Владение path-маршрутами и хрупкость Caddy-порядка:** `path_routes_by_domain` теряет сервис-владельца/visibility; защита internal зависит от порядка `handle`/`respond`.
2. **Таймауты и отмена** для restore/delete/retention; `wait_for` есть только у `run_backup`.
3. **Конкурентность/блокировки** backup-операций между UI, планировщиком и API; нужен lock/очередь на сервис.
4. **Principal/audit** привилегированных операций — H2 закрывает доступ, но не фиксирует, кто что сделал.
5. **Backfill существующего `master.db`** при переходе к FS-источнику истины (SQLite без миграций).
6. **Планировщик** (`app/core/events.py`) в acceptance; подозрение на логику `get_due_backup_services` — гипотеза для investigator.
7. **N+1 и частичность Master API** в `last_backups` — влияет на H8/H10.
8. **Модель provenance/причины:** failure kind у `HealthResult`, origin у `CaddyRoute`, reason у `ServiceStatusRow`, отдельный источник истории, сохраняемый issue code, решение по env-placeholder URL.
9. **Декомпозиция M9** на три независимых корня и вынос продуктового решения по v1 exit-кодам из блокирующей архитектуры.
10. **`SERVICES_ROOT` — в AppConfig**, адаптеры не должны читать env; `KOPIA_SERVER_URL` не используется.

## 3. Что сильнее в разборе A

1. **Компактность и пригодность для действий:** 6 причин + 3 ADR + 4 поправки читаются быстрее, чем длинный audit-отчёт B.
2. **Явная формулировка bounded vs redesign** с примерами для H2/H3; B даёт более полную таблицу, но A яснее фиксирует главный риск scope creep.
3. **Чёткая привязка M2 к H1** и M13 к H4 как одно решение — в B это тоже есть, но разнесено по разделам.
4. **Три ADR названы сразу** (auth, source of truth/Kopia, CLI contracts); B перечисляет 6 ADR/контрактных решений, затем оставляет три блокирующих — структура менее однозначна.

## 4. Рекомендация по слиянию

За основу взять структуру A (короче и однозначнее для планирования), дополнить её из B:

- в P0-security добавить threat boundary UI-events, principal/audit, хрупкость Caddy-порядка и владельца path-маршрута;
- в P0-backup добавить таймауты, lock/очередь, backfill `master.db`, scheduled path и staging harness;
- в P1 CLI добавить договорённость «единый нормативный routing-контракт», N+1/частичность Master API, декомпозицию M9 и перенос `SERVICES_ROOT` в AppConfig;
- в Фазу 0 добавить продуктовое решение по v1 exit-кодам (параллельно) и investigator-проверку планировщика;
- сохранить единый список из трёх блокирующих ADR, а остальные пункты B оформить как контрактные уточнения внутри них.

**Вывод:** два независимых разбора конвергируют по вердикту, корневым причинам и ключевым решениям; расхождения — в полноте и операционных деталях. Это повышает уверенность в отчёте ревьюера и плане remediation; разбор B стоит использовать как чек-лист рисков, а разбор A — как каркас плана.
