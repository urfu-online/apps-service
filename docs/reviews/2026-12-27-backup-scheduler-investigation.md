# Investigation: планировщик бэкапов Master (X9) — 2026-12-27

**Ветка:** `platform-cli-v2`
**Контекст:** проверка гипотезы X9 из сводного отчёта (`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`) о `app/core/events.py:104-191`.
**Код не изменялся.**

## Краткий вывод

Гипотеза X9 **подтверждена**: `get_due_backup_services()` содержит логический дефект, из-за которого **любой сервис с `backup.enabled=true` считается due на каждом тике планировщика (~60 с), независимо от cron-расписания**.

Дополнительно подтверждены: дефекты backoff/обработки ошибок, нерабочий fallback в `main.py`, расхождение FS-манифеста и SQL в scheduled path, неработоспособность существующих тестов планировщика.

## Подтверждённые баги

### B1. Due-предикат всегда истинен — бэкап всех включённых сервисов каждую минуту (P0/High)

**Где:** `app/core/events.py:164,176-187`.

```python
now = datetime.now(timezone.utc)                    # L164
...
cron = croniter(schedule, now)                      # L179
next_run = cron.get_next(datetime)                  # L180
window = 60
if (now - next_run).total_seconds() <= window and (last_run is None or last_run < next_run):  # L185
    due_services.append(...)
    get_due_backup_services._last_run[service_name] = now   # L187
```

**Причина:**
- `croniter(schedule, now).get_next(datetime)` возвращает следующее срабатывание строго в будущем, поэтому `next_run > now`, `(now - next_run).total_seconds()` всегда отрицательное и `<= 60` всегда истинно для любого валидного cron.
- `last_run < next_run` тоже почти всегда истинно: `last_run` — `now` предыдущего тика, а `next_run` пересчитывается от нового `now` и снова в будущем. Дедупликации нет.
- Воспроизведено на `0 2 * * *` и `0 0 1 1 *`: сервисы возвращаются due на каждом вызове.

**Влияние:** планировщик запускает `run_backup()` + `enforce_retention()` + уведомление каждые ~60 с для каждого включённого сервиса вместо cron.

**Ловушка наивной замены:** `croniter.get_prev()` в момент точного срабатывания возвращает предыдущее срабатывание (`0 2 * * *` в `02:00:00.000` → `2026-12-26 02:00`; в `02:00:00.500` → `2026-12-27 02:00`). Слепая замена `get_next` → `get_prev` с окном 60с может пропустить тик на границе.

### B2. `_last_run` — глобальное in-memory состояние с неверной семантикой (High)

**Где:** `app/core/events.py:167-169,176,187`.

- Хранится в атрибуте функции; теряется при рестарте; локально для процесса/воркера; не очищается при удалении/переименовании сервиса; не учитывает изменение `schedule`.
- Обновляется **до** выполнения `run_backup`/`enforce_retention`: неуспешный запуск считается выполненным; при падении/отмене после расчёта due запуск теряется.

### B3. Сломанный backoff и обработка ошибок планировщика (Medium/High)

**Где:** `app/core/events.py:115-150`.

- `error_backoff` сбрасывается в `0` сразу после одного сна в начале цикла; эскалация `min(error_backoff + 60, 300)` не работает — всегда 60с.
- Outer-исключение: sleep в `except`, затем ещё один sleep вверху следующей итерации (двойная задержка без накопления).
- `enforce_retention` в том же `try`, что `run_backup`: падение retention маркирует успешный бэкап как failed и повышает backoff.
- `notifier.send` в `except` не защищён: ошибка нотификатора вылетает в outer `except`, обрывая цикл по остальным сервисам.
- Due-сервисы обрабатываются последовательно — долгий бэкап/retention блокирует остальные и следующий тик.
- Отмена задачи во время retention/restore/delete не убивает дочерний процесс (нет timeout/kill).

### B4. Fallback в `main.py` вызывает несуществующий метод (High для запуска)

**Где:** `app/main.py:92-103,477-500`; сравнение с `backup_manager.py:415`.

- В `startup_tasks` создаётся `KopiaBackupManager` и присваивается в `app.state.backup` и `app.state.kopia_backup`.
- В `backup_schedule_loop` при ошибке `backup_scheduler` или `kopia_backup is None` вызывается `app.state.backup.schedule_loop(app.state.discovery.services)`, но у `KopiaBackupManager` нет `schedule_loop` (он есть только у legacy `BackupManager`, который больше не создаётся). При `None` — `AttributeError`.
- Legacy-fallback нерабочий и маскирует ошибку запуска.

