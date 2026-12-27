# Ревью ветки `platform-cli-v2` — 2026-12-27

**Ветка:** `platform-cli-v2` (`878a676`, ahead 43 от `origin/platform-cli-v2`)
**Вердикт:** **REQUEST CHANGES**
**Статус:** исходный отчёт ревьюера, сохранён без изменений (только добавлена эта шапка)

---

# Вердикт: **REQUEST CHANGES**

**Critical не подтверждено.** Есть High-блокеры по безопасности, целостности restore и утвержденному контракту «working UI/CLI». Зелёные unit-сьюты эти сценарии не покрывают.

Три review на `Mistral 5 Flash#max` сведены; спорные кандидаты я перепроверил самостоятельно. Ниже — только подтверждённые Findings.

## High — блокирующие

### H1. Internal `path` проверяется до установки фактической visibility

**Где:** `_core/master/app/services/discovery.py:188`, `:311-313`; `_core/caddy/templates/domain.caddy.j2:9-20`.

`ServiceManifest` валидируется с YAML `visibility`, а затем `_load_service()` перезаписывает её значением каталога.

Воспроизведено:

- каталог `internal` + YAML `visibility: public` → manifest стал `internal`, но `domain + path` сохранился;
- каталог `public` + YAML `visibility: internal` → public-сервис ошибочно отклонён.

Для первого случая Caddy order позволяет `handle` перехватить запрос до `internal_only`.

**Origin:** introduced.  
**Fix:** устанавливать эффективную `visibility` **до** `ServiceManifest(**data)` и валидировать её; тесты на оба рассогласования.

---

### H2. Опасные UI-операции доступны без аутентификации и авторизации

**Где:** `_core/master/app/main.py:275-281`, `:516-548`; `_core/master/app/ui/backups_page.py:343-465`; `_core/master/app/ui/logs_page.py:171-188`; `_core/master/docker-compose.yml:10-11`.

На NiceGUI-страницах и их callbacks нет `get_current_user` или другой auth-проверки; из middleware установлен только CORS. При этом API тех же операций защищён, а Master публикуется как `8001:8000`.

Ветка добавляет к существующему UI create/restore/delete/retention/export логов через привилегированные `app.state.*`.

**Origin:** отсутствие auth — pre-existing; новые опасные операции — introduced.  
**Fix:** централизованно защищать страницы **и каждый Socket.IO/event callback**, включая вызовы без предварительного GET. Ограничить прямой доступ к 8001. Нужны негативные HTTP- и event-тесты. Browser/Socket.IO exploit я не проигрывал; вывод подтверждён code path.

---

### H3. Заявленные working create/restore/delete backups не работают end-to-end

**Новые call sites:** `_core/master/app/ui/backups_page.py:343-386`, `:424-426`, `:460`.

Подтверждены три независимые проблемы:

1. **Fresh DB:** startup выполняет `discovery.scan_all()` (`app/main.py:128-130`), но не синхронизирует SQL `Service` и `BackupConfig`. `KopiaBackupManager` ищет именно SQL-объекты (`:77-85`, `:268-276`, `:436-445`). В репозитории нет вызова `sync_with_database()`, и даже он не создаёт `backup_config`. Поэтому create/dry-run/restore могут завершиться `Service not found`, хотя сервис виден в discovery и UI.
2. **Restore:** manager передаёт только `KOPIA_REPOSITORY_PASSWORD` (`kopia_backup_manager.py:488-495`), не задавая `KOPIA_HOST` и `KOPIA_SERVER_PASSWORD`, в отличие от `run_backup()` (`:104-111`). Точный default-path скрипта воспроизведён: exit 1 на отсутствующем server password до создания target.
3. **Delete:** `delete_snapshot()` запускает локальный `kopia snapshot delete` без config file/server/repository connect (`:559-577`). В default Master compose нет repository config volume из Kopia-контейнера.

