# Фикстуры прод-среза 2026-10-06 (Приложение F)

Сырые срезы производственной базы (`/apps`, срез 2026-10-06) — источник
регрессионных тестов фазы P2 (§11.6.3) и целей golden-вывода. Инвентарь —
`platform-cli-v2-spec.md`, Приложение F.2 (14 контейнеров / 6 compose-проектов;
в шапке Прил. F.2 указано «15/8» — арифметическое расхождение исходного
документа, зафиксировано в отчёте T4).

## Состав

| Путь | Назначение |
|---|---|
| `manifests/{core,public,internal}/*.yml` | `service.yml` сервисов по Прил. F.2: все routing-типы (`domain`/`subfolder`/`port`), `routing: none` (imap-proxy), забытое поле `routing` (sentry) |
| `docker-ps.jsonl` | `docker ps -a --format json` (14 контейнеров, compose-метки, `platform.*` частично) |
| `docker-inspect.json` | `docker inspect` батчем по всем id |
| `docker-stats.jsonl` | `docker stats --no-stream` (память/логи по каждому контейнеру) |
| `docker-version.json` | `docker version --format json` |
| `bin/docker` | фейковый `docker` для CLI-subprocess-тестов (диспетч по подкоманде) |

Caddy-конфиги (`conf.d/*.caddy`, с мусорными строками `https://tls`,
`https://@sentry`) лежат в `tests/fixtures/caddy-conf.d/` (созданы T5);
тестовый контур копирует их в `<project>/_core/caddy/conf.d/`.

## Как обновлять

1. Снять свежий срез на сервере: `docker ps -a --format json`,
   `docker inspect <ids>`, `docker stats --no-stream --format '{{json .}}'`,
   `docker version --format json` — и заменить файлы здесь.
2. Обновить `manifests/*.yml` по новому инвентарю.
3. Перегенерировать golden-эталоны команд тем же subprocess-контуром
   (`make_env` + `run_platform2`, см. `tests/README.md`) и показать дифф в ревью.

Версия схем статусов/полей — `schema_version: 1` (tech spec §7).
