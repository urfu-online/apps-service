#!/usr/bin/env python3
"""Staging E2E-харнесс с живой Kopia (задача T0.2).

Подкоманды:
  smoke        поднять стек, дождаться 200 от /readyz, проверить
               `kopia server status` с учётными данными из env, затем teardown.
  fresh-db     сценарий на свежем томе master.db (подготовка/подъём;
               наполнение сценария — T2.8, сейчас заглушка).
  existing-db  сценарий на existing-DB fixture (seed устаревших строк;
               наполнение сценария — T2.8, сейчас заглушка).
  scheduled    заглушка scheduled-сценария (T2.6/T2.8).
  down         teardown контейнеров и staging-томов.

Файл намеренно не называется test_*.py, чтобы обычный `pytest tests/unit`
не собирал staging-сценарии.

Коды возврата: 0 — успех, 1 — ошибка/blocker, 2 — заглушка не реализована.
Секреты читаются только из окружения/.env и не выводятся в лог/argv.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STAGING_DIR = Path(__file__).resolve().parent
COMPOSE_FILE = STAGING_DIR / "docker-compose.staging.yml"
PROJECT_NAME = "platform-staging"
NETWORK_NAME = "platform_network"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_IMPLEMENTED = 2

DEFAULT_TIMEOUT_S = 180
DEFAULT_USER = "admin"

FORBIDDEN_ENV_EMPTY = (
    "STAGING_KOPIA_SERVER_PASSWORD",
    "STAGING_KOPIA_REPOSITORY_PASSWORD",
)

# Имена томов, которые создаёт харнесс (для полного teardown).
VOLUME_PREFIX = "platform-staging"
STAGING_VOLUMES = (
    f"{VOLUME_PREFIX}-master-db",
    f"{VOLUME_PREFIX}-master-db-smoke",
    f"{VOLUME_PREFIX}-master-db-fresh",
    f"{VOLUME_PREFIX}-master-db-existing",
    f"{VOLUME_PREFIX}-master-db-scheduled",
    f"{VOLUME_PREFIX}-master-backups",
    f"{VOLUME_PREFIX}-caddy-config",
    f"{VOLUME_PREFIX}-kopia-repository",
    f"{VOLUME_PREFIX}-kopia-config",
)

DB_VOLUME_BY_MODE = {
    "smoke": f"{VOLUME_PREFIX}-master-db-smoke",
    "fresh": f"{VOLUME_PREFIX}-master-db-fresh",
    "existing": f"{VOLUME_PREFIX}-master-db-existing",
    "scheduled": f"{VOLUME_PREFIX}-master-db-scheduled",
}


class HarnessError(RuntimeError):
    """Ошибка staging-харнесса с понятным сообщением."""


def load_dotenv(path: Path) -> None:
    """Загружает .env в os.environ (значения процессов имеют приоритет)."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def validate_env() -> None:
    missing = [name for name in FORBIDDEN_ENV_EMPTY if not os.environ.get(name)]
    if missing:
        raise HarnessError(
            "Не заданы обязательные переменные окружения: "
            f"{', '.join(missing)}. "
            f"Скопируйте {STAGING_DIR / '.env.example'} в .env и заполните пароли "
            "(в репозиторий .env не коммитится)."
        )