**Origin:** root causes pre-existing; ветка exposes их через новый UI и заявляет рабочее состояние.  
**Fix:** определить единый источник service/backup config, синхронизировать SQL при startup/rescan либо убрать SQL-зависимость manager; унифицировать Kopia connection/config для всех операций. Delete подтверждён статически для default deployment — живое удаление не выполнялось.

---

### H4. Retention по `retention_days` всегда завершается ошибкой

**Где:** `_core/master/app/services/kopia_backup_manager.py:209-214`; `_core/backup/scripts/kopia_policy.sh:52-86`, `:113-135`; новый UI `_core/master/app/ui/backups_page.py:542`.

Manager вызывает:

```text
kopia_policy.sh --prune --keep-within 7d test-service
```

Скрипт не принимает `--prune`, `--keep-within` или позиционный service name и не содержит prune-реализации.

Воспроизведено дважды:

- прямой запуск → exit 1, `Unknown option: --prune`;
- реальный `enforce_retention()` → `RuntimeError`, notifier вызван.

При этом `TestEnforceRetention` проходит, потому что subprocess замокан (`test_kopia_backup_manager.py:167-179`).

**Origin:** несовпадение pre-existing на `main`; ветка добавляет его в UI как «реальную» retention-политику и не доводит вызов до скрипта.  
**Fix:** реализовать настоящий `prune --keep-within {N}d` с корректным host targeting и timeout либо изменить manager на поддерживаемый эквивалент. Недостаточно просто разрешить флаги в parser. Добавить contract-тест manager ↔ script и staging-проверку.

---

### H5. Restore позволяет cross-service target подмену

**Где:** `_core/master/app/services/kopia_backup_manager.py:429-455`; `_core/master/app/ui/backups_page.py:390-425`.

Snapshot ищется только по `snapshot_id`, а `record.service_name` игнорируется. Целевой сервис независимо берётся из клиентского `service_name`; UI передаёт весь browser-supplied `backup_data`.

Воспроизведено в dry-run:

```text
record.service_name = source
requested service    = victim
result               = success=True
target               = /tmp/opencode/services/public/victim
```

**Origin:** manager-проблема pre-existing; новый UI добавляет непроверенный клиентский вход.  
**Fix:** загружать authoritative record по ID и брать service из него либо требовать совпадение `(snapshot_id, service_name)`. UI должен передавать только ID. Обязателен негативный cross-service тест.

---

### H6. `--project-dir` не является авторитетным для v2-адаптеров

**Где:** `_core/platform-cli/apps_platform/cli.py:232-240`; `sources/filesystem.py:257-274`; `sources/caddy.py:71-79`; `sources/master.py:282-291`.

Composition root разрешает один root, но discovery/Caddy/Master независимо резолвят конфигурацию заново, discovery — через legacy-делегаты.

Воспроизведено:

```text
OPS_PROJECT_ROOT=/bad
platform2 --project-dir /good service list --json
→ возвращён сервис из /bad
```

Возможны чтение разных проектов разными адаптерами и смешивание legacy human-вывода с JSON.

**Origin:** introduced.  
**Fix:** передавать один разрешённый `AppConfig`/root из composition root во все адаптеры; убрать независимый resolver из v2.

---

### H7. CLI отклоняет поддерживаемые `auto_subdomain`-манифесты

**Где:** `_core/platform-cli/apps_platform/core/models.py:26-38`; `sources/filesystem.py:124-147`.

В `Routing` нет `AUTO_SUBDOMAIN`; parser отклоняет оба актуальных формата:

- `type: auto_subdomain`;
- legacy `auto_subdomain: true` / `auto_subdomain_base`.

Оба случая воспроизведены как `ManifestError(invalid-routing)`. Такие сервисы исчезают из catalog/status, хотя Master и tracked fixtures их поддерживают.

**Origin:** introduced compatibility regression.  
**Fix:** нормализовать current и legacy формы в доменной модели, включая URL/JSON/validators; Closed enum менять через согласованное обновление spec/ADR.

