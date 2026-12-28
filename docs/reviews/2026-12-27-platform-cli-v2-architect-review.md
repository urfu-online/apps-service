# Архитектурный разбор review + tech-lead assessment — 2026-12-27

**Вход:**
- [`2026-12-27-platform-cli-v2-review.md`](2026-12-27-platform-cli-v2-review.md)
- [`2026-12-27-platform-cli-v2-tech-lead-assessment.md`](2026-12-27-platform-cli-v2-tech-lead-assessment.md)

**Ветка:** `platform-cli-v2`
**Режим:** Audit + Design; ключевые утверждения сверены с кодом
**Вердикт:** **REQUEST CHANGES поддерживаю**, план — с четырьмя поправками

---

## 1. Системные архитектурные причины

### A. Два источника истины для конфигурации; effective-значение определяется после валидации

**Findings:** H1, H3 (часть 1), M13, M2 (частично).

- `ServiceManifest(**data)` валидируется с YAML `visibility`, а фактическая visibility из каталога присваивается после конструирования (`discovery.py:311-313`). Cross-field валидатор читает не то значение, которое станет эффективным. H1 — следствие того, что effective visibility не является входом модели.
- `KopiaBackupManager` читает SQL `Service`/`BackupConfig`, discovery и UI — файловую систему; `sync_with_database()` не вызывается. H3.1 — отсутствие контракта владения: не зафиксировано, какой сторона авторитетна для Service и BackupConfig.
- M13 — та же патология на уровне schema: `kopia_policy` объявлен в модели и документации, но не имеет runtime-потребителя.

### B. In-process UI — вторая точка входа в обход авторизованного порта

**Findings:** H2, H5, H3 (экспозиция), M1, M13 (экспозиция).

Middleware в `main.py` — только CORS. UI работает через `app.state.*` (service locator): API-роуты аутентифицированы, страницы и event-callback'и вызывают те же привилегированные методы без gateway. NiceGUI передаёт `e.args` с клиента, и UI доверяет этим данным (H5 — `backup_data` из браузера). Системно: **две поверхности входа (HTTP API и Socket.IO/UI), а принуждение auth привязано только к API-роутам**.

### C. Слой интеграции Kopia без порта: connection-конфигурация собирается заново на каждую операцию

**Findings:** H3 (части 2–3), H4, H5, M13, оба пропущенных Kopia-дефекта.

- `run_backup()` задаёт `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD`; `restore_snapshot()`, `delete_snapshot()`, `enforce_retention()` — только `KOPIA_REPOSITORY_PASSWORD`.
- Пути к файлам сервиса захардкожены `/projects/apps-service-opus/...` вместо смонтированного `/services`.
- Граница manager ↔ `kopia_policy.sh` — неконтрактный CLI: аргументы скрипта нигде не зафиксированы и не тестируются.
- Корень: нет `KopiaConnection`/repository-порта; каждый метод сам помнит, как подключаться. Пять Findings — один дефект порта.

### D. Composition root не владеет конфигурацией и рендерингом

**Findings:** H6, M8, M9, M10, частично H7.

Адаптеры имеют optional-constructor-config с ленивым fallback `make_app_config()` (`caddy.py:72-79`, `master.py:283-291`), а discovery делегирует в `legacy_cli.get_config()`. Это второй composition root, спрятанный в источниках, отсюда `--project-dir /good` → данные из `/bad`. M8 — та же проблема на output-границе: локальные рендереры перезаписывают канонический registry. Корень: декоративная зависимость с fallback вместо обязательной.

### E. Контракт деградации источников не типизирован на границе порта

**Findings:** H8, H9, M4, M5, M6.

`SectionState` есть в модели, но источники возвращают данные или sentinel-значения (`[]`, `None`), а классификацию исхода заново выводит слой команд: Caddy-пустышка → `complete:true`; ошибки Master по сервисам → `complete`; `None` схлопывает 404 и transport-ошибку; stats-отказ убивает inspect-факты; fallback probe строится на «any FAILING» вместо класса ошибки. Корень: порт должен возвращать `SourceOutcome<T>`, а не `T | sentinel`. H9 — частный случай отсутствия таксономии ошибок probe.