### B5. Scheduled path смешивает FS-манифест и SQL, нарушая ADR-005 (P0 для Фазы 2)

**Где:** `events.py:124,171-176,130`; `kopia_backup_manager.py:77-85,176`; `discovery.py:394-439`; `main.py:129,467-473`.

- Планировщик читает `discovery.services` (`ServiceManifest`: `backup.enabled`, `.schedule`, `.retention_days`) и передаёт FS `retention_days` в `enforce_retention`.
- `run_backup()` ищет `Service` в SQL и проверяет `backup_config.enabled` из SQL; при отсутствии строки — `Service not found`.
- `BackupRecord.retention_days` пишется из SQL, а retention вызывается с FS-значением → рассинхрон.
- `sync_with_database()` не вызывается нигде и не синхронизирует `backup_config`/routing/health. На startup и в watchdog только `scan_all()` + Caddy; подписчиков на `service.config.*` нет.
- Fresh DB: scheduled backup падает с `ValueError: Service ... not found`.
- Existing DB с устаревшей строкой: schedule/enabled из FS, проверка enabled/запись retention из SQL → возможны отказы и расхождение retention.

### B6. Интеграция scheduler ↔ persistence/locks (X6, X5, X7)

**Где:** `main.py:92-103`; `events.py:125-131`; `kopia_backup_manager.py:227-233`.

- Один `AsyncSession` создаётся в startup и используется API/UI и планировщиком без сериализации.
- Нет lock/очереди между ручными и scheduled операциями.
- Нет аудита с principal `scheduler`.
- Нет typed outcomes: `RuntimeError`/`ValueError` ловятся одним `except Exception`.

### B7. Тесты планировщика сломаны и не покрывают логику (High для качества)

**Где:** `tests/unit/test_backup_scheduler.py`; `tests/unit/test_backup_config.py`.

Воспроизведённый прогон: `test_backup_scheduler.py` — **6 failed**; вместе с `test_backup_config.py` — **8 failed, 10 passed**.

Причины:
1. Тесты создают SQLAlchemy `Service(backup_config=BackupConfig(..., storage_type="kopia"))`, но `BackupConfig.validate_storage_type` разрешает только `filesystem`/`s3` → `ValidationError`; production-планировщик работает с `ServiceManifest` (`.backup`).
2. Патчат `croniter.croniter`, но `events.py` сделал `from croniter import croniter` → patch не действует; mock возвращает float timestamp, а код делает `now - next_run` (datetime).
3. Патчат глобальный `asyncio.sleep`, перехватывая sleep самого теста; планировщик не успевает выполниться.
4. Общее глобальное `_last_run` не сбрасывается между тестами.
5. Устаревшие ожидания `BackupConfig` (мягкое отключение без env, `extra="ignore"`).
6. Покрытие `events.py` ~29%; строки планировщика не выполняются.

## Опровергнутые / неподтверждённые гипотезы

1. **Naive/aware datetime → TypeError** — опровергнуто: croniter возвращает aware UTC при aware `now`.
2. **Невалидный cron доходит до рантайма** — частично опровергнуто: `BackupConfig.validate_cron` валидирует cron; но `except Exception` в `get_due_backup_services` слишком широкий и маскирует внутренние ошибки как «Invalid cron schedule».
3. **`_last_run` предотвращает повторный запуск** — опровергнуто: из-за B1 условие всегда истинно.
4. **Достаточно вызвать существующий `sync_with_database()`** — опровергнуто: не синхронизирует `BackupConfig`/routing/health, синхронная SQLAlchemy внутри async; нужен `ServiceConfigCatalog.sync()`.
5. **Legacy `backup_manager.schedule_loop` как fallback** — опровергнуто: в `app.state.backup` лежит `KopiaBackupManager` без `schedule_loop`; legacy `BackupManager` не создаётся.
6. **Проблема только в `get_due_backup_services`** — опровергнуто: есть B3–B6.

## Чего не хватает в тестах

- Детерминированного времени (инжектируемый clock/UTC-now); текущие тесты зависят от реального времени.
- Матрицы due-логики: `0 2 * * *` в 14:00 → не due; ровно `02:00:00.000`, `02:00:30`, `02:01:01`; повторный тик → нет дубля; смена расписания/`enabled=false`/удаление; UTC-таймзона; рестарт/пропущенные тики/долгий бэкап.
- Тестов работы с `ServiceManifest`/`ServiceConfigCatalog`, а не SQLAlchemy `Service`.
- Интеграции `backup_scheduler` с мок-`BackupOperations`: создание+retention один раз, lock timeout → skip, ошибка одного сервиса не блокирует остальные, ошибка notifier изолирована, ошибка retention не маскирует успех create.
- Тестов backoff: последовательность sleep, отсутствие двойного sleep.
- Теста запуска `backup_schedule_loop`/startup без несуществующего fallback, корректной отмены.
- Fresh/existing DB scheduled path через facade/gateway, проверка непустого снапшота и `BackupRecord.retention_days` из манифеста.