---

### H8. Отказ источников маскируется под успешный результат

Подтверждены три нарушения degradation/error contract:

- **Caddy:** `sources/caddy.py:56-77` возвращает `[]` при отсутствии `conf.d`; `commands/status.py:600-607`, `:844-857` считает источник успешным. Воспроизведён `problems.state=complete`, `complete:true` и `caddy` в sources при отсутствующем каталоге. `--strict` это не обнаружит.
- **Master backups:** `sources/master.py:247-278` молча пропускает failed per-service запросы; `commands/status.py:868-880` ставит `complete`, если осталась хотя бы одна строка.
- **Обязательный FS:** `sources/filesystem.py:237-245` возвращает пустой каталог для несуществующего `SERVICES_ROOT`. Воспроизведён `service list --json` → exit 0 с `"services":[]` вместо `config_not_found`, exit 3.

**Origin:** introduced.  
**Fix:** типизированные outcome’ы `success / empty / partial / unavailable` с причиной; отсутствующий обязательный root отличать от существующего пустого каталога.

---

### H9. HTTP 500 на primary может быть скрыт успешным fallback

**Где:** `_core/platform-cli/apps_platform/commands/status.py:710-719`.

`_run_probe()` переходит на fallback при любом `FAILING`, включая HTTP 500. Fallback по spec предназначен для недоступности container IP, а не для ответа приложения.

Воспроизведено: primary → HTTP 500, fallback → HTTP 200, итоговый state → `ok`.

**Origin:** introduced.  
**Fix:** fallback только для классифицированной transport/non-reachability ошибки, не для HTTP non-2xx.

---

### H10. Общий deadline не является сквозным

**Где:** `_core/platform-cli/apps_platform/commands/status.py:245-260`, `:354`, `:397-398`, `:634-646`.

- Deadline создаётся после filesystem-операций.
- Уже завершённый future принимается даже после истечения deadline.
- `shutdown(wait=False, cancel_futures=True)` не останавливает running calls и последовательные HTTP-запросы.

Воспроизведено: `Deadline.after(0)` + completed future → `ok=True, value='late-value'`.

**Origin:** introduced.  
**Fix:** создавать deadline в начале `run`, проверять истечение перед принятием каждого result, передавать остаток budget в HTTP/subprocess/probe и прерывать per-service циклы.

## Medium

### M1. Export логов создаёт пустой файл — блокер утвержденного working export

**Где:** `_core/master/app/ui/logs_page.py:186`; `app/services/log_manager.py:180-185`; `app/services/docker_manager.py:253`.

`tail=0` передаётся в Docker SDK как ноль строк, а не `"all"`. На трёх реальных контейнерах проверено: `tail=0` → 0 bytes; `tail=1` и `tail='all'` → непустые данные.

**Origin:** новый UI call site; ошибочная семантика pre-existing.  
**Fix:** преобразовывать `0` в `"all"` либо не передавать `tail`; тест на непустой export.

---

### M2. Комбинация unknown type и legacy flag роняет весь Master manifest

**Где:** `_core/master/app/services/discovery.py:79-84`, `:158-165`.

`type: future` + `auto_subdomain: true` сохраняется pre-filter, root validator не заменяет существующий `type`, Literal-валидация падает.

Воспроизведено: unknown only → skip, legacy only → migration, комбинация → `ValidationError`.

**Origin:** introduced.  
**Fix:** legacy bypass только при отсутствующем `type`; любой другой unknown type всегда warning + skip.

---

### M3. CLI validator пропускает запрещённые routing-конфигурации

**Где:** `_core/platform-cli/apps_platform/core/validators/manifest.py:213-233`.

Воспроизведено отсутствие findings для:

- internal service с `path='/bridge/'`;
- `type: domain` без `domain`.

Не проверяются path format, paired domain, duplicates, internal path и type-specific address fields.

