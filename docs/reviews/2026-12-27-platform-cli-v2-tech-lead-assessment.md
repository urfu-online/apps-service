# Tech Lead assessment отчёта ревьюера — 2026-12-27

**Проверяемый отчёт:** [`2026-12-27-platform-cli-v2-review.md`](2026-12-27-platform-cli-v2-review.md)
**Ветка:** `platform-cli-v2` (`878a676`)
**Вердикт:** **REQUEST CHANGES принимаю**

---

## Оценка

Отчёт ревьюера обоснован: Findings сформулированы проверяемо, указаны `file:line`, origin и ограничения проверки; есть сравнение master-тестов с baseline `main` (25 падений идентичны) и честная пометка, где проверка статическая/dry-run.

По выборочной сверке с кодом подтверждаются:

- **H1, H2, H4, H5, H6, H7, H9, H10** — код соответствует описанию.
- **H3** — подтверждаются все три причины: `sync_with_database()` не вызывается и не синхронизирует `backup_config`; restore не передаёт `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD`; delete запускает локальный `kopia` без repo config.
- **M1–M6, M8–M13** — ключевые утверждения подтверждаются по коду; M7 проверен частично, но выглядит достоверно.
- Retention `--prune --keep-within` действительно падает на `kopia_policy.sh` с `Unknown option`.

### Где я бы уточнил отчёт

1. **H2:** отсутствие auth на NiceGUI — pre-existing; ветка делает его опасным, потому что in-process вызовы обходят защищённый API. Формулировка «вызовы без предварительного GET» не доказана отдельным exploit’ом — это требование к hardening, а не подтверждённый сценарий. Как блокер H2 всё равно верен.
2. **H5:** «browser-supplied `backup_data`» корректно для NiceGUI-таблицы (`e.args` приходит с клиента), но та же ошибка поиска snapshot отдельно от `service_name` уже есть в API-маршруте. Исправлять нужно в `KopiaBackupManager`, а не только в UI.
3. **H7:** в Приложении B спеки `auto_subdomain` описан как bool-поле записи, а не как `type`; при этом Master и реальные манифесты используют оба формата. Это не только баг парсера, но и расхождение spec ↔ runtime; нужно явное решение обновить модель/спеку, а не просто добавить enum-значение.
4. **Калибровка severity:** H1, H2, H5, H3/H4 — безусловные блокеры. H8 (часть про Caddy), H9, H10 ближе к P1/Medium; Caddy-отсутствие `conf.d` может быть легальным «пустым» состоянием, важно различать `empty` и `unavailable`. M1 назван «блокером working export», но помечен Medium — стоит либо поднять до High, либо убрать слово «блокер» из формулировки. M11/M12 — CI-hardening, не повод блокировать merge сами по себе.
5. **Отчёт не объединяет дублирующиеся причины:** H3, H4, H5, M1, M13 — один узел «Kopia/backup subsystem». Патчить их по отдельности рискованно; лучше один workstream с единым источником конфигурации и единым Kopia-подключением.

### Что ревьюер пропустил и стоит добавить к Findings

Это усиливает H3/H4, а не меняет вердикт:

- **`_copy_service_files()` и `dry_run_backup()` в `kopia_backup_manager.py` хардкодят `/projects/apps-service-opus/services/...`**, хотя в compose services примонтированы в `/services`. В реальном `run_backup()` временная директория остаётся пустой → снапшот будет пустым даже после решения проблемы с БД. Это отдельный блокер «working backups».
- **`enforce_retention()` не передаёт `KOPIA_HOST` и `KOPIA_SERVER_PASSWORD`** — даже после добавления prune в скрипт retention упадёт раньше/во время выполнения.
- `dry_run_backup()` возвращает устаревшую команду с позиционными аргументами (`kopia_backup.sh service /tmp/dummy`), хотя реальный вызов идёт через `--source/--service` — Low, но вводит в заблуждение.

## Предлагаемые дальнейшие действия

Критический путь: `H1/H2/H5 → H3/H4/M1 → staging E2E → повторный review → merge`; CLI-контракт и CI-гейты можно вести параллельно.

### Фаза 0 — согласовать рамки

- Заморозить merge и T7/rollout до закрытия P0.
- Разбить исправления на три логических пакета, даже если оставлять одну ветку:
  1. **master: security + backup integrity** — H1, H2, H3, H4, H5, M1, M2, M13 + пропущенные пункты Kopia.
  2. **platform-cli: contract** — H6–H10, M3–M10.
  3. **CI/docs** — M11, M12, Low + отдельный gate для master/Caddy.