### F. Доменная модель routing разрослась без spec-gate между CLI и Master

**Findings:** H7, M2, M3.

Master поддерживает `auto_subdomain` в двух формах, документация описывает только legacy-bool, CLI-enum закрыт и не согласован с runtime. Cross-field валидация routing продублирована в Master и CLI с разной полнотой. Корень: два проекта делят vocabulary без общего нормализующего слоя и правила изменения закрытого enum через spec/ADR.

### Дополнительно: владение бюджетом исполнения

**Finding:** H10. Deadline создаётся в середине `run`, после обязательных FS-операций, и не передаётся адаптерам как execution context.

## 2. Оценка плана tech-lead

**Корректно:**
- Три пакета (master / CLI / CI) соответствуют границам проектов и тест-сьютов; параллелизм оправдан.
- Критический путь `H1/H2/H5 → H3/H4/M1 → staging E2E` правильный.
- Объединение Kopia-узла в один workstream — самое ценное замечание.
- Выделение решений в Фазу 0 — правильная интуиция, но решений четыре, а не два.

**Классификация работ:**

| Findings | Характер | Комментарий |
|---|---|---|
| H1 + M2 | Точечный фикс в одном файле | Effective visibility до конструирования; M2 делать вместе — один валидатор |
| H5 | Точечный фикс в manager | Authoritative record по ID — свойство команды, а не UI |
| H2 | Граница/модуль + решение | ASGI-auth + сетевая политика; единственный P0, где нужна модель, а не фикс |
| H3 + M13 | Перестройка границы + ADR | Выбор: sync при startup (bounded) vs убрать SQL-зависимость (редизайн) |
| H4 + Kopia-пропуски | Один workstream с H3 | `KopiaConnection`-порт + контракт manager↔script |
| M1 | Точечный | `tail` semantics на границе docker-порта |
| H6 | Локальный фикс границы | Обязательный конфиг в конструкторах, удалить lazy-fallback |
| H7 | Контрактное решение + фикс | Обновить spec/ADR до изменения enum |
| H8 | Контрактный дизайн | Спроектировать `SourceOutcome` один раз, затем применять по источникам |
| H9, H10, M5, M6 | Один файл `commands/status.py` | Один исполнитель / жёсткая последовательность |
| M3–M6, M8 | В рамках контрактов H6/H8 | M8 следует за H6 автоматически |

**Параллельность:** master ∥ CLI — да. Внутри master: H1 ∥ H2 ∥ H5, затем H3/H4 (пересечение с H2 по `main.py`). Внутри CLI: H6 → {H8, M8} → H7/H9/H10; `status.py` — один владелец.

**Чего в плане не хватает:**
1. Нет ADR при отсутствии каталога ADR — все контракты живут только в отчётах.
2. M2 не включён в фазы, хотя архитектурно спарен с H1.
3. Master/CI-гейт стоит после работ, которые должен верифицировать; его нужно поднять в начало Фазы 1.
4. Не разделены bounded-фикс и редизайн — главный риск scope creep (H2, H3).
5. Staging с живой Kopia — инфраструктурная зависимость приёмки без contingency.
6. У H2 нет threat model и перечня поверхностей.

## 3. Целевые решения

### P0 — master