**Origin:** introduced, включая `b115dac`.  
**Fix:** перенести полную pure cross-field валидацию и обязательные поля каждого routing type.

---

### M4. Ошибка Docker stats уничтожает успешные ps/inspect facts

**Где:** `_core/platform-cli/apps_platform/sources/docker.py:110-125`; `commands/status.py:381-395`, `:860-865`.

Воспроизведено: `ps → inspect → stats denied` заканчивается `docker_unavailable`, хотя факты уже собраны. Resources ayrıca может стать `complete` после первоначального refusal.

**Origin:** introduced.  
**Fix:** stats деградировать отдельно, сохраняя inspect facts и выставляя ресурсные поля в `None`; resources учитывать оба результата.

---

### M5. Status строит misleading scope, sources и summary

**Где:** `_core/platform-cli/apps_platform/commands/status.py:177-180`, `:264-280`, `:354-415`, `:534`, `:608-610`.

Подтверждено:

- `status --sections backups --json` включает `docker` в sources и problems в summary, хотя эти источники/секции не запрашивались;
- `--sections ''` и `--sections ,` дают `complete:true` с `sections:{}` вместо ошибки аргумента;
- `single = len(scope) == 1` вместо `explicit_service` может отбрасывать глобальные findings на платформе ровно с одним сервисом.

**Origin:** introduced.  
**Fix:** разделить `not queried` и успешный пустой результат; валидировать непустой selection; передавать `explicit_service` отдельно.

---

### M6. Master errors и history теряют provenance

**Где:** `_core/platform-cli/apps_platform/sources/master.py:219-278`; `commands/status.py:722-732`, `:830-841`; `ui/renderers/text.py:341-343`.

- Network/HTTP ошибки и 404 `health_snapshot()` схлопываются в один `None`.
- `_enrich_history()` добавляет Master history, оставляя `source=direct_probe` и `stale=false`; text выводит историю как `(direct_probe)`.

**Origin:** introduced.  
**Fix:** различать 404/no data, transport/HTTP error и partial result; хранить отдельные `history_source/observed_at/stale`.

---

### M7. Диагностика показывает неправдивые или ложные данные

Подтверждены четыре независимых дефекта:

- `sources/filesystem.py:197-226`: сырой placeholder выводится как URL — воспроизведено `https://${PLATFORM_DOMAIN:-localhost}/admin`.
- `commands/status.py:735-763`: причина `ServiceState.unknown` отбрасывается, хотя `ui/widgets.py:164-174` умеет её показывать.
- `core/caddy_parse.py:154-165` + `core/validators/caddy.py:63-75`: synthetic site route даёт ложный `orphan-route`; воспроизведено на `_subfolder_apps.example.test.caddy` с валидными handle-backends и intentional 404 fallback.
- `commands/status.py:591-600` + `core/validators/manifest.py:84-103`: `invalid-name`, `invalid-visibility`, `invalid-routing` схлопываются в `manifest/invalid-yaml`.

**Origin:** introduced.  
**Fix:** безопасный env resolver либо warning вместо URL; сохранять reason/issue code; различать synthetic site route и реальный proxy route.

---

### M8. Composition root обходит канонические renderers и output preferences

**Где:** `_core/platform-cli/apps_platform/cli.py:244-260`; `commands/service.py:174-180`; `commands/platform_ops.py:243-249`; `commands/status.py:936-945`.

Локальные renderers перезаписывают канонические T11. `UserPrefs.compact` не передаётся; `IncrementalStatus` не подключён.

Воспроизведено: `status.compact=true` при широком терминале всё равно даёт таблицу вместо compact view.

**Origin:** introduced integration defect.  
**Fix:** один composition-owned registry и один output boundary; передавать prefs и подключить incremental TTY-рендер.

---

### M9. Ошибки аргументов и зависимостей нарушают exit/channel contract