def mode_env(
    mode: str | None,
    *,
    services_root: Path | str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    if mode in DB_VOLUME_BY_MODE:
        env["STAGING_MASTER_DB_VOLUME"] = DB_VOLUME_BY_MODE[mode]
    if services_root is not None:
        env["STAGING_SERVICES_DIR"] = str(services_root)
    if extra:
        env.update(extra)
    return env


def prepare_services_copy(mode: str) -> tuple[Path, Path]:
    """Создать writable-копию fixtures/services для сценария (restore пишет в
    authoritative-каталог сервиса, оригинальные фикстуры в репозитории не
    должны изменяться)."""
    base_dir = Path("/tmp/opencode")
    if not base_dir.is_dir() or not os.access(base_dir, os.W_OK):
        base_dir = Path(tempfile.gettempdir())
    parent = Path(tempfile.mkdtemp(prefix=f"staging-services-{mode}-", dir=str(base_dir)))
    services_root = parent / "services"
    shutil.copytree(STAGING_DIR / "fixtures" / "services", services_root)
    if mode == "scheduled":
        local_override = (
            services_root / "public" / "staging-sample" / "service.local.yml"
        )
        local_override.write_text(
            'backup:\n  schedule: "* * * * *"\n', encoding="utf-8"
        )
    return parent, services_root


def run_command(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            argv,
            cwd=STAGING_DIR,
            env=env,
            text=True,
            capture_output=capture,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HarnessError(f"Команда не найдена: {argv[0]} ({exc})") from exc
    if check and result.returncode != 0:
        output = ""
        if capture:
            output = f"\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        raise HarnessError(
            f"Команда завершилась с кодом {result.returncode}: {' '.join(argv)}{output}"
        )
    return result


def compose(
    args: list[str],
    *,
    env: dict[str, str],
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    argv = [
        "docker",
        "compose",
        "-p",
        PROJECT_NAME,
        "-f",
        str(COMPOSE_FILE),
        *args,
    ]
    return run_command(argv, env=env, capture=capture, check=check)


def ensure_docker() -> None:
    if shutil.which("docker") is None:
        raise HarnessError(
            "Docker CLI не найден в PATH — staging-харнесс требует Docker Compose v2."
        )
    version = run_command(["docker", "version"], capture=True, check=False)
    if version.returncode != 0:
        raise HarnessError(
            "Docker daemon недоступен (blocker): "
            f"{(version.stderr or version.stdout).strip()}"
        )
    compose_version = run_command(
        ["docker", "compose", "version"], capture=True, check=False
    )
    if compose_version.returncode != 0:
        raise HarnessError("Docker Compose v2 недоступен в текущем окружении.")


def ensure_network(env: dict[str, str]) -> None:
    inspect = run_command(
        ["docker", "network", "inspect", NETWORK_NAME],
        env=env,
        capture=True,
        check=False,
    )
    if inspect.returncode == 0:
        return
    print(f"[staging] создаю docker network {NETWORK_NAME}")
    run_command(["docker", "network", "create", NETWORK_NAME], env=env)


def remove_staging_volumes(env: dict[str, str]) -> None:
    for name in STAGING_VOLUMES:
        run_command(
            ["docker", "volume", "rm", "-f", name],
            env=env,
            capture=True,
            check=False,
        )


def teardown(env: dict[str, str], *, keep: bool = False) -> None:
    if keep:
        print(
            "[staging] teardown пропущен (--keep). "
            f"Остановить вручную: docker compose -p {PROJECT_NAME} "
            f"-f {COMPOSE_FILE} down -v --remove-orphans"
        )
        return
    print("[staging] teardown: down -v --remove-orphans + удаление staging-томов")
    compose(["down", "-v", "--remove-orphans"], env=env, capture=True, check=False)
    remove_staging_volumes(env)


def bring_up(env: dict[str, str], *, build: bool) -> None:
    args = ["up", "-d", "--remove-orphans"]
    args.append("--build" if build else "--no-build")
    compose(args, env=env)


def wait_for_readyz(
    env: dict[str, str], *, timeout_s: int, poll_s: float = 2.0
) -> str:
    """Ждёт HTTP 200 от /readyz внутри контейнера master; возвращает тело."""
    deadline = time.monotonic() + timeout_s
    last_error = "no attempts"
    while time.monotonic() < deadline:
        result = compose(
            [
                "exec",
                "-T",
                "master",
                "curl",
                "-sS",
                "--max-time",
                "5",
                "-w",
                "\n%{http_code}",
                "http://127.0.0.1:8000/readyz",
            ],
            env=env,
            capture=True,
            check=False,
        )
        if result.returncode != 0:
            last_error = (result.stderr or result.stdout).strip()
        else:
            output = result.stdout.rstrip("\n")
            body, _, code = output.rpartition("\n")
            if code.strip() == "200":
                return body
            last_error = f"HTTP {code.strip()}: {body.strip()}"
        time.sleep(poll_s)
    raise HarnessError(
        f"/readyz не вернул 200 за {timeout_s}s. Последний ответ: {last_error}"
    )


def check_kopia_server_status(env: dict[str, str]) -> str:
    """Проверяет `kopia server status` (TLS) с учётными данными из env контейнера."""
    result = compose(
        [
            "exec",
            "-T",
            "kopia",
            "sh",
            "-c",
            "kopia server status --address=https://127.0.0.1:51515 "
            '--server-cert-fingerprint="$(cat /app/config/tls.fingerprint)"',
        ],
        env=env,
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        raise HarnessError(
            "kopia server status завершился с ошибкой "
            f"(rc={result.returncode}): {(result.stderr or result.stdout).strip()}"
        )
    return result.stdout.strip()


def print_diagnostics(env: dict[str, str]) -> None:
    ps = compose(["ps"], env=env, capture=True, check=False)
    print("[staging] docker compose ps:")
    print(ps.stdout.strip() or ps.stderr.strip())
    logs = compose(
        ["logs", "--tail", "40", "master", "kopia"],
        env=env,
        capture=True,
        check=False,
    )
    print("[staging] последние логи master/kopia:")
    print((logs.stdout or logs.stderr).strip())


def cmd_smoke(args: argparse.Namespace) -> int:
    env = mode_env("smoke")
    validate_env()
    ensure_docker()
    # Smoke всегда стартует с чистых staging-томов, включая живой Kopia repository.
    teardown(env)
    ensure_network(env)
    try:
        print("[staging] поднимаю стек (kopia + master) ...")
        bring_up(env, build=not args.no_build)
        readyz_body = wait_for_readyz(env, timeout_s=args.timeout)
        print(f"[staging] /readyz -> 200: {readyz_body}")
        status_output = check_kopia_server_status(env)
        print("[staging] kopia server status -> 0")
        if status_output:
            print(status_output)
        print("[staging] smoke OK")
        return EXIT_OK
    except HarnessError:
        print_diagnostics(env)
        raise
    finally:
        teardown(env, keep=args.keep)


def _prepare_existing_db(env: dict[str, str], *, build: bool) -> None:
    """Создаёт схему свежей БД в existing-томе и сидит устаревшие строки."""
    teardown(env)
    ensure_network(env)
    if build:
        compose(["build"], env=env, check=True)
    init_code = (
        "import app.models;"
        "from app.core.database import db_manager;"
        "db_manager.create_tables()"
    )
    print("[staging] existing-db: инициализирую схему в existing-томе ...")
    compose(
        [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "master",
            "python",
            "-c",
            init_code,
        ],
        env=env,
    )
    print("[staging] existing-db: применяю fixtures/seed_existing_db.py ...")
    compose(
        [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "master",
            "python",
            "/fixtures/seed_existing_db.py",
            "/data/master.db",
        ],
        env=env,
    )


def ensure_staging_user(env: dict[str, str]) -> str:
    """Создать (идемпотентно) staging-пользователя builtin-auth и вернуть его
    Bearer-токен (в builtin-провайдере токен = id пользователя)."""
    code = (
        "from app.core.database import SessionLocal\n"
        "from app.models.user import User\n"
        "import secrets\n"
        "s = SessionLocal()\n"
        "u = s.query(User).filter(User.username == 'staging-admin').first()\n"
        "if u is None:\n"
        "    u = User(username='staging-admin', email='staging-admin@staging.local', "
        "is_superuser=True, is_active=True)\n"
        "    u.password = 'staging-' + secrets.token_urlsafe(24)\n"
        "    s.add(u)\n"
        "    s.commit()\n"
        "    s.refresh(u)\n"
        "print(u.id)\n"
        "s.close()\n"
    )
    result = compose(
        ["exec", "-T", "master", "python", "-c", code],
        env=env,
        capture=True,
    )
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines or not lines[-1].isdigit():
        raise HarnessError(
            f"Не удалось создать staging-пользователя: stdout={result.stdout!r}"
        )
    return lines[-1]


def run_fixture_script(
    env: dict[str, str],
    script: str,
    args: list[str],
    *,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    return compose(
        [
            "exec",
            "-T",
            "master",
            "python",
            f"/fixtures/{script}",
            *args,
        ],
        env=env,
        capture=capture,
    )


def _run_cycle_mode(mode: str, args: argparse.Namespace) -> int:
    services_parent, services_root = prepare_services_copy(mode)
    env = mode_env(mode, services_root=services_root)
    validate_env()
    ensure_docker()
    try:
        if mode == "existing":
            _prepare_existing_db(env, build=not args.no_build)
        else:
            teardown(env)
            ensure_network(env)
        print(
            f"[staging] поднимаю стек в режиме {mode} "
            f"(том {env['STAGING_MASTER_DB_VOLUME']}, services={services_root}) ..."
        )
        bring_up(env, build=not args.no_build)
        body = wait_for_readyz(env, timeout_s=args.timeout)
        print(f"[staging] /readyz -> 200: {body}")
        token = ensure_staging_user(env)
        print(f"[staging] staging user ready (id={token})")
        result = run_fixture_script(
            env,
            "e2e_cycle.py",
            [
                "--mode",
                "fresh" if mode == "fresh" else "existing",
                "--base-url",
                "http://127.0.0.1:8000",
                "--token",
                token,
                "--service",
                "staging-sample",
                "--services-path",
                "/services",
                "--db",
                "/data/master.db",
            ],
        )
        output = (result.stdout or "").strip()
        if output:
            print(output)
        print(f"[staging] {mode}-db OK")
        return EXIT_OK
    except HarnessError:
        print_diagnostics(env)
        raise
    finally:
        teardown(env, keep=args.keep)
        if args.keep:
            print(f"[staging] services dir сохранён: {services_root}")
        else:
            shutil.rmtree(services_parent, ignore_errors=True)


def cmd_fresh_db(args: argparse.Namespace) -> int:
    return _run_cycle_mode("fresh", args)


def cmd_existing_db(args: argparse.Namespace) -> int:
    return _run_cycle_mode("existing", args)


def _get_audit_events(env: dict[str, str]) -> list[dict]:
    """Распарсить структурные AuditEvent-строки из логов master."""
    logs = compose(
        ["logs", "--no-color", "--timestamps", "master"],
        env=env,
        capture=True,
        check=False,
    )
    events: list[dict] = []
    for line in (logs.stdout or "").splitlines():
        if "master.audit" not in line:
            continue
        brace = line.find("{")
        if brace == -1:
            continue
        try:
            payload = json.loads(line[brace:])
        except ValueError:
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def _scheduled_state(env: dict[str, str], service: str) -> dict:
    result = compose(
        [
            "exec",
            "-T",
            "master",
            "python",
            "/fixtures/scheduled_acceptance.py",
            "state",
            "--service",
            service,
            "--db",
            "/data/master.db",
        ],
        env=env,
        capture=True,
    )
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise HarnessError(f"Не удалось разобрать состояние планировщика: {result.stdout!r}")


def _run_scheduled_driver(env: dict[str, str], service: str) -> str:
    result = compose(
        [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "master",
            "python",
            "/fixtures/scheduled_acceptance.py",
            "driver",
            "--service",
            service,
            "--services-path",
            "/services",
            "--db",
            "/data/master.db",
        ],
        env=env,
        capture=True,
    )
    return (result.stdout or "").strip()


def cmd_scheduled(args: argparse.Namespace) -> int:
    import datetime as _dt

    service = "staging-sample"
    services_parent, services_root = prepare_services_copy("scheduled")
    env = mode_env(
        "scheduled",
        services_root=services_root,
        extra={"STAGING_BACKUP_SCHEDULER_POLL_INTERVAL_S": "2"},
    )
    validate_env()
    ensure_docker()
    try:
        teardown(env)
        ensure_network(env)
        print(
            f"[staging] поднимаю стек в режиме scheduled "
            f"(том {env['STAGING_MASTER_DB_VOLUME']}, services={services_root}, cron=* * * * *) ..."
        )
        bring_up(env, build=not args.no_build)
        body = wait_for_readyz(env, timeout_s=args.timeout)
        print(f"[staging] /readyz -> 200: {body}")
        ensure_staging_user(env)

        # Старые снапшоты (20 и 15 дней назад) + BackupRecord: scheduled
        # retention (retention_days=14 из манифеста) должен их удалить.
        seed_result = compose(
            [
                "exec",
                "-T",
                "master",
                "python",
                "/fixtures/scheduled_acceptance.py",
                "seed-old",
                "--service",
                service,
                "--services-path",
                "/services",
                "--db",
                "/data/master.db",
                "--days-ago",
                "20,15",
            ],
            env=env,
            capture=True,
        )
        seed_lines = [line.strip() for line in seed_result.stdout.splitlines() if line.strip()]
        seed_payload = json.loads(seed_lines[-1])
        old_ids = {item["snapshot_id"] for item in seed_payload["old"]}
        print(f"[staging] seed old Kopia snapshots: {sorted(old_ids)}")

        baseline = _scheduled_state(env, service)
        baseline_record_ids = {item["snapshot_id"] for item in baseline["records"]}
        deadline = time.monotonic() + max(float(args.timeout), 120.0)
        new_records: list[dict] = []
        old_deleted = False
        state: dict = baseline
        while time.monotonic() < deadline:
            state = _scheduled_state(env, service)
            kopia_ids = {item["id"] for item in state["kopia"]}
            records_by_id = {item["snapshot_id"]: item for item in state["records"]}
            new_records = [
                item
                for item in state["records"]
                if item["snapshot_id"] not in baseline_record_ids
                and item["status"] == "created"
                and int(item["retention_days"]) == 14
            ]
            old_deleted = all(
                old_id not in kopia_ids
                and records_by_id.get(old_id, {}).get("status") == "deleted"
                for old_id in old_ids
            )
            if new_records and old_deleted:
                break
            time.sleep(2.0)
        else:
            raise HarnessError(
                "Scheduled create+retention не сработали за "
                f"{max(float(args.timeout), 120.0):.0f}s: state={state}"
            )
        new_record = new_records[0]
        new_snapshot_id = new_record["snapshot_id"]
        snap_state = next(
            (item for item in state["kopia"] if item["id"] == new_snapshot_id), None
        )
        if snap_state is None or snap_state["files"] < 1 or snap_state["size"] <= 0:
            raise HarnessError(
                f"Scheduled snapshot пустой/отсутствует: {snap_state!r}"
            )
        print(
            "[staging] scheduled create+retention OK: "
            f"snapshot={new_snapshot_id}, retention_days={new_record['retention_days']}, "
            f"old_deleted={sorted(old_ids)}"
        )
        print(f"[staging] staged {new_snapshot_id} non-empty: {snap_state}")

        # Проверить аудит через штатный лог master.audit.
        audit_events = _get_audit_events(env)
        scheduler_events = [
            event
            for event in audit_events
            if (event.get("principal") or {}).get("username") == "scheduler"
        ]
        actions = {(event.get("action"), event.get("outcome")) for event in scheduler_events}
        if ("backup.create", "ok") not in actions:
            raise HarnessError(f"Нет аудита scheduled backup.create: {audit_events!r}")
        if ("backup.retention", "ok") not in actions:
            raise HarnessError(f"Нет аудита scheduled backup.retention: {audit_events!r}")
        if not any(
            event.get("action") == "backup.create"
            and event.get("object_id") == new_snapshot_id
            for event in scheduler_events
        ):
            raise HarnessError("Аудит backup.create без object_id нового снапшота")
        print(
            f"[staging] audit OK: {len(scheduler_events)} scheduler events "
            f"(backup.create/backup.retention)"
        )

        # Повторные тики в том же окне не должны создавать дубли.
        now = _dt.datetime.now(_dt.timezone.utc)
        sleep_s = min(6.0, max(0.0, 60 - now.second - 3))
        if sleep_s > 0:
            time.sleep(sleep_s)
        state_repeat = _scheduled_state(env, service)
        repeat_new = [
            item
            for item in state_repeat["records"]
            if item["snapshot_id"] not in baseline_record_ids
            and item["status"] == "created"
            and int(item["retention_days"]) == 14
        ]
        if len(repeat_new) != 1:
            raise HarnessError(
                f"Повторные тики создали дубли: {len(repeat_new)} новых записей"
            )
        print("[staging] repeated tick dedupe OK")

        # Рестарт/пропущенный тик: остановить master, пересечь cron-границу,
        # запустить снова — catch-up не должен выполняться.
        records_before_restart = len(state_repeat["records"])
        now = _dt.datetime.now(_dt.timezone.utc)
        wait_to_boundary = max(1.0, 60 - now.second + 5.0)
        print(
            f"[staging] restart/catch-up check: stop master, wait {wait_to_boundary:.1f}s "
            "(cross cron boundary), start again ..."
        )
        compose(["stop", "master"], env=env, capture=True, check=False)
        time.sleep(wait_to_boundary)
        compose(["start", "master"], env=env, capture=True, check=False)
        wait_for_readyz(env, timeout_s=min(float(args.timeout), 90.0))
        time.sleep(6.0)
        state_after_restart = _scheduled_state(env, service)
        if len(state_after_restart["records"]) != records_before_restart:
            raise HarnessError(
                "После рестарта произошёл catch-up: "
                f"records {records_before_restart} -> "
                f"{len(state_after_restart['records'])}"
            )
        print("[staging] restart/catch-up policy OK (no catch-up)")

        # Управляемая инъекция времени: principal=scheduler, lock_timeout_s=0,
        # retention_days из манифеста, дедупликация, catch-up, disabled/deleted/
        # invalid cron.
        compose(["stop", "master"], env=env, capture=True, check=False)
        driver_output = _run_scheduled_driver(env, service)
        print(driver_output)
        print("[staging] scheduled controlled-time driver OK")
        print("[staging] scheduled OK")
        return EXIT_OK
    except HarnessError:
        print_diagnostics(env)
        raise
    finally:
        teardown(env, keep=args.keep)
        if args.keep:
            print(f"[staging] services dir сохранён: {services_root}")
        else:
            shutil.rmtree(services_parent, ignore_errors=True)


def cmd_down(args: argparse.Namespace) -> int:
    env = mode_env(args.mode)
    validate_env()
    ensure_docker()
    teardown(env)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_stack_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--keep",
            action="store_true",
            help="не выполнять teardown после сценария (стек и тома останутся)",
        )
        p.add_argument(
            "--no-build",
            action="store_true",
            help="не пересобирать образ Master (использовать существующий)",
        )
        p.add_argument(
            "--timeout",
            type=int,
            default=int(os.environ.get("STAGING_WAIT_TIMEOUT_S", DEFAULT_TIMEOUT_S)),
            help="таймаут ожидания /readyz в секундах",
        )

    for name, handler in (
        ("smoke", cmd_smoke),
        ("fresh-db", cmd_fresh_db),
        ("existing-db", cmd_existing_db),
    ):
        p = sub.add_parser(name)
        add_stack_args(p)
        p.set_defaults(handler=handler)

    p_scheduled = sub.add_parser("scheduled")
    add_stack_args(p_scheduled)
    p_scheduled.set_defaults(handler=cmd_scheduled)

    p_down = sub.add_parser("down")
    p_down.add_argument(
        "--mode",
        choices=("smoke", "fresh", "existing"),
        default=None,
        help="опционально выбрать том режима (по умолчанию удаляются все staging-тома)",
    )
    p_down.set_defaults(handler=cmd_down)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    load_dotenv(STAGING_DIR / ".env")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except HarnessError as exc:
        print(f"[staging] ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("[staging] interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
