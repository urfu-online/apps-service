"""Тесты ``KopiaCliGateway``/``SubprocessRunner``/``KopiaEnvBuilder`` (T2.2).

Покрывают:
- единый env/argv для create/restore/delete/list и отсутствие секретов в argv;
- строгий manifest ID (``^k[0-9a-zA-Z]+$``), никакого ``unknown``;
- ``source_not_found``/``source_empty``/``not_configured`` и dry-run;
- timeout/cancel (kill process group), обязательный timeout, redaction;
- прохождение другого host/port из конфига до скриптов (fake kopia).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.env_builder import (
    DELETE,
    LIST,
    RESTORE,
    build_argv,
    build_kopia_env,
    redact_text,
)
from app.services.kopia.gateway import (
    KopiaCliGateway,
    KopiaGateway,
    is_valid_snapshot_id,
    parse_manifest_id,
)
from app.services.kopia.models import (
    DeleteResult,
    KopiaOutcomeKind,
    RestoreResult,
    SnapshotInfo,
)
from app.services.kopia.runner import RunResult, SubprocessRunner


# ──────────────────────────────────────────────
# Fakes/fixtures
# ──────────────────────────────────────────────


@dataclass
class _RecordedCall:
    argv: list[str]
    env: dict[str, str]
    timeout_s: float
    cancel_event: object


class _RecordingRunner:
    """Fake runner: возвращает заранее заданные RunResult и пишет вызовы."""

    def __init__(self, *results: RunResult):
        self.calls: list[_RecordedCall] = []
        self._results = list(results)

    async def run(self, argv, env, timeout_s, cancel_event=None):
        self.calls.append(
            _RecordedCall(
                argv=[str(a) for a in argv],
                env=dict(env) if env is not None else {},
                timeout_s=float(timeout_s),
                cancel_event=cancel_event,
            )
        )
        if not self._results:
            return RunResult(
                argv=tuple(str(a) for a in argv),
                returncode=0,
                stdout="",
                stderr_tail="",
                duration_s=0.01,
            )
        return self._results.pop(0)


def _ok_result(stdout: str = "", stderr: str = "") -> RunResult:
    return RunResult(
        argv=("kopia",),
        returncode=0,
        stdout=stdout,
        stderr_tail=stderr,
        duration_s=0.05,
    )


def _fail_result(returncode: int = 1, stderr: str = "") -> RunResult:
    return RunResult(
        argv=("kopia",),
        returncode=returncode,
        stdout="",
        stderr_tail=stderr,
        duration_s=0.05,
    )


def _make_config(tmp_path: Path, **overrides) -> KopiaConnectionConfig:
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in ("kopia_backup.sh", "kopia_restore.sh"):
        (scripts / name).write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    services = tmp_path / "services"
    core = tmp_path / "_core"
    (services / "public").mkdir(parents=True, exist_ok=True)
    core.mkdir(exist_ok=True)
    base = dict(
        host="kopia-test",
        port=51516,
        user="kopia-user",
        server_password="server-secret",
        repository_password="repo-secret",
        repository="filesystem:/repo",
        scripts_root=scripts,
        services_root=services,
        core_root=core,
        dry_run=False,
        timeouts=KopiaTimeouts(
            create_s=11,
            restore_s=22,
            delete_s=33,
            retention_s=44,
            lock_timeout_s=2,
        ),
    )
    base.update(overrides)
    return KopiaConnectionConfig(**base)


@pytest.fixture
def source_dir(tmp_path) -> Path:
    source = tmp_path / "services" / "public" / "demo"
    source.mkdir(parents=True, exist_ok=True)
    (source / "app.py").write_text("print('ok')\n", encoding="utf-8")
    return source


# ──────────────────────────────────────────────
# create / strict manifest ID
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_parses_manifest_id_from_last_stdout_line(tmp_path, source_dir):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result("diagnostic line\nkAbC123\n"))
    gateway = KopiaCliGateway(config, runner=runner)
    assert isinstance(gateway, KopiaGateway)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert outcome.is_ok
    assert isinstance(outcome.value, SnapshotInfo)
    assert outcome.value.snapshot_id == "kAbC123"
    assert outcome.value.service == "demo"
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.env == build_kopia_env(config)
    assert call.timeout_s == 11
    assert call.argv[:2] == ["bash", str(config.scripts_root / "kopia_backup.sh")]
    assert "--source" in call.argv and str(source_dir) in call.argv
    assert "--service" in call.argv and "demo" in call.argv
    assert "repo-secret" not in " ".join(call.argv)
    assert "server-secret" not in " ".join(call.argv)


@pytest.mark.asyncio
async def test_create_tags_are_passed_without_secrets(tmp_path, source_dir):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result("kTag123\n"))
    gateway = KopiaCliGateway(config, runner=runner)

    outcome = await gateway.create_snapshot(
        "demo", source_dir, tags={"env": "prod", "tier": "1"}
    )

    assert outcome.is_ok
    argv = runner.calls[0].argv
    tags_index = argv.index("--tags")
    assert argv[tags_index + 1] == "env:prod,tier:1"
    assert "repo-secret" not in argv


@pytest.mark.parametrize(
    "stdout",
    [
        "unknown\n",
        "Created snapshot with manifest ID: k123\n",
        "k-123\n",
        "k123 extra\n",
        "\n\n",
        "null\n",
        "K123\n",
    ],
)
@pytest.mark.asyncio
async def test_create_rejects_invalid_manifest_id(tmp_path, source_dir, stdout):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result(stdout))
    gateway = KopiaCliGateway(config, runner=runner)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert "manifest ID" in (outcome.reason or "")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("k123\n", "k123"),
        ("log\nkAbC099\n", "kAbC099"),
        ("unknown", None),
        ("Created snapshot with manifest ID: k1", None),
        ("k-1", None),
        ("", None),
    ],
)
def test_parse_manifest_id_is_strict(raw, expected):
    assert parse_manifest_id(raw) == expected


def test_is_valid_snapshot_id_strict():
    assert is_valid_snapshot_id("k1") is True
    assert is_valid_snapshot_id("kABC123") is True
    assert is_valid_snapshot_id("0123456789abcdef0123456789abcdef") is True
    assert is_valid_snapshot_id("unknown") is False
    assert is_valid_snapshot_id("x123") is False
    assert is_valid_snapshot_id("0123456789abcdef") is False
    assert is_valid_snapshot_id(None) is False
    assert is_valid_snapshot_id("") is False


# ──────────────────────────────────────────────
# not_configured / dry-run / source validation
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_real_operations_not_configured_without_password(tmp_path, source_dir):
    config = _make_config(
        tmp_path,
        repository_password="",
        server_password="",
    )
    runner = _RecordingRunner()
    gateway = KopiaCliGateway(config, runner=runner)

    create = await gateway.create_snapshot("demo", source_dir)
    restore = await gateway.restore_snapshot("k123", tmp_path / "restore")
    delete = await gateway.delete_snapshot("k123")
    list_outcome = await gateway.list_snapshots("demo")

    assert [c.kind for c in (create, restore, delete, list_outcome)] == [
        KopiaOutcomeKind.NOT_CONFIGURED
    ] * 4
    assert runner.calls == []


@pytest.mark.asyncio
async def test_dry_run_allows_empty_password_and_uses_same_builder(tmp_path, source_dir):
    config = _make_config(
        tmp_path,
        repository_password="",
        server_password="",
        dry_run=True,
    )
    runner = _RecordingRunner()
    gateway = KopiaCliGateway(config, runner=runner)

    created = await gateway.create_snapshot("demo", source_dir)
    assert created.is_ok
    assert isinstance(created.value, SnapshotInfo)
    assert created.value.snapshot_id == "dry-run"
    assert runner.calls == []

    preview = await gateway.dry_run_snapshot("demo", source_path=source_dir)
    assert preview.is_ok
    value = preview.value
    assert value["dry_run"] is True
    expected_argv = build_argv(
        "create", config, source=source_dir, service="demo"
    )
    assert value["argv"] == expected_argv
    assert value["command"] == " ".join(expected_argv)
    assert "--source" in value["command"]
    assert "--service" in value["command"]
    assert "repo-secret" not in value["command"]
    assert value["kopia_repository"] == "filesystem:/repo"


@pytest.mark.asyncio
async def test_create_source_missing_and_empty_return_typed_errors(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner()
    gateway = KopiaCliGateway(config, runner=runner)

    missing = tmp_path / "services" / "public" / "does-not-exist"
    outcome_missing = await gateway.create_snapshot("does-not-exist", missing)
    assert outcome_missing.kind == KopiaOutcomeKind.SOURCE_NOT_FOUND
    assert outcome_missing.value is None

    empty = tmp_path / "services" / "public" / "empty"
    empty.mkdir(parents=True)
    outcome_empty = await gateway.create_snapshot("empty", empty)
    assert outcome_empty.kind == KopiaOutcomeKind.SOURCE_EMPTY

    only_dirs = tmp_path / "services" / "public" / "only-dirs"
    (only_dirs / "sub").mkdir(parents=True)
    outcome_dirs = await gateway.create_snapshot("only-dirs", only_dirs)
    assert outcome_dirs.kind == KopiaOutcomeKind.SOURCE_EMPTY
    assert runner.calls == []


# ──────────────────────────────────────────────
# единый env/argv для всех операций
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_all_operations_use_single_env_builder_and_no_secret_argv(
    tmp_path, source_dir
):
    config = _make_config(tmp_path)
    snapshots_json = json.dumps(
        [
            {
                "id": "kList123",
                "host": "demo",
                "startTime": "2026-01-02T03:04:05Z",
                "stats": {"totalFileSize": 512},
            }
        ]
    )
    runner = _RecordingRunner(
        _ok_result("kCreate123\n"),
        _ok_result("target"),
        _ok_result(""),
        _ok_result(snapshots_json),
    )
    gateway = KopiaCliGateway(config, runner=runner)

    create = await gateway.create_snapshot("demo", source_dir)
    restore = await gateway.restore_snapshot(
        "kCreate123", tmp_path / "services" / "public" / "demo" / "restore"
    )
    delete = await gateway.delete_snapshot("kCreate123")
    list_outcome = await gateway.list_snapshots("demo")

    assert create.is_ok and restore.is_ok and delete.is_ok and list_outcome.is_ok
    assert len(runner.calls) == 4

    expected_env = build_kopia_env(config)
    assert expected_env["KOPIA_HOST"] == "kopia-test"
    assert expected_env["KOPIA_PORT"] == "51516"
    assert expected_env["KOPIA_USER"] == "kopia-user"
    assert expected_env["KOPIA_SERVER_PASSWORD"] == "server-secret"
    assert expected_env["KOPIA_REPOSITORY_PASSWORD"] == "repo-secret"
    assert expected_env["KOPIA_REPOSITORY"] == "filesystem:/repo"

    for call in runner.calls:
        assert call.env == expected_env
        joined = " ".join(call.argv)
        assert "server-secret" not in joined
        assert "repo-secret" not in joined

    assert [c.timeout_s for c in runner.calls] == [11, 22, 33, 33]

    create_argv = runner.calls[0].argv
    assert create_argv[:2] == ["bash", str(config.scripts_root / "kopia_backup.sh")]
    assert create_argv[2:] == [
        "--source",
        str(source_dir),
        "--service",
        "demo",
    ]

    restore_argv = runner.calls[1].argv
    assert restore_argv[:4] == [
        "bash",
        str(config.scripts_root / "kopia_restore.sh"),
        "--manifest",
        "kCreate123",
    ]
    assert "--target" in restore_argv
    assert "--no-db" in restore_argv  # force=False по умолчанию

    delete_argv = runner.calls[2].argv
    assert delete_argv == [
        "kopia",
        "snapshot",
        "delete",
        "kCreate123",
        "--delete",
    ]
    # Подключение к server — через client config/KOPIA_PASSWORD в env,
    # без неподдерживаемых snapshot-командами флагов --address/--username.
    assert "--address=http://kopia-test:51516" not in delete_argv
    assert "--username=kopia-user" not in delete_argv

    list_argv = runner.calls[3].argv
    assert list_argv == [
        "kopia",
        "snapshot",
        "list",
        "--all",
        "--json",
    ]
    assert "--host" not in list_argv

    infos = list_outcome.value
    assert infos is not None and len(infos) == 1
    info = infos[0]
    assert info.snapshot_id == "kList123"
    assert info.service == "demo"
    assert info.size_bytes == 512
    assert info.timestamp.year == 2026

    restored = restore.value
    assert isinstance(restored, RestoreResult)
    assert restored.snapshot_id == "kCreate123"
    assert restored.target.endswith("restore")
    assert restored.used_db_restore is False

    deleted = delete.value
    assert isinstance(deleted, DeleteResult)
    assert deleted.snapshot_id == "kCreate123"
    assert deleted.already_deleted is False


@pytest.mark.asyncio
async def test_restore_force_controls_no_db_flag(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result(), _ok_result())
    gateway = KopiaCliGateway(config, runner=runner)

    without_db = await gateway.restore_snapshot(
        "k123", tmp_path / "target", force=False
    )
    with_db = await gateway.restore_snapshot(
        "k123", tmp_path / "target", force=True, service="demo"
    )

    assert "--no-db" in runner.calls[0].argv
    assert "--no-db" not in runner.calls[1].argv
    assert without_db.is_ok and without_db.value.used_db_restore is False
    assert with_db.is_ok and with_db.value.used_db_restore is True
    assert with_db.value.service == "demo"


@pytest.mark.asyncio
async def test_restore_and_delete_invalid_id_fail_without_runner(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner()
    gateway = KopiaCliGateway(config, runner=runner)

    restore = await gateway.restore_snapshot("unknown", tmp_path / "target")
    delete = await gateway.delete_snapshot("unknown")

    assert restore.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert delete.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert runner.calls == []


# ──────────────────────────────────────────────
# timeout / cancel / redaction / failures
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_timeout_and_cancel_are_typed_outcomes(tmp_path, source_dir):
    config = _make_config(tmp_path)
    timed_out = RunResult(
        argv=("bash",),
        returncode=-15,
        stdout="",
        stderr_tail="password repo-secret leaked",
        duration_s=11.0,
        timed_out=True,
    )
    cancelled = RunResult(
        argv=("bash",),
        returncode=None,
        stdout="",
        stderr_tail="",
        duration_s=1.0,
        cancelled=True,
    )
    runner = _RecordingRunner(timed_out, cancelled)
    gateway = KopiaCliGateway(config, runner=runner)
    event = asyncio.Event()
    ctx = SimpleNamespace(cancel_event=event)

    timeout_outcome = await gateway.create_snapshot(
        "demo", source_dir, ctx=ctx
    )
    cancel_outcome = await gateway.create_snapshot(
        "demo", source_dir, ctx=ctx
    )

    assert timeout_outcome.kind == KopiaOutcomeKind.TIMEOUT
    assert timeout_outcome.returncode == -15
    assert "timed out" in (timeout_outcome.reason or "")
    assert "repo-secret" not in (timeout_outcome.stderr_tail or "")
    assert "***" in (timeout_outcome.stderr_tail or "")
    assert cancel_outcome.kind == KopiaOutcomeKind.CANCELLED
    assert all(call.cancel_event is event for call in runner.calls)
    assert all(call.timeout_s == 11 for call in runner.calls)


@pytest.mark.asyncio
async def test_failure_redacts_secrets_from_reason_stderr_and_logs(
    tmp_path, source_dir, caplog
):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(
        _fail_result(
            1,
            "fatal: auth failed server-secret and repo-secret permission denied",
        )
    )
    gateway = KopiaCliGateway(config, runner=runner)

    with caplog.at_level(logging.INFO):
        outcome = await gateway.create_snapshot("demo", source_dir)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert outcome.value is None
    assert outcome.returncode == 1
    assert "server-secret" not in (outcome.reason or "")
    assert "repo-secret" not in (outcome.reason or "")
    assert "server-secret" not in (outcome.stderr_tail or "")
    assert "repo-secret" not in (outcome.stderr_tail or "")
    assert "permission denied" in (outcome.stderr_tail or "")
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "server-secret" not in log_text
    assert "repo-secret" not in log_text


@pytest.mark.asyncio
async def test_connection_error_maps_to_kopia_unavailable(tmp_path, source_dir):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_fail_result(1, "Cannot connect to Kopia server"))
    gateway = KopiaCliGateway(config, runner=runner)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
    assert "connect" in (outcome.reason or "").lower()


@pytest.mark.asyncio
async def test_delete_missing_snapshot_is_idempotent_snapshot_deleted(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_fail_result(1, "manifest not found: k123"))
    gateway = KopiaCliGateway(config, runner=runner)

    outcome = await gateway.delete_snapshot("k123")

    assert outcome.kind == KopiaOutcomeKind.SNAPSHOT_DELETED
    assert isinstance(outcome.value, DeleteResult)
    assert outcome.value.already_deleted is True


@pytest.mark.asyncio
async def test_list_parses_real_kopia_shape_and_filters_service(tmp_path):
    config = _make_config(tmp_path)
    snapshots_json = json.dumps(
        [
            {
                "id": "0123456789abcdef0123456789abcdef",
                "source": {
                    "host": "demo",
                    "userName": "admin",
                    "path": "/services/public/demo",
                },
                "startTime": "2026-12-27T02:00:00Z",
                "rootEntry": {"obj": "kRootDemo"},
                "stats": {"totalSize": 777},
            },
            {
                "id": "fedcba9876543210fedcba9876543210",
                "source": {
                    "host": "other",
                    "userName": "admin",
                    "path": "/services/public/other",
                },
                "startTime": "2026-12-27T02:00:00Z",
                "rootEntry": {"obj": "kRootOther"},
                "stats": {"totalSize": 111},
            },
        ]
    )
    runner = _RecordingRunner(_ok_result(snapshots_json))
    gateway = KopiaCliGateway(config, runner=runner)

    outcome = await gateway.list_snapshots("demo")

    assert outcome.is_ok
    assert len(outcome.value) == 1
    info = outcome.value[0]
    assert info.snapshot_id == "0123456789abcdef0123456789abcdef"
    assert info.service == "demo"
    assert info.size_bytes == 777
    assert runner.calls[0].argv == ["kopia", "snapshot", "list", "--all", "--json"]


def test_validators_accept_kopia_manifest_id_and_legacy_id():
    from app.core.validators import validate_snapshot_id_field

    assert (
        validate_snapshot_id_field("0123456789abcdef0123456789abcdef")
        == "0123456789abcdef0123456789abcdef"
    )
    assert validate_snapshot_id_field("kAbC123") == "kAbC123"
    for invalid in ("unknown", "0123", "k-bad", "g" * 32):
        with pytest.raises(ValueError):
            validate_snapshot_id_field(invalid)


@pytest.mark.asyncio
async def test_list_invalid_json_and_empty_output(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result("not-json"), _ok_result(""))
    gateway = KopiaCliGateway(config, runner=runner)

    invalid = await gateway.list_snapshots("demo")
    empty = await gateway.list_snapshots("demo")

    assert invalid.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert "JSON" in (invalid.reason or "")
    assert empty.is_ok and empty.value == []


@pytest.mark.asyncio
async def test_apply_retention_uses_list_delete_and_retention_timeout(tmp_path):
    config = _make_config(tmp_path)
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    snapshots_json = json.dumps(
        [
            {"id": "kOld1", "host": "demo", "startTime": "2026-12-01T00:00:00Z"},
            {"id": "kNew1", "host": "demo", "startTime": "2026-12-26T00:00:00Z"},
        ]
    )
    runner = _RecordingRunner(_ok_result(snapshots_json), _ok_result(""))
    gateway = KopiaCliGateway(config, runner=runner, clock=lambda: now)

    outcome = await gateway.apply_retention("demo", 7)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ("kOld1",)
    assert report.kept_ids == ("kNew1",)
    assert report.failed_ids == ()
    assert [call.timeout_s for call in runner.calls] == [44, 44]
    assert runner.calls[0].argv[:3] == ["kopia", "snapshot", "list"]
    assert runner.calls[1].argv[:4] == [
        "kopia",
        "snapshot",
        "delete",
        "kOld1",
    ]
    assert all(call.env == build_kopia_env(config) for call in runner.calls)


def test_redact_text_redacts_both_passwords():
    config = KopiaConnectionConfig(
        server_password="srv-pass",
        repository_password="repo-pass",
    )
    text = "srv-pass and repo-pass and srv-pass"
    redacted = redact_text(text, config)
    assert "srv-pass" not in redacted
    assert "repo-pass" not in redacted
    assert redacted.count("***") == 3


# ──────────────────────────────────────────────
# SubprocessRunner: timeout/cancel/kill/env
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_subprocess_runner_timeout_requires_positive_value():
    runner = SubprocessRunner()
    with pytest.raises(ValueError):
        await runner.run(["true"], None, timeout_s=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await runner.run(["true"], None, timeout_s=0)


@pytest.mark.asyncio
async def test_subprocess_runner_timeout_kills_process_group_and_keeps_tail():
    runner = SubprocessRunner()
    result = await runner.run(
        ["bash", "-c", "echo out; echo err-tail >&2; sleep 5"],
        None,
        timeout_s=0.25,
    )

    assert result.timed_out is True
    assert result.cancelled is False
    assert result.error is None
    assert result.returncode is not None
    assert result.duration_s < 3.0
    assert "err-tail" in result.stderr_tail
    assert "out" in result.stdout


@pytest.mark.asyncio
async def test_subprocess_runner_cancel_event_kills_process_group():
    runner = SubprocessRunner()
    event = asyncio.Event()

    async def _trigger_cancel():
        await asyncio.sleep(0.1)
        event.set()

    trigger = asyncio.create_task(_trigger_cancel())
    result = await runner.run(
        ["bash", "-c", "sleep 5"],
        None,
        timeout_s=5,
        cancel_event=event,
    )
    await trigger

    assert result.cancelled is True
    assert result.timed_out is False
    assert result.returncode is not None
    assert result.duration_s < 3.0


@pytest.mark.asyncio
async def test_subprocess_runner_missing_command_returns_error():
    runner = SubprocessRunner()
    result = await runner.run(["/definitely/not/a/command"], None, timeout_s=1)
    assert result.error is not None
    assert result.returncode is None
    assert result.ok is False


@pytest.mark.asyncio
async def test_runner_merges_env_and_config_overrides_inherited_kopia(
    monkeypatch,
):
    monkeypatch.setenv("KOPIA_HOST", "inherited-evil")
    runner = SubprocessRunner()
    result = await runner.run(
        ["bash", "-c", 'printf "%s|%s|%s" "$KOPIA_HOST" "$KOPIA_PORT" "$PATH"'],
        {"KOPIA_HOST": "configured-host", "KOPIA_PORT": "6000"},
        timeout_s=2,
    )
    assert result.ok
    host, port, path = result.stdout.split("|", 2)
    assert host == "configured-host"
    assert port == "6000"
    assert path  # PATH сохраняется для поиска kopia/скриптов


# ──────────────────────────────────────────────
# Реальные скрипты + fake kopia: host/port из конфига доходят
# ──────────────────────────────────────────────


def _write_fake_kopia(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "kopia"
    fake.write_text(
        """#!/bin/bash