- `cli.py:167-176`: `--project-dir=` принят как `.` и дал exit 0; `--project-dir --json info` съел `--json` и вывел human-error вместо JSON. Оба случая воспроизведены.
- `legacy_cli.py:101-124`: v1 `platform` меняет exit-коды. Invalid `OPS_PROJECT_ROOT`: **main 1 → HEAD 2**, воспроизведено; missing config по code path меняется 1 → 3. Это не относится к утвержденным backup/test-коммитам.
- `sources/docker.py:156-207`: `PermissionError` от Docker runner не преобразуется в `DependencyStatus`; воспроизведено исключение вместо `info` с exit 0.

**Origin:** introduced.  
**Fix:** валидировать пустые/option-like значения; сохранить legacy mapping или отдельно утвердить изменение v1; ожидаемые OS/subprocess-отказы превращать в typed dependency status.

---

### M10. Subprocess-тесты CLI не изолированы от реального окружения

**Где:** `_core/platform-cli/tests/fixtures/support.py:40-46`, `:75-87`.

`make_env()` наследует `SERVICES_ROOT`, `HOME` и proxy-переменные. С внешним `SERVICES_ROOT=/projects/apps-service-opus/services` целевой test упал и вывел реальный каталог вместо tmp-сервиса `web` — воспроизведено.

**Origin:** introduced fixture helper.  
**Fix:** удалять `SERVICES_ROOT` и proxy vars, изолировать `HOME`/XDG/runtime и системные config paths.

---

### M11. Воспроизводимость CI не соответствует добавленному `uv.lock`

**Где:** `.github/workflows/platform-cli-ci.yml:29`, `:44`, `:57`; `_core/master/tests/integration/test_routing_scenarios.py:113-122`; `test_full_deploy_cycle.py:288-296`.

- CI всё ещё делает `pip install -e ".[dev]"` по открытым lower bounds, не используя добавленный lockfile. Golden уже менялся из-за версии Typer.
- Integration-тесты содержат абсолютный `/projects/apps-service-opus/...`; fallback указывает на несуществующий `tests/test-fixtures` вместо `test-fixtures`. Новые path-assertions наследуют эту зависимость.

**Origin:** pip-схема и absolute path pre-existing; lockfile и новые assertions добавлены веткой.  
**Fix:** `uv sync --locked` / `uv run --frozen`, относительные пути через `Path(__file__)`, fail fast при отсутствии templates.

---

### M12. `pip-audit` ослаблен шире утвержденного editable-self skip

**Где:** `.github/workflows/platform-cli-ci.yml:61-68`.

Удаление `--strict` делает нефатальными не только editable `platform-cli`, но и любые другие dependency collection failures/skips. Текущий прогон зелёный и пропускает только self, но future skip другого пакета может остаться неаудированным.

**Origin:** introduced `ab05955`, шире утвержденного намерения.  
**Fix:** аудитировать strict-набор без editable-пакетов:

```bash
pip freeze --exclude-editable > "$RUNNER_TEMP/requirements.txt"
pip-audit --strict --requirement "$RUNNER_TEMP/requirements.txt"
```

Этот вариант локально прошёл: vulnerabilities не найдены.

---

### M13. `kopia_policy` принят моделью и документацией, но не существует в runtime

**Где:** `_core/master/app/services/backup_models.py:22-29`; `docs/user-guide/backup.md:63-70`, `:213-228`.

В `app/` нет runtime-чтения `BackupConfig.kopia_policy`, кроме объявления и schema example. Документация при этом назначает ему фактическое удаление и называет `retention_days` только пометкой — против утвержденной семантики.

**Origin:** pre-existing dead config; ветка делает retention центральным working UI, не разрешая противоречие.  
**Fix:** явно задокументировать `kopia_policy` как нереализованный/deprecated либо реализовать его; user guide привести к `retention_days` как действующей политике.

## Low / cosmetic

