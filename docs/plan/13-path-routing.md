# Path-роутинг (`type: path`) для мостов /bridges/*

**Issue:** — (не создан; задача выросла из аудита прода-сервера, дек 2026)

## Контекст

Мосты VK/Telegram/Max (support) проксируются по пути `/bridges/*` на домене
`help.openedu.urfu.ru`. Платформа не умела генерировать path-маршруты — VK-мост
был вписан вручную в сгенерированный `conf.d/support_help_openedu_urfu_ru.caddy`.
`CaddyManager.regenerate_all()` удаляет все `*.caddy` без префикса `_`, поэтому
ручная правка сгорает при любом рестарте master. Задача — легализовать
path-роутинг штатным типом маршрута.

## Решение

- `type: path` = `handle <path>/*` внутри site-блока домена `domain` (до fallback
  reverse_proxy — Caddy применяет голый reverse_proxy только к запросам,
  не пойманным handle).
- Ограничения (валидация манифеста): `domain` обязателен; в манифесте сервиса
  должен быть `domain`-маршрут на тот же домен; формат `path` — `/prefix`
  без хвостового `/`; дубли (domain, path) запрещены.
- Устойчивость rollout'а: неизвестный `type` в манифесте — warning + skip
  маршрута, а не падение всего манифеста (иначе тип, закоммиченный до деплоя
  кода, выбрасывал бы сервис из discovery целиком).
- `type: path` запрещён для `visibility: internal`: Caddy исполняет handle-маршруты
  до IP-ограничений (канонический порядок директив Caddy: `respond` — позже
  `handle`), и бэкенд моста internal-сервиса был бы доступен извне.
- Тихое затенение вложенных path: `handle /bridges/*` и `handle /bridges/vk/*`
  — first-match-wins в порядке манифеста, более широкий префикс первым
  съедает специфичный (в rollout-наборе мостов вложенности нет).
- Голый путь `/bridges/vk` (без хвостового `/`) в мост не проксируется
  (Caddy: `/bridges/vk/*` не матчит `/bridges/vk`) — идентично ручной
  golden-правке; при T7 проверить `curl /bridges/vk` и при необходимости
  добавить `redir /bridges/vk /bridges/vk/ 308`.

## Задачи

| # | Задача | Статус |
|---|--------|--------|
| T1 | Модель + валидация: `path` в `RoutingConfigModel`, `validate_path_routes` | ✅ `59a87cb` |
| T2 | Генератор: группировка path-роутов по домену, handle-блоки в `domain.caddy.j2` | ✅ `473952d` |
| T3 | Устойчивость: неизвестный type → warning + skip | ✅ `aefbac9` |
| T4 | Тесты: unit (парсинг, golden, orphan, дубли) + интеграция в `test_routing_scenarios` | ✅ `aefbac9` |
| T5 | Синхронизация platform-cli: `Routing.PATH`, url_columns, валидаторы | ✅ `b115dac` |
| T6 | Документация: `caddy-configuration.md` (типы + пример с мостами) | ✅ (этот коммит) |
| T7 | Роулл аут: PR → main → на сервере `git pull` + рестарт master → **потом** правка манифеста support (раскомментировать мосты, `path_prefix`→`path`) → `curl /bridges/vk/` → ручная правка conf.d становится ненужной | ⬜ |

## Порядок rollout'а (T7)

Жёсткий: сначала код (master + platform-cli) доходит до main и поднимается на
сервере, и **только потом** в манифест support раскомментариваются path-маршруты.
Обратный порядок до T3 был смертельным: неизвестный тип ронял Literal-валидацию
всего манифеста.