set -euo pipefail
{
  echo "ARGV $*"
  env | grep '^KOPIA_' | sort | sed 's/^/ENV /'
} >> "${FAKE_KOPIA_LOG}"
if [[ "${1:-}" == "repository" && "${2:-}" == "status" ]]; then
  exit 0
fi
if [[ "${1:-}" == "snapshot" && "${2:-}" == "create" ]]; then
  echo '{"id":"kFake123","rootEntry":{"obj":"kFakeRoot123"}}'
  exit 0
fi
if [[ "${1:-}" == "snapshot" && "${2:-}" == "list" ]]; then
  echo '[{"id":"kFake123","host":"demo","startTime":"2026-01-01T00:00:00Z","size_bytes":5}]'
  exit 0
fi
if [[ "${1:-}" == "snapshot" && "${2:-}" == "delete" ]]; then
  exit 0
fi
if [[ "${1:-}" == "restore" ]]; then
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)


def _repo_scripts_root() -> Path:
    return Path(__file__).resolve().parents[3] / "backup" / "scripts"


@pytest.mark.asyncio
async def test_real_scripts_receive_configured_host_port_and_no_secret_argv(
    tmp_path, source_dir, monkeypatch
):
    scripts_root = _repo_scripts_root()
    assert (scripts_root / "kopia_backup.sh").is_file()
    fake_bin = tmp_path / "fake_bin"
    _write_fake_kopia(fake_bin)
    log_file = tmp_path / "fake_kopia.log"
    monkeypatch.setenv("FAKE_KOPIA_LOG", str(log_file))
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("KOPIA_HOST", "inherited-evil")
    monkeypatch.setenv("KOPIA_PORT", "1")

    config = _make_config(
        tmp_path,
        host="other-host",
        port=59999,
        user="other-user",
        server_password="srv-pass-1",
        repository_password="repo-pass-1",
        scripts_root=scripts_root,
    )
    gateway = KopiaCliGateway(config)

    created = await gateway.create_snapshot("demo", source_dir)
    assert created.is_ok
    assert created.value.snapshot_id == "kFake123"

    restored = await gateway.restore_snapshot(
        "kFake123", tmp_path / "restore-target", force=False, service="demo"
    )
    assert restored.is_ok

    listed = await gateway.list_snapshots("demo")
    assert listed.is_ok and listed.value[0].snapshot_id == "kFake123"

    deleted = await gateway.delete_snapshot("kFake123")
    assert deleted.is_ok

    log_text = log_file.read_text(encoding="utf-8")
    assert "ENV KOPIA_HOST=other-host" in log_text
    assert "ENV KOPIA_PORT=59999" in log_text
    assert "ENV KOPIA_USER=other-user" in log_text
    assert "ENV KOPIA_SERVER_PASSWORD=srv-pass-1" in log_text
    assert "ENV KOPIA_REPOSITORY_PASSWORD=repo-pass-1" in log_text
    assert "inherited-evil" not in log_text
    assert "ENV KOPIA_PORT=1\n" not in log_text
    argv_lines = [
        line for line in log_text.splitlines() if line.startswith("ARGV ")
    ]
    assert argv_lines
    for line in argv_lines:
        assert "srv-pass-1" not in line
        assert "repo-pass-1" not in line