## Требования к задачам remediation-плана

### Разработчику

1. **Переписать вычисление due на детерминированную функцию/класс** (`ScheduledBackupRunner`/`due_at`):
   - принимать `now` (tz-aware UTC) и состояние последнего обработанного/успешного запуска явно;
   - проверять попадание cron-срабатывания в интервал `(last_processed, now]` (например, `croniter(schedule, base).get_next(datetime) <= now`) с обработкой точной границы;
   - не использовать `get_next` от `now` и `(now - next_run) <= 60`; убрать хрупкое окно;
   - зафиксировать политику пропущенных тиков/рестарта (catch-up одного или не догонять) в коде/докстринге/тесте;
   - закрепить и задокументировать таймзону cron (UTC) в `docs/user-guide/backup.md`.
2. **Состояние расписания:**
   - убрать `_last_run` как атрибут функции; хранить в объекте планировщика/`BackupOperations` с ключом сервиса и fingerprint расписания; очищать при удалении/смене `enabled/schedule`;
   - определить персистентность: persisted last scheduled/attempted/success или вычисление по `BackupRecord`; зафиксировать поведение при рестарте/нескольких процессах;
   - не отмечать выполненным до фактического успеха/обработки; определить retry-политику.
3. **Перевести scheduled path на ADR-005/ADR-006:**
   - конфигурация только через `ServiceConfigCatalog` после startup sync/backfill и rescan/watch;
   - операции только через `BackupOperations` с `principal="scheduler"`/audit, timeout, typed `KopiaOutcome`; не вызывать `KopiaBackupManager` напрямую;
   - `retention_days` из catalog для записи и `apply_retention`; `kopia_policy` не читать;
   - lock-политика `acquire(key, timeout_s=0)`; `operation_in_progress` → skip с логом/аудитом;
   - раздельно обрабатывать backup и retention: провал retention не маскирует успех снапшота; типизированные ошибки без секретов.
4. **Исправить планировщик и запуск:**
   - исправить backoff (без двойного sleep, корректный рост/сброс или простая явная политика); изолировать notifier; ошибка одного сервиса не обрывает цикл;
   - убрать/починить нерабочий fallback `app.state.backup.schedule_loop`; запускать scheduler после `scan_all()` + sync; при отсутствии Kopia-конфигурации логировать и не падать; корректная отмена с kill дочерних процессов;
   - не держать один `AsyncSession` для планировщика и API/UI без сериализации/lock; сессия на операцию или lock из `BackupOperations`.

### Обязательные тесты/acceptance gates Фазы 2

1. Починить/переписать `test_backup_scheduler.py`: `ServiceManifest`/каталог, без патча глобального `asyncio.sleep` и bound-import `croniter`, реальный `croniter` с фиксированным UTC, сброс состояния между тестами, env-независимость.
2. Unit-матрица due: daily не due в 14:00, due в 02:00:00.000/02:00:30, не due повторно, следующий день; every-minute ровно раз в минуту; смена расписания/enabled/удаление/невалидный cron; рестарт/пропущенный тик; UTC/граница `get_prev`.
3. Scheduler-цикл с моками `BackupOperations`/`ServiceConfigCatalog`: create+retention ровно один раз; lock timeout → skip; ошибка создания одного не мешает следующему; retention не маскирует успех; notifier изолирован; отсутствие fallback `schedule_loop`; startup/отмена.
4. FS↔SQL / fresh/existing DB: fresh DB после startup sync/backfill создаёт `BackupRecord`, непустой снапшот (contract-тест с фейковым `kopia`), `retention_days` из манифеста; existing DB — FS побеждает; удалённый сервис не планируется; scheduled path в staging acceptance ADR-006 §8.
5. Привести в порядок `test_backup_config.py`: обновить 2 устаревших теста или классифицировать в baseline.

## Exit criteria

- [x] Корневая причина найдена (due всегда true; `_last_run`; fallback `main.py`; FS↔SQL split).
- [x] Гипотеза проверена runtime-репродукциями и тестами.
- [x] Альтернативные причины исключены.
- [x] Рекомендация выдана.
- [ ] Вне роли investigator: реализация исправлений developer; продуктовое/архитектурное решение по персистентности `last_run` и catch-up; staging с живой Kopia.