- Принять два решения до кода:
  - **M9 / v1 exit-коды:** сохраняем обратную совместимость v1 или явно утверждаем изменение контракта;
  - **H2 auth:** минимальный вариант (мастер не наружу + авторизация NiceGUI-страниц/событий) или полноценный вход.

### Фаза 1 — P0: безопасность и целостность данных

- **H1:** вычислять эффективную `visibility` из каталога **до** `ServiceManifest(**data)`; тесты на оба рассогласования YAML ↔ каталог, включая `internal + path`.
- **H2:** защитить все NiceGUI-страницы и каждый event callback; ограничить публикацию Master (`8001` не должен быть доступен снаружи напрямую). Негативные HTTP- и событийные тесты, проверка, что без сессии нельзя вызвать create/restore/delete/retention/export.
- **H5:** в `restore_snapshot` загружать authoritative `BackupRecord` по `snapshot_id`, брать `service_name` из записи либо требовать точное совпадение; UI передаёт только ID. Тест cross-service restore должен падать до фикса.

### Фаза 2 — P0: backups действительно работают end-to-end

- Выбрать единый source of truth для service/backup config: синхронизировать SQL `Service` + `BackupConfig` при startup/rescan либо убрать SQL-зависимость менеджера.
- Свести Kopia connection/config в один слой для `run_backup`, `restore_snapshot`, `delete_snapshot`, `enforce_retention`; исправить путь к файлам сервиса и окружение.
- Реализовать реальный prune по `retention_days` в скрипте либо заменить вызов менеджера на поддерживаемый эквивалент; M13 закрыть решением по `kopia_policy` (реализовать или deprecated + привести docs).
- M1: `tail=0` → `"all"` / не передавать `tail`; тест на непустой export.
- Обязательный staging-сценарий на fresh DB: **create → list → restore → delete → retention → export логов**, с проверкой непустого снапшота и реального удаления/восстановления. Контрактный тест manager ↔ bash-скрипт без подмены subprocess.

### Фаза 3 — P1: восстановить контракт platform-cli

- **H6:** один разрешённый `AppConfig`/root из composition root передаётся во все адаптеры; убрать независимый resolver.
- **H7:** поддержать актуальные и legacy `auto_subdomain`-формы; предварительно обновить spec/ADR под фактический контракт.
- **H8:** типизированные исходы источников `success / empty / partial / unavailable`; отсутствующий обязательный root → `config_not_found`/exit 3; ошибки Master backups не маскировать.
- **H9:** fallback только для transport/non-reachability ошибок, не для HTTP non-2xx.
- **H10:** deadline в начале `run`, проверка перед принятием каждого результата, передача остатка бюджета в HTTP/subprocess/probe, прекращение циклов.
- **M3–M6, M8:** полная cross-field валидация routing, независимая деградация stats, корректные scope/sections/summary, provenance Master, единый рендерер и учёт `UserPrefs`.

### Фаза 4 — P1: CI и воспроизводимость

- **Отдельный gate для `_core/master/**` и `_core/caddy/**`** — сейчас основной риск-путь вообще не покрыт CI; нужен явный baseline-политика для 25 известных падений.
- CLI: установка через `uv sync --locked`/`uv run --frozen`; strict audit non-editable requirements вместо ослабленного `--skip-editable`.
- Изоляция subprocess-тестов от `SERVICES_ROOT`, `HOME`, proxy; относительные пути к шаблонам; `RuntimeWarning` как ошибка; JSON-схема для `domain + path`.

### Фаза 5 — повторный review и rollout

- Проверить наличие regression-тестов на **каждый High** (negative tests обязательны).
- Прогнать CLI gates, master без новых падений относительно `main`, staging Kopia-сценарий, проверку Caddy для public/internal/port.
- Обновить устаревшие baseline в `AGENTS.md`/`tests/README.md` и только затем возвращаться к T7/rollout и PR.

Отчёт ревьюера можно брать за основу remediation-плана; добавить в него два пропущенных Kopia-дефекта и зафиксировать отдельные acceptance-критерии для H3/H4, чтобы «working UI/CLI» подтверждалось не зелёными моками, а staging-сценарием.
