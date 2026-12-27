"""Contract-тесты manager↔bash-скрипты с фейковым ``kopia`` (T2.7, ADR-006 §8).

Запускают **реальные** ``_core/backup/scripts/kopia_backup.sh`` /
``kopia_restore.sh`` и ``KopiaCliGateway`` (create/restore/delete/list/
retention) с фейковым ``kopia`` (``tests/contract/fake_kopia``) впереди
``PATH``. Патча ``subprocess`` нет: все процессы реальные, а фейковый ``kopia``
пишет argv/env каждого вызова в JSONL.

Проверяется:
- единый env-контракт ``build_kopia_env`` для всех операций; унаследованные
  ``KOPIA_*`` не подменяют config; другой host/port реально доходит до скриптов;
- argv соответствует контракту §4.2; пароли отсутствуют в argv/логах/ошибках;
- manifest ID парсится из stdout; невалидный/пустой ID → ``kopia_failed``;
- ненулевой exit/ошибка соединения → типизированный ``KopiaOutcome``;
- зависание → timeout, процесс убит, temp удалён, ``KopiaOutcome.timeout``;
- list/delete/retention используют тот же env/runner и не вызывают
  ``kopia_policy.sh`` (без ``--prune``/``--keep-within``).
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.env_builder import build_kopia_env
from app.services.kopia.gateway import KopiaCliGateway
from app.services.kopia.models import (
    DeleteResult,
    KopiaOutcome,
    KopiaOutcomeKind,
    RestoreResult,
    SnapshotInfo,
)
from app.services.kopia.runner import RunResult, SubprocessRunner

CONTRACT_DIR = Path(__file__).resolve().parent
FAKE_KOPIA = CONTRACT_DIR / "fake_kopia"
SCRIPTS_ROOT = Path(__file__).resolve().parents[3] / "backup" / "scripts"

FIXED_NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
RETENTION_DAYS = 7
CUTOFF = FIXED_NOW - timedelta(days=RETENTION_DAYS)

DEFAULT_HOST = "contract-host"
DEFAULT_PORT = 59999
DEFAULT_USER = "contract-user"
DEFAULT_SERVER_PASSWORD = "contract-server-secret"
DEFAULT_REPOSITORY_PASSWORD = "contract-repo-secret"
DEFAULT_REPOSITORY = "filesystem:/contract-repo"
DEFAULT_MANIFEST_ID = "0123456789abcdef0123456789abcdef"


# ──────────────────────────────────────────────
# Реальный runner-декоратор и harness фейкового kopia
# ──────────────────────────────────────────────


@dataclass
class RecordedCall:
    """Реальный вызов ``SubprocessRunner`` (argv/env/timeout как ушли в процесс)."""

    argv: list[str]
    env: dict[str, str]
    timeout_s: float


class RecordingSubprocessRunner:
    """Прозрачный декоратор реального ``SubprocessRunner``.

    Не мок и не подмена ``subprocess``: запоминает argv/env/timeout и делегирует
    запуск настоящему ``SubprocessRunner`` (реальные bash-скрипты и фейковый
    ``kopia`` в ``PATH``).
    """

    def __init__(self, inner: SubprocessRunner | None = None) -> None:
        self.inner = inner or SubprocessRunner()
        self.calls: list[RecordedCall] = []

    async def run(
        self,
        argv: Any,
        env: Any,
        timeout_s: float,
        cancel_event: Any = None,
        **kwargs: Any,
    ) -> RunResult:
        self.calls.append(
            RecordedCall(
                argv=[str(item) for item in argv],
                env=dict(env or {}),
                timeout_s=float(timeout_s),
            )
        )
        return await self.inner.run(
            argv,
            env,
            timeout_s,
            cancel_event,
            **kwargs,
        )


@dataclass
class FakeKopiaHarness:
    """Пути и журнал фейкового ``kopia`` для текущего теста."""

    bin_dir: Path
    log_file: Path
    tmp_dir: Path

    def records(self) -> list[dict[str, Any]]:
        if not self.log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


@pytest.fixture
def fake_kopia(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeKopiaHarness:
    """Подготовить ``kopia``-symlink впереди PATH, JSONL-журнал и TMPDIR."""
    assert FAKE_KOPIA.is_file(), f"missing fake kopia: {FAKE_KOPIA}"
    if not os.access(FAKE_KOPIA, os.X_OK):
        FAKE_KOPIA.chmod(FAKE_KOPIA.stat().st_mode | 0o111)

    for key in [key for key in os.environ if key.startswith("FAKE_KOPIA_")]:
        monkeypatch.delenv(key, raising=False)

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    os.symlink(FAKE_KOPIA, bin_dir / "kopia")
    log_file = tmp_path / "fake-kopia.jsonl"
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_KOPIA_LOG", str(log_file))
    monkeypatch.setenv("FAKE_KOPIA_MODE", "ok")
    monkeypatch.setenv("TMPDIR", str(run_tmp))

    return FakeKopiaHarness(bin_dir=bin_dir, log_file=log_file, tmp_dir=run_tmp)


def _make_config(tmp_path: Path, **overrides: Any) -> KopiaConnectionConfig:
    services = tmp_path / "services"
    core = tmp_path / "_core"
    (services / "public").mkdir(parents=True, exist_ok=True)
    core.mkdir(exist_ok=True)
    base: dict[str, Any] = {
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "user": DEFAULT_USER,
        "server_password": DEFAULT_SERVER_PASSWORD,
        "repository_password": DEFAULT_REPOSITORY_PASSWORD,
        "repository": DEFAULT_REPOSITORY,
        "scripts_root": SCRIPTS_ROOT,
        "services_root": services,
        "core_root": core,
        "dry_run": False,
        "timeouts": KopiaTimeouts(
            create_s=11,
            restore_s=22,
            delete_s=33,
            retention_s=44,
            lock_timeout_s=1,
        ),
    }
    base.update(overrides)
    return KopiaConnectionConfig(**base)


@pytest.fixture
def source_dir(tmp_path: Path) -> Path:
    source = tmp_path / "services" / "public" / "demo"
    source.mkdir(parents=True, exist_ok=True)
    (source / "app.py").write_text("print('contract')\n", encoding="utf-8")
    return source


def _gateway(
    config: KopiaConnectionConfig,
    *,
    clock: Any = None,
) -> tuple[KopiaCliGateway, RecordingSubprocessRunner]:
    runner = RecordingSubprocessRunner()
    gateway = KopiaCliGateway(config, runner=runner, clock=clock)
    return gateway, runner


def _secrets(config: KopiaConnectionConfig) -> set[str]:
    return {
        secret
        for secret in (config.server_password, config.repository_password)
        if secret
    }


def _assert_no_secret_in_argv(argv: list[str], config: KopiaConnectionConfig) -> None:
    joined = " ".join(str(item) for item in argv)
    for secret in _secrets(config):
        assert secret not in joined, "password leaked into argv"


def _assert_fake_env(
    record: dict[str, Any],
    config: KopiaConnectionConfig,
    *,
    script: bool,
) -> None:
    """Проверить фактический env дочернего процесса по единому контракту."""
    expected = build_kopia_env(config)
    actual = {
        key: value
        for key, value in record["env"].items()
        if key.startswith("KOPIA_")
    }
    for key, value in expected.items():
        assert actual.get(key) == value, (
            f"{key}: expected {value!r}, got {actual.get(key)!r}"
        )
    allowed = set(expected)
    if script:
        # bash-скрипты транслируют server password в KOPIA_PASSWORD для CLI.
        allowed.add("KOPIA_PASSWORD")
    assert set(actual) == allowed, (
        f"unexpected KOPIA_* env keys: {sorted(set(actual) - allowed)}"
    )
    if script:
        assert actual["KOPIA_PASSWORD"] == expected["KOPIA_SERVER_PASSWORD"]
    assert record["program"] == "kopia"
    _assert_no_secret_in_argv(record["argv"], config)


def _assert_no_secrets_in_logs(caplog: pytest.LogCaptureFixture, config) -> None:
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    for secret in _secrets(config):
        assert secret not in log_text


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            content = stat_path.read_text(encoding="utf-8", errors="replace")
            state = content.rsplit(")", 1)[1].strip().split()[0]
            if state == "Z":
                return False
        except (OSError, IndexError):
            return False
    return True


def _wait_process_gone(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


# ──────────────────────────────────────────────
# create / restore: реальные скрипты
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_real_script_env_argv_manifest_and_cleanup(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    caplog: pytest.LogCaptureFixture,
):
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    with caplog.at_level(logging.DEBUG):
        outcome = await gateway.create_snapshot(
            "demo", source_dir, tags={"env": "prod", "tier": "1"}
        )

    assert outcome.is_ok
    assert isinstance(outcome.value, SnapshotInfo)
    assert outcome.value.snapshot_id == DEFAULT_MANIFEST_ID
    assert outcome.value.service == "demo"

    # Контракт §4.2: bash kopia_backup.sh --source ... --service ... --tags ...
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.argv == [
        "bash",
        str(SCRIPTS_ROOT / "kopia_backup.sh"),
        "--source",
        str(source_dir),
        "--service",
        "demo",
        "--tags",
        "env:prod,tier:1",
    ]
    assert call.env == build_kopia_env(config)
    assert call.timeout_s == 11
    _assert_no_secret_in_argv(call.argv, config)

    records = fake_kopia.records()
    assert len(records) == 2
    status_record, create_record = records
    assert status_record["args"] == ["repository", "status"]
    create_args = create_record["args"]
    assert create_args[:2] == ["snapshot", "create"]
    assert "--host" not in create_args
    override_args = [
        arg for arg in create_args if arg.startswith("--override-source=")
    ]
    assert override_args == [
        f"--override-source={DEFAULT_USER}@demo:{source_dir}"
    ]
    assert "--json" in create_args
    tags = [
        create_args[index + 1]
        for index, item in enumerate(create_args)
        if item == "--tag"
    ]
    assert tags == ["env:prod", "tier:1"]
    staging = [
        arg
        for arg in create_args
        if arg.startswith(str(fake_kopia.tmp_dir))
    ]
    assert len(staging) == 1
    assert Path(staging[0]).name == "fs"
    assert Path(staging[0]).parent.name.startswith("tmp.")

    for record in records:
        _assert_fake_env(record, config, script=True)

    # Temp/staging-каталог удалён после успешного завершения.
    assert list(fake_kopia.tmp_dir.iterdir()) == []
    _assert_no_secrets_in_logs(caplog, config)
    assert all(secret not in (outcome.reason or "") for secret in _secrets(config))


@pytest.mark.parametrize(
    "force, expect_no_db",
    [(False, True), (True, False)],
)
@pytest.mark.asyncio
async def test_restore_real_script_env_argv_and_target(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    force: bool,
    expect_no_db: bool,
):
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)
    target = tmp_path / f"restore-target-{force}"

    outcome = await gateway.restore_snapshot(
        DEFAULT_MANIFEST_ID,
        target,
        service="demo",
        force=force,
    )

    assert outcome.is_ok
    assert isinstance(outcome.value, RestoreResult)
    assert outcome.value.snapshot_id == DEFAULT_MANIFEST_ID
    assert outcome.value.service == "demo"
    assert outcome.value.target == str(target)
    assert outcome.value.used_db_restore is force
    assert (target / "fake-restore-marker.txt").read_text(
        encoding="utf-8"
    ).strip() == DEFAULT_MANIFEST_ID

    expected_argv = [
        "bash",
        str(SCRIPTS_ROOT / "kopia_restore.sh"),
        "--manifest",
        DEFAULT_MANIFEST_ID,
        "--target",
        str(target),
    ]
    if expect_no_db:
        expected_argv.append("--no-db")
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.argv == expected_argv
    assert call.env == build_kopia_env(config)
    assert call.timeout_s == 22
    _assert_no_secret_in_argv(call.argv, config)

    records = fake_kopia.records()
    assert [record["args"] for record in records] == [
        ["repository", "status"],
        ["restore", DEFAULT_MANIFEST_ID, str(target)],
    ]
    for record in records:
        _assert_fake_env(record, config, script=True)


@pytest.mark.parametrize("manifest_id", ["", "not-a-valid-id", "k-bad", "unknown"])
@pytest.mark.asyncio
async def test_invalid_or_empty_manifest_id_returns_kopia_failed(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
    manifest_id: str,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "invalid_manifest")
    monkeypatch.setenv("FAKE_KOPIA_MANIFEST_ID", manifest_id)
    config = _make_config(tmp_path)
    gateway, _runner = _gateway(config)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert "manifest id" in (outcome.reason or "").lower()
    # Скрипт не создал валидный ID и завершился ошибкой до echo в stdout.
    assert all(
        record["args"][:2] != ["snapshot", "delete"]
        for record in fake_kopia.records()
    )


# ──────────────────────────────────────────────
# Негативные сценарии: exit/timeout/connection/redaction
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_nonzero_exit_returns_typed_outcome(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "fail")
    monkeypatch.setenv("FAKE_KOPIA_FAIL_COMMAND", "snapshot create")
    monkeypatch.setenv("FAKE_KOPIA_EXIT", "7")
    monkeypatch.setenv("FAKE_KOPIA_STDERR", "simulated snapshot failure")
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert outcome.returncode == 1  # скрипт завершается с exit 1
    assert "failed" in (outcome.reason or "").lower()
    assert "simulated snapshot failure" in (outcome.stderr_tail or "")
    assert runner.calls[0].timeout_s == 11


@pytest.mark.asyncio
async def test_restore_nonzero_exit_returns_typed_outcome(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "fail")
    monkeypatch.setenv("FAKE_KOPIA_FAIL_COMMAND", "restore")
    monkeypatch.setenv("FAKE_KOPIA_EXIT", "7")
    monkeypatch.setenv("FAKE_KOPIA_STDERR", "simulated restore failure")
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    outcome = await gateway.restore_snapshot(
        DEFAULT_MANIFEST_ID, tmp_path / "restore-target", service="demo"
    )

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert outcome.returncode == 1
    assert "restore failed" in (outcome.reason or "").lower()
    assert "simulated restore failure" in (outcome.stderr_tail or "")
    assert runner.calls[0].timeout_s == 22


@pytest.mark.asyncio
async def test_direct_delete_nonzero_exit_preserves_returncode_typed(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "fail")
    monkeypatch.setenv("FAKE_KOPIA_FAIL_COMMAND", "snapshot delete")
    monkeypatch.setenv("FAKE_KOPIA_EXIT", "7")
    monkeypatch.setenv("FAKE_KOPIA_STDERR", "forced delete failure")
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    outcome = await gateway.delete_snapshot("kFakeList1")

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert outcome.returncode == 7
    assert "forced delete failure" in (outcome.stderr_tail or "")
    assert runner.calls[0].timeout_s == 33
    _assert_no_secret_in_argv(runner.calls[0].argv, config)


@pytest.mark.asyncio
async def test_connection_error_maps_to_kopia_unavailable_typed(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "connection_error")
    config = _make_config(tmp_path)
    gateway, _runner = _gateway(config)

    created = await gateway.create_snapshot("demo", source_dir)
    listed = await gateway.list_snapshots("demo")

    for outcome in (created, listed):
        assert isinstance(outcome, KopiaOutcome)
        assert outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
        assert outcome.value is None
        assert "unavailable" in (outcome.reason or "").lower()
        for secret in _secrets(config):
            assert secret not in (outcome.reason or "")
            assert secret not in (outcome.stderr_tail or "")


@pytest.mark.asyncio
async def test_timeout_kills_process_cleans_temp_and_returns_timeout_outcome(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "hang")
    monkeypatch.setenv("FAKE_KOPIA_HANG_SECONDS", "30")
    config = _make_config(
        tmp_path,
        timeouts=KopiaTimeouts(
            create_s=1.0,
            restore_s=1.0,
            delete_s=1.0,
            retention_s=1.0,
            lock_timeout_s=1,
        ),
    )
    gateway, runner = _gateway(config)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.TIMEOUT
    assert outcome.value is None
    assert "timed out" in (outcome.reason or "").lower()
    assert outcome.duration_s < 5.0
    assert runner.calls[0].timeout_s == 1.0

    records = fake_kopia.records()
    assert records[-1]["args"][:2] == ["snapshot", "create"]
    pid = int(records[-1]["pid"])
    assert _wait_process_gone(pid), "hanging fake kopia process was not killed"

    staging = [
        arg for arg in records[-1]["args"] if arg.startswith(str(fake_kopia.tmp_dir))
    ]
    assert len(staging) == 1
    assert not Path(staging[0]).exists()
    assert list(fake_kopia.tmp_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_secrets_absent_from_argv_logs_and_errors(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "secret_leak")
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    with caplog.at_level(logging.DEBUG):
        script_outcome = await gateway.create_snapshot("demo", source_dir)
        direct_outcome = await gateway.list_snapshots("demo")

    for outcome in (script_outcome, direct_outcome):
        assert isinstance(outcome, KopiaOutcome)
        assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED or (
            outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
        )
        if outcome is direct_outcome:
            assert "***" in (outcome.stderr_tail or "")
        for secret in _secrets(config):
            assert secret not in (outcome.reason or "")
            assert secret not in (outcome.stderr_tail or "")

    _assert_no_secrets_in_logs(caplog, config)
    for call in runner.calls:
        _assert_no_secret_in_argv(call.argv, config)
    for record in fake_kopia.records():
        _assert_no_secret_in_argv(record["argv"], config)


# ──────────────────────────────────────────────
# host/port из config доходят до скриптов; env не читается в обход config
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_configured_host_port_reach_scripts_and_override_inherited_env(
    tmp_path: Path,
    source_dir: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("KOPIA_HOST", "inherited-evil")
    monkeypatch.setenv("KOPIA_PORT", "1")
    monkeypatch.setenv("KOPIA_USER", "inherited-user")
    monkeypatch.setenv("KOPIA_SERVER_PASSWORD", "inherited-server-password")
    monkeypatch.setenv("KOPIA_REPOSITORY_PASSWORD", "inherited-repo-password")
    monkeypatch.setenv("KOPIA_REPOSITORY", "inherited-repository")

    config = _make_config(
        tmp_path,
        host="other-host",
        port=59999,
        user="other-user",
        server_password="fresh-server-password",
        repository_password="fresh-repo-password",
        repository="filesystem:/fresh-repo",
    )
    gateway, _runner = _gateway(config)

    created = await gateway.create_snapshot("demo", source_dir)
    restored = await gateway.restore_snapshot(
        DEFAULT_MANIFEST_ID, tmp_path / "restore-target", service="demo"
    )
    assert created.is_ok and restored.is_ok

    records = fake_kopia.records()
    status_records = [
        record for record in records if record["args"][:2] == ["repository", "status"]
    ]
    assert len(status_records) == 2
    for record in status_records:
        assert record["args"] == ["repository", "status"]

    expected_env = build_kopia_env(config)
    assert expected_env == {
        "KOPIA_HOST": "other-host",
        "KOPIA_PORT": "59999",
        "KOPIA_USER": "other-user",
        "KOPIA_SERVER_PASSWORD": "fresh-server-password",
        "KOPIA_REPOSITORY_PASSWORD": "fresh-repo-password",
        "KOPIA_PASSWORD": "fresh-server-password",
        "KOPIA_REPOSITORY": "filesystem:/fresh-repo",
    }
    for record in records:
        _assert_fake_env(record, config, script=True)
        kopia_env = {
            key: value
            for key, value in record["env"].items()
            if key.startswith("KOPIA_")
        }
        assert "inherited" not in json.dumps(kopia_env)
        assert "inherited-evil" not in json.dumps(record["env"])
        assert "inherited-server-password" not in json.dumps(record["env"])
        assert "inherited-repo-password" not in json.dumps(record["env"])


# ──────────────────────────────────────────────
# list / delete / retention: тот же env/runner, без kopia_policy.sh
# ──────────────────────────────────────────────


def _assert_direct_kopia_argv(
    argv: list[str],
    config: KopiaConnectionConfig,
) -> None:
    assert argv[0] == "kopia", f"expected direct kopia CLI, got {argv!r}"
    joined = " ".join(argv).lower()
    assert "kopia_policy" not in joined
    assert "--prune" not in joined
    assert "--keep-within" not in joined
    _assert_no_secret_in_argv(argv, config)


@pytest.mark.asyncio
async def test_list_and_delete_use_same_env_runner_and_no_policy_script(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
):
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config)

    listed = await gateway.list_snapshots("demo")
    deleted = await gateway.delete_snapshot("kFakeList1")

    assert listed.is_ok and isinstance(listed.value, list)
    assert len(listed.value) == 1
    assert listed.value[0].snapshot_id == "kFakeList1"
    assert listed.value[0].service == "demo"

    assert deleted.is_ok
    assert isinstance(deleted.value, DeleteResult)
    assert deleted.value.snapshot_id == "kFakeList1"
    assert deleted.value.already_deleted is False

    expected_env = build_kopia_env(config)
    expected_list_argv = [
        "kopia",
        "snapshot",
        "list",
        "--all",
        "--json",
    ]
    expected_delete_argv = [
        "kopia",
        "snapshot",
        "delete",
        "kFakeList1",
        "--delete",
    ]
    assert [call.argv for call in runner.calls] == [
        expected_list_argv,
        expected_delete_argv,
    ]
    assert [call.env for call in runner.calls] == [expected_env, expected_env]
    assert [call.timeout_s for call in runner.calls] == [33, 33]

    for call in runner.calls:
        _assert_direct_kopia_argv(call.argv, config)

    records = fake_kopia.records()
    assert [record["args"] for record in records] == [
        expected_list_argv[1:],
        expected_delete_argv[1:],
    ]
    for record in records:
        _assert_fake_env(record, config, script=False)
        assert record["args"][0] == "snapshot"
        assert "policy" not in " ".join(record["args"]).lower()
        assert "--prune" not in record["argv"]
        assert "--keep-within" not in record["argv"]


@pytest.mark.asyncio
async def test_retention_uses_list_delete_runner_env_and_no_policy_script(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    snapshots_payload = [
        {
            "id": "kOld1",
            "host": "demo",
            "startTime": "2026-12-01T00:00:00Z",
            "size_bytes": 10,
        },
        {
            "id": "kOld2",
            "host": "demo",
            "startTime": "2026-12-10T00:00:00Z",
            "size_bytes": 20,
        },
        {
            "id": "kNew1",
            "host": "demo",
            "startTime": "2026-12-26T00:00:00Z",
            "size_bytes": 30,
        },
    ]
    monkeypatch.setenv(
        "FAKE_KOPIA_SNAPSHOTS_JSON", json.dumps(snapshots_payload)
    )
    config = _make_config(tmp_path)
    gateway, runner = _gateway(config, clock=lambda: FIXED_NOW)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.service == "demo"
    assert report.deleted_ids == ("kOld1", "kOld2")
    assert report.kept_ids == ("kNew1",)
    assert report.failed_ids == ()
    assert report.cutoff == CUTOFF

    expected_env = build_kopia_env(config)
    expected_argvs = [
        ["kopia", "snapshot", "list", "--all", "--json"],
        ["kopia", "snapshot", "delete", "kOld1", "--delete"],
        ["kopia", "snapshot", "delete", "kOld2", "--delete"],
    ]
    assert [call.argv for call in runner.calls] == expected_argvs
    assert [call.env for call in runner.calls] == [expected_env] * 3
    # retention list/delete используют timeout retention_s, не delete_s.
    assert [call.timeout_s for call in runner.calls] == [44, 44, 44]
    for call in runner.calls:
        _assert_direct_kopia_argv(call.argv, config)

    records = fake_kopia.records()
    assert [record["args"] for record in records] == [
        argv[1:] for argv in expected_argvs
    ]
    for record in records:
        _assert_fake_env(record, config, script=False)
        assert "policy" not in " ".join(record["args"]).lower()
        assert "--prune" not in record["argv"]
        assert "--keep-within" not in record["argv"]


@pytest.mark.asyncio
async def test_retention_delete_failure_returns_typed_outcome_with_report(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    snapshots_payload = [
        {"id": "kOld1", "host": "demo", "startTime": "2026-12-01T00:00:00Z"},
        {"id": "kOld2", "host": "demo", "startTime": "2026-12-10T00:00:00Z"},
        {"id": "kNew1", "host": "demo", "startTime": "2026-12-26T00:00:00Z"},
    ]
    monkeypatch.setenv(
        "FAKE_KOPIA_SNAPSHOTS_JSON", json.dumps(snapshots_payload)
    )
    monkeypatch.setenv("FAKE_KOPIA_MODE", "fail")
    monkeypatch.setenv("FAKE_KOPIA_FAIL_COMMAND", "snapshot delete")
    monkeypatch.setenv("FAKE_KOPIA_EXIT", "7")
    monkeypatch.setenv("FAKE_KOPIA_STDERR", "simulated retention delete failure")
    config = _make_config(tmp_path)
    gateway, _runner = _gateway(config, clock=lambda: FIXED_NOW)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert isinstance(outcome, KopiaOutcome)
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.returncode == 7
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ()
    assert report.failed_ids == ("kOld1", "kOld2")
    assert report.kept_ids == ("kNew1",)
    assert "simulated retention delete failure" in (outcome.stderr_tail or "")


@pytest.mark.asyncio
async def test_delete_missing_snapshot_is_idempotent_snapshot_deleted(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_KOPIA_MODE", "not_found")
    config = _make_config(tmp_path)
    gateway, _runner = _gateway(config)

    outcome = await gateway.delete_snapshot("kFakeList1")

    assert outcome.kind == KopiaOutcomeKind.SNAPSHOT_DELETED
    assert isinstance(outcome.value, DeleteResult)
    assert outcome.value.already_deleted is True


@pytest.mark.asyncio
async def test_env_omits_repository_when_not_configured(
    tmp_path: Path,
    fake_kopia: FakeKopiaHarness,
):
    config = _make_config(tmp_path, repository=None)
    gateway, runner = _gateway(config)

    listed = await gateway.list_snapshots("demo")

    assert listed.is_ok
    expected_env = build_kopia_env(config)
    assert "KOPIA_REPOSITORY" not in expected_env
    assert runner.calls[0].env == expected_env
    assert runner.calls[0].env == {
        "KOPIA_HOST": DEFAULT_HOST,
        "KOPIA_PORT": str(DEFAULT_PORT),
        "KOPIA_USER": DEFAULT_USER,
        "KOPIA_SERVER_PASSWORD": DEFAULT_SERVER_PASSWORD,
        "KOPIA_REPOSITORY_PASSWORD": DEFAULT_REPOSITORY_PASSWORD,
        "KOPIA_PASSWORD": DEFAULT_SERVER_PASSWORD,
    }
    records = fake_kopia.records()
    assert len(records) == 1
    _assert_fake_env(records[0], config, script=False)
    assert "KOPIA_REPOSITORY" not in records[0]["env"]