- **H1 + M2:** конвейер `raw YAML + layout → resolve(effective visibility) → ServiceManifest → validate`. Visibility — вход модели; discovery публикует только полностью валидированный манифест.
- **H2:** единая enforcement-точка: (1) сетевая политика — master только за Caddy, 8001 не наружу; (2) ASGI-auth, покрывающий HTTP-страницы и Socket.IO dispatch; (3) UI вызывает те же application-сервисы, что и API. Негативные тесты на каждое привилегированное действие через обе поверхности.
- **H3 + M13:** ADR о владельце конфигурации. Рекомендация: FS авторитетна для манифестов, SQL хранит runtime + `BackupConfig` (bounded sync при startup/rescan с upsert); manager получает `ServiceRepository`-порт. `kopia_policy` — deprecate или implement (решение до Фазы 2).
- **H4 + Kopia-пропуски:** `KopiaConnection`-порт, владеющий host/password/repository config и собирающий env для всех четырёх операций; путь к сервисам — инжектируемый root; контрактный тест manager↔script через подставной `kopia` на PATH, а не полный мок subprocess. ADR: владелец prune-семантики.
- **H5:** `restore(snapshot_id)` → загрузка `BackupRecord` → `service_name` из записи → target. UI/API передают только ID.
- **M1:** `tail: int | "all"`; намерение «полный export» маппится в `"all"` в адаптере.

### P1 — CLI

- **H6:** `AppConfig` резолвится один раз и передаётся адаптерам обязательным аргументом; lazy `make_app_config()` удаляется; v1-делегат discovery уходит за этот резолвер.
- **H7:** canonical routing-модель + обновление spec/ADR; нормализующий слой принимает current и legacy формы.
- **H8:** `SourceOutcome<T>` как контракт порта (`success | empty | partial | unavailable`); «корень отсутствует» ≠ «корень пуст» различается на резолве.
- **H9:** таксономия ошибок probe (`transport` vs `http_non_2xx` vs `ok`), fallback — чистая функция от класса.
- **H10:** `ExecutionContext` с бюджетом создаётся в начале `run`, передаётся адаптерам, остаток уходит в HTTP/subprocess.
- **M8:** один output registry, принадлежащий composition root; команды не регистрируют рендереры.

## 4. Риски и пробелы

- **Scope creep H2/H3** — без явной границы «bounded vs редизайн» Фазы 1–2 расползаются.
- **Конфликтные горячие точки:** `discovery.py` (H1+M2), `kopia_backup_manager.py` (H3+H4+H5), `commands/status.py` (H9+H10+M5+M6), `cli.py` (H6+M8+M9).
- **Staging-Kopia** как единая точка приёмки без contingency.
- **Отсутствие master-гейта CI** на старте работ.
- **H7-enum без spec-gate** повторит регрессию.
- **Выбор H3 «убрать SQL»** меняет всю Фазу 2 и задевает discovery.

Архитектурные пробелы отчётов: не объединён CLI-узел (D), не названа причина B (UI как вторая точка входа), нет threat model H2, нет ADR, M13 не связан с H4 как одно решение.

## 5. Verdict и решения до старта

**REQUEST CHANGES — поддерживаю.** Последовательность tech-lead'а — с четырьмя поправками:
- M2 вместе с H1;
- master/CI-гейт поднять в начало Фазы 1;
- решение по M13 перенести в Фазу 0;
- зафиксировать bounded-вариант H2/H3 для этого релиза, редизайн — отдельно.

**Три ADR до старта работ:**

1. **ADR-001 — auth-модель master (H2):** сетевая политика (8001 только за Caddy) + ASGI-auth для HTTP и Socket.IO; UI вызывает application-сервисы API; bounded-объём релиза.
2. **ADR-002 — источник истины service/backup конфигурации (H3, H4, M13):** FS авторитетна для манифестов; bounded sync SQL при startup/rescan с upsert `BackupConfig`; `KopiaConnection`-порт и инжектируемый service root; `kopia_policy` — deprecate с правкой user-guide.
3. **ADR-003 — контракты CLI v2 (H6–H10, M9):** обязательный `AppConfig` из root; `SourceOutcome`; таксономия probe-ошибок; `ExecutionContext`; решение по v1 exit-кодам; H7-спека обновляется до Фазы 3.

**Открытые вопросы:** есть ли staging с живой Kopia на горизонте Фазы 2; кто исполнители пакетов master/CLI; кто утверждает ADR — пользователь или tech-lead.