# ──────────────────────────────────────────────
# Скрипты: статический контракт env/argv
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_real_script_timeout_kills_process_and_cleans_temp(
    tmp_path, source_dir, monkeypatch
):
    scripts_root = _repo_scripts_root()
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake = fake_bin / "kopia"
    fake.write_text(
        """#!/bin/bash
if [[ "${1:-}" == "repository" && "${2:-}" == "status" ]]; then exit 0; fi
if [[ "${1:-}" == "snapshot" && "${2:-}" == "create" ]]; then sleep 10; exit 0; fi
exit 1
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("TMPDIR", str(run_tmp))
    config = _make_config(
        tmp_path,
        scripts_root=scripts_root,
        timeouts=KopiaTimeouts(
            create_s=0.4,
            restore_s=0.4,
            delete_s=0.4,
            retention_s=0.4,
            lock_timeout_s=1,
        ),
    )
    gateway = KopiaCliGateway(config)

    outcome = await gateway.create_snapshot("demo", source_dir)

    assert outcome.kind == KopiaOutcomeKind.TIMEOUT
    assert outcome.duration_s < 3.0
    # staging-каталог скрипта удалён trap'ом при SIGTERM
    assert list(run_tmp.iterdir()) == []


def test_scripts_follow_env_only_contract():
    scripts_root = _repo_scripts_root()
    backup = (scripts_root / "kopia_backup.sh").read_text(encoding="utf-8")
    restore = (scripts_root / "kopia_restore.sh").read_text(encoding="utf-8")

    for text in (backup, restore):
        assert "KOPIA_HOST" in text
        assert "KOPIA_PORT" in text
        assert "KOPIA_USER" in text
        assert "KOPIA_SERVER_PASSWORD" in text
        assert "KOPIA_REPOSITORY_PASSWORD" in text
        assert "--repository-password" not in text
        assert "KOPIA_PASSWORD_FILE" not in text

    assert "--source" in backup and "--service" in backup and "--tags" in backup
    assert "manifest" in backup.lower()
    assert "--manifest" in restore and "--target" in restore and "--no-db" in restore
    # последняя строка stdout backup-скрипта — manifest ID
    assert backup.rstrip().endswith('echo "$MANIFEST_ID"')
