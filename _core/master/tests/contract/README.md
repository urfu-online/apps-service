# Contract-тесты Kopia: manager ↔ bash-скрипты (T2.7, ADR-006 §8)

Набор запускает **реальные** `_core/backup/scripts/kopia_backup.sh`,
`kopia_restore.sh` и `KopiaCliGateway` (create/restore/delete/list/retention) с
фейковым `kopia` впереди `PATH`. Патча `subprocess` нет: процессы настоящие,
фейковый `kopia` пишет argv/env каждого вызова в JSONL.

## Запуск

```bash
cd _core/master
poetry run pytest tests/contract
# либо локальный venv:
.venv/bin/pytest tests/contract
```

В CI это отдельный шаг `Run contract tests` в `.github/workflows/master-ci.yml`
(после unit-baseline-гейта; в baseline-файл `.github/ci/master-test-baseline.txt`
contract-тесты не входят).

## Состав

| Файл | Назначение |
|---|---|
| `fake_kopia` | Исполняемый Python-скрипт (symlink `kopia` в temp `PATH`); JSONL-журнал `argv`/`args`/`env`/`pid`; ответы Kopia 0.23: `repository status`, `id` (manifest hex) в create, JSON-массив list |
| `test_kopia_scripts_contract.py` | Позитивные и негативные контрактные сценарии (env/argv, секреты, manifest ID, exit/timeout/connection, host/port из config, cleanup, отсутствие `kopia_policy.sh`) |

## Режимы `fake_kopia`

Управляются переменными окружения (выставляются тестами через `monkeypatch`):

| Переменная | Дефолт | Назначение |
|---|---|---|
| `FAKE_KOPIA_LOG` | — | Путь JSONL-журнала вызовов |
| `FAKE_KOPIA_MODE` | `ok` | `ok`, `fail`, `connection_error`, `secret_leak`, `invalid_manifest`, `hang`, `not_found` |
| `FAKE_KOPIA_MANIFEST_ID` | `0123456789abcdef0123456789abcdef` | `id` в ответе `snapshot create` (в т.ч. пустой/невалидный в `invalid_manifest`) |
| `FAKE_KOPIA_SNAPSHOTS_JSON` | один снапшот | JSON-массив для `snapshot list --json` |
| `FAKE_KOPIA_FAIL_COMMAND` | `snapshot create` | Команда для `fail` (префикс argv, `any` — любая) |
| `FAKE_KOPIA_EXIT` / `FAKE_KOPIA_STDERR` | `7` / текст | Код и stderr для `fail` |
| `FAKE_KOPIA_HANG_SECONDS` | `60` | Длительность зависания в режиме `hang` (кроме `server status`/`repository status`) |

## Как обновлять fake `kopia`

1. Контракт argv/env зафиксирован в §4.2 техспеки и ADR-006 §8 — не меняйте
   формат ответов/режимы без обновления спеки и тестов.
2. При добавлении команды Kopia или негативного режима:
   - добавьте обработку в `fake_kopia` (ответы Kopia 0.23: `id` manifest ID
     hex в create / JSON-массив в list; пишите запись в JSONL **до**
     `sleep`/ошибки, чтобы timeout-вызовы были видны);
   - обновите таблицу режимов здесь и добавьте/поправьте сценарий в
     `test_kopia_scripts_contract.py`;
   - не коммитьте реальные пароли/адреса: fake получает их только из env
     тестового процесса.
3. После правки прогоните `pytest tests/contract` и unit-тесты Kopia
   (`pytest tests/unit/test_kopia_gateway.py tests/unit/test_kopia_retention.py`).