- **Caddy reload tests:** `_core/master/tests/unit/test_caddy_path_routes.py:31-39` — AsyncMock даёт `RuntimeWarning: ... never awaited`; generation tests зелёные, но reload фактически не проверен. Патчить `reload_caddy` отдельно или использовать корректный async context manager; RuntimeWarning включить в ошибки.
- **JSON schema test:** `_core/platform-cli/tests/test_regressions_v1.py:143-144` — закрытый набор не содержит добавленный `path`; нет JSON-покрытия для `domain + path`.
- **Docs debt:** `AGENTS.md:22`, `:43`, `:46`, `_core/platform-cli/tests/README.md:16-33`, `docs/development/testing.md` — устаревшие baseline, audit-команда, числа master-тестов и ссылки на удалённый Playwright-набор. Фактически CLI 921 passed, master 190 passed / 25 failed.
- **Whitespace:** `_core/master/tests/integration/test_routing_scenarios.py:169` — added trailing whitespace.

## Process risks, не засчитанные как новые Findings

- Для `_core/master/**` и `_core/caddy/**` нет CI-workflow; существующий workflow покрывает только CLI. Это pre-existing process gap, но перед merge высокорисковых изменений нужен отдельный gate с явной триаж-политикой baseline, не blanket `continue-on-error`.
- Nested path shadowing, bare `/bridges/vk`, standalone subfolder TLS-gap и Caddy 2.10/ZeroSSL не показали нового ухудшения в проверенном diff. Оставляю как известные risks.
- `help.urfu.online` остаётся обычным domain-маршрутом — Finding нет.
- Не выполнялись destructive restore/delete против реальной Kopia, production smoke и browser Socket.IO-клики. Соответствующие Findings выше помечены как статические или dry-run.

## Фактические проверки

| Проверка | Результат |
|---|---|
| CLI pytest, Python 3.12.7 | **921 passed**, coverage **87.76%** при gate 60% |
| CLI Ruff 0.17.6 | check и format — green |
| Текущий `pip-audit --skip-editable` | green; skip только editable `platform-cli` |
| Strict audit non-editable requirements | green |
| Master HEAD | **190 passed / 25 failed** |
| Master `main`, тот же runner | **173 passed / 25 failed / 1 skipped** |
| Сравнение master failures | **ID 25 падений полностью идентичны**, новых нет |
| Working tree | tracked-изменений нет; только два исходных untracked-журнала |

Online-документацию NiceGUI и pip-audit Context7 получить не удалось (`ECONNRESET`); эти места проверены по локальному коду, установленным пакетам, runtime-reproduction и `pip-audit --help`. Docker SDK `tail` дополнительно сверено с официальной документацией через Context7.

## Приоритетный план действий

1. **P0 — security и целостность:** исправить H1, H2, H5. Добавить negative tests на visibility mismatch, unauthenticated HTTP/event calls и cross-service restore.
2. **P0 — сделать backups реально рабочими:** закрыть H3–H4 и M1. Единый source of truth для service/backup config, единая Kopia connection/config, настоящий prune, `tail='all'`. Проверить на staging цепочку fresh DB → create → list → restore → delete → retention → export.
3. **P1 — восстановить CLI contract:** H6–H10 и M3–M6. Один `AppConfig`, поддержка `auto_subdomain`, typed degradation, правильный health fallback и сквозной deadline.
4. **P1 — усилить CI:** strict non-editable audit, locked install, izolated test env, относительные fixture paths и отдельный master/Caddy gate с явным baseline.
5. **P2 — диагностика и совместимость:** M7–M9, затем M10–M13 и Low-долг. Отдельно сохранить или явно переутвердить v1 exit-коды.
6. **Повторный review перед PR:** новые regression-тесты на каждый High, полный CLI gate, master без новых падений относительно `main`, Caddy adapt для public/internal/port, негативные auth-тесты и staging Kopia-сценарии. Только после этого возвращаться к T7/rollout.
