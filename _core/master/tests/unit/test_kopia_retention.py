"""Тесты реального retention ``KopiaGateway.apply_retention`` (T2.3, ADR-006 §7).

Покрывают:
- cutoff-семантику (до/на/после границы; строгое ``<``);
- правило «минимум один свежий» (все старше cutoff → удаляются все, кроме
  самого свежего);
- пустой список, dry-run, not_configured, невалидные аргументы;
- частичное удаление (``failed_ids`` и типизированная ошибка, остальные
  удаления продолжаются);
- идемпотентность повторного запуска;
- единый connection env (``KOPIA_HOST``/``KOPIA_SERVER_PASSWORD`` и т.д.) для
  list и delete, отсутствие секретов в argv;
- timeout retention из ``KopiaTimeouts.retention_s``;
- отсутствие вызова legacy policy-скрипта и флагов ``--prune --keep-within``
  в runtime-коде gateway/manager.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.env_builder import build_kopia_env
from app.services.kopia.gateway import KopiaCliGateway, plan_retention
from app.services.kopia.models import (
    KopiaOutcomeKind,
    RetentionReport,
    SnapshotInfo,
)
from app.services.kopia.runner import RunResult


FIXED_NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
RETENTION_DAYS = 7
CUTOFF = FIXED_NOW - timedelta(days=RETENTION_DAYS)


# ──────────────────────────────────────────────
# Fakes/helpers
# ──────────────────────────────────────────────


@dataclass
class _RecordedCall:
    argv: list[str]
    env: dict[str, str]
    timeout_s: float
    cancel_event: object


class _RecordingRunner:
    """Fake runner: возвращает заданные RunResult и записывает вызовы."""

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
            return _ok_result()
        return self._results.pop(0)


class _StatefulRunner:
    """Fake runner с состоянием снапшотов для проверки идемпотентности."""

    def __init__(self, snapshots: list[SnapshotInfo]):
        self.snapshots = list(snapshots)
        self.calls: list[_RecordedCall] = []
        self.deleted: list[str] = []

    @staticmethod
    def _serialize(snapshot: SnapshotInfo) -> dict[str, Any]:
        return {
            "id": snapshot.snapshot_id,
            "host": snapshot.service,
            "startTime": snapshot.timestamp.astimezone(timezone.utc).isoformat(),
            "size_bytes": snapshot.size_bytes or 0,
        }

    async def run(self, argv, env, timeout_s, cancel_event=None):
        args = [str(a) for a in argv]
        self.calls.append(
            _RecordedCall(
                argv=args,
                env=dict(env) if env is not None else {},
                timeout_s=float(timeout_s),
                cancel_event=cancel_event,
            )
        )
        if args[:3] == ["kopia", "snapshot", "list"]:
            payload = [self._serialize(s) for s in self.snapshots]
            return _ok_result(json.dumps(payload))
        if args[:3] == ["kopia", "snapshot", "delete"]:
            snapshot_id = args[3]
            self.deleted.append(snapshot_id)
            self.snapshots = [
                s for s in self.snapshots if s.snapshot_id != snapshot_id
            ]
            return _ok_result("")
        raise AssertionError(f"unexpected argv: {args}")


def _ok_result(stdout: str = "", stderr: str = "") -> RunResult:
    return RunResult(
        argv=("kopia",),
        returncode=0,
        stdout=stdout,
        stderr_tail=stderr,
        duration_s=0.01,
    )


def _fail_result(returncode: int = 1, stderr: str = "") -> RunResult:
    return RunResult(
        argv=("kopia",),
        returncode=returncode,
        stdout="",
        stderr_tail=stderr,
        duration_s=0.01,
    )


def _snapshots_json(snapshots: list[SnapshotInfo]) -> str:
    return json.dumps(
        [
            {
                "id": snap.snapshot_id,
                "host": snap.service,
                "startTime": snap.timestamp.astimezone(timezone.utc).isoformat(),
                "size_bytes": snap.size_bytes or 0,
                **({"deleted": True} if snap.deleted else {}),
            }
            for snap in snapshots
        ]
    )


def _snapshot(snapshot_id: str, when: datetime, **kwargs) -> SnapshotInfo:
    return SnapshotInfo(
        snapshot_id=snapshot_id,
        service="demo",
        timestamp=when,
        size_bytes=128,
        **kwargs,
    )


def _make_config(tmp_path: Path, **overrides) -> KopiaConnectionConfig:
    services = tmp_path / "services"
    core = tmp_path / "_core"
    scripts = tmp_path / "scripts"
    (services / "public").mkdir(parents=True, exist_ok=True)
    core.mkdir(exist_ok=True)
    scripts.mkdir(exist_ok=True)
    for name in ("kopia_backup.sh", "kopia_restore.sh"):
        (scripts / name).write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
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


def _gateway(config: KopiaConnectionConfig, runner: Any) -> KopiaCliGateway:
    return KopiaCliGateway(config, runner=runner, clock=lambda: FIXED_NOW)


# ──────────────────────────────────────────────
# cutoff-семантика: до / на / после
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retention_deletes_strictly_before_cutoff_and_keeps_on_and_after(
    tmp_path,
):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kBeforeCutoff", CUTOFF - timedelta(seconds=1)),
        _snapshot("kOnCutoff", CUTOFF),
        _snapshot("kAfterCutoff", CUTOFF + timedelta(minutes=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert isinstance(report, RetentionReport)
    assert report.service == "demo"
    assert report.cutoff == CUTOFF
    # строгое < cutoff: ровно на границе снапшот сохраняется
    assert report.deleted_ids == ("kBeforeCutoff",)
    assert report.kept_ids == ("kOnCutoff", "kAfterCutoff")
    assert report.failed_ids == ()
    assert len(runner.calls) == 2

    list_call, delete_call = runner.calls
    assert list_call.argv == ["kopia", "snapshot", "list", "--all", "--json"]
    assert "--host" not in list_call.argv
    assert delete_call.argv[:4] == [
        "kopia",
        "snapshot",
        "delete",
        "kBeforeCutoff",
    ]
    assert "--delete" in delete_call.argv
    assert delete_call.argv[4] == "--delete"


@pytest.mark.asyncio
async def test_retention_keeps_newest_even_if_all_snapshots_older_than_cutoff(
    tmp_path,
):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld1", CUTOFF - timedelta(days=3)),
        _snapshot("kOld2", CUTOFF - timedelta(days=2)),
        _snapshot("kOld3", CUTOFF - timedelta(days=1)),  # самый свежий
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ("kOld1", "kOld2")
    assert report.kept_ids == ("kOld3",)
    assert report.failed_ids == ()
    # удаления идут от старых к новым; самый свежий не трогается
    delete_ids = [call.argv[3] for call in runner.calls[1:]]
    assert delete_ids == ["kOld1", "kOld2"]


def test_plan_retention_handles_empty_and_deleted_snapshots():
    assert plan_retention([], CUTOFF) == ([], [])
    snapshots = [
        _snapshot("kDeletedOld", CUTOFF - timedelta(days=2), deleted=True),
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(days=1)),
    ]
    to_delete, kept = plan_retention(snapshots, CUTOFF)
    assert [s.snapshot_id for s in to_delete] == ["kOld"]
    assert [s.snapshot_id for s in kept] == ["kNew"]


@pytest.mark.asyncio
async def test_retention_ignores_already_deleted_snapshots(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kGone", CUTOFF - timedelta(days=5), deleted=True),
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report.deleted_ids == ("kOld",)
    assert report.kept_ids == ("kNew",)
    assert all("kGone" not in call.argv for call in runner.calls)


# ──────────────────────────────────────────────
# пустой список / dry-run / not_configured / валидация
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retention_empty_snapshot_list_is_noop_ok(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(_ok_result("[]"))
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ()
    assert report.kept_ids == ()
    assert report.failed_ids == ()
    assert report.cutoff == CUTOFF
    assert len(runner.calls) == 1  # только list, без delete


@pytest.mark.asyncio
async def test_retention_dry_run_makes_no_subprocess_calls(tmp_path):
    config = _make_config(
        tmp_path,
        repository_password="",
        server_password="",
        dry_run=True,
    )
    runner = _RecordingRunner()
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ()
    assert report.kept_ids == ()
    assert report.failed_ids == ()
    assert report.cutoff == CUTOFF
    assert runner.calls == []


@pytest.mark.asyncio
async def test_retention_not_configured_returns_typed_error_without_runner(tmp_path):
    config = _make_config(
        tmp_path,
        repository_password="",
        server_password="",
    )
    runner = _RecordingRunner()
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.kind == KopiaOutcomeKind.NOT_CONFIGURED
    assert outcome.value is None
    assert runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, -1, True, "7", 1.5])
async def test_retention_invalid_days_fail_without_runner(tmp_path, days):
    config = _make_config(tmp_path)
    runner = _RecordingRunner()
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", days)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert "retention_days" in (outcome.reason or "")
    assert runner.calls == []


@pytest.mark.asyncio
async def test_retention_empty_service_fails_without_runner(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner()
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("", RETENTION_DAYS)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    assert "service" in (outcome.reason or "")
    assert runner.calls == []


# ──────────────────────────────────────────────
# частичный отказ / ошибка list
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retention_partial_delete_failure_reports_failed_ids_and_continues(
    tmp_path,
):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld1", CUTOFF - timedelta(days=3)),
        _snapshot("kOld2", CUTOFF - timedelta(days=2)),
        _snapshot("kOld3", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
        _fail_result(1, "permission denied for repo-secret snapshot"),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert not outcome.is_ok
    assert outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
    report = outcome.value
    assert isinstance(report, RetentionReport)
    assert report.service == "demo"
    assert report.deleted_ids == ("kOld1", "kOld3")
    assert report.failed_ids == ("kOld2",)
    # kept_ids — сохранённые по правилу; failed не дублируется в kept
    assert report.kept_ids == ("kNew",)
    assert report.cutoff == CUTOFF
    assert "repo-secret" not in (outcome.reason or "")
    assert "repo-secret" not in (outcome.stderr_tail or "")
    # после сбоя kOld2 удаление kOld3 всё равно выполнено
    delete_ids = [call.argv[3] for call in runner.calls[1:]]
    assert delete_ids == ["kOld1", "kOld2", "kOld3"]


@pytest.mark.asyncio
async def test_retention_all_deletes_failed_propagates_unavailable(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _fail_result(1, "Cannot connect to Kopia server"),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ()
    assert report.failed_ids == ("kOld",)
    assert report.kept_ids == ("kNew",)


@pytest.mark.asyncio
async def test_retention_already_absent_delete_counts_as_deleted(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _fail_result(1, "manifest not found: kOld"),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    report = outcome.value
    assert report is not None
    assert report.deleted_ids == ("kOld",)
    assert report.kept_ids == ("kNew",)
    assert report.failed_ids == ()


@pytest.mark.asyncio
async def test_retention_list_failure_propagates_typed_error_without_delete(tmp_path):
    config = _make_config(tmp_path)
    runner = _RecordingRunner(
        _fail_result(1, "Cannot connect to Kopia server")
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
    assert outcome.value is None
    assert len(runner.calls) == 1
    assert runner.calls[0].argv[:3] == ["kopia", "snapshot", "list"]


# ──────────────────────────────────────────────
# идемпотентность / env / timeout
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retention_is_idempotent_on_repeated_run(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld1", CUTOFF - timedelta(days=2)),
        _snapshot("kOld2", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _StatefulRunner(snapshots)
    gateway = _gateway(config, runner)

    first = await gateway.apply_retention("demo", RETENTION_DAYS)
    calls_after_first = len(runner.calls)
    second = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert first.is_ok and first.value is not None
    assert first.value.deleted_ids == ("kOld1", "kOld2")
    assert first.value.kept_ids == ("kNew",)
    assert runner.deleted == ["kOld1", "kOld2"]

    assert second.is_ok and second.value is not None
    assert second.value.deleted_ids == ()
    assert second.value.failed_ids == ()
    assert second.value.kept_ids == ("kNew",)
    assert runner.deleted == ["kOld1", "kOld2"]
    # второй запуск — только list, без новых delete
    assert len(runner.calls) == calls_after_first + 1
    assert runner.calls[-1].argv[:3] == ["kopia", "snapshot", "list"]


@pytest.mark.asyncio
async def test_retention_uses_connection_env_for_list_and_delete_without_secret_argv(
    tmp_path,
):
    config = _make_config(
        tmp_path,
        host="kopia-prod",
        port=59999,
        user="ops",
        server_password="srv-password-1",
        repository_password="repo-password-1",
        repository="filesystem:/repo",
    )
    snapshots = [
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    expected_env = build_kopia_env(config)
    assert expected_env["KOPIA_HOST"] == "kopia-prod"
    assert expected_env["KOPIA_PORT"] == "59999"
    assert expected_env["KOPIA_USER"] == "ops"
    assert expected_env["KOPIA_SERVER_PASSWORD"] == "srv-password-1"
    assert expected_env["KOPIA_REPOSITORY_PASSWORD"] == "repo-password-1"
    assert len(runner.calls) == 2
    for call in runner.calls:
        assert call.env == expected_env
        joined = " ".join(call.argv)
        assert "srv-password-1" not in joined
        assert "repo-password-1" not in joined
    assert "--address=http://kopia-prod:59999" not in runner.calls[0].argv
    assert "--address=http://kopia-prod:59999" not in runner.calls[1].argv
    assert "--username=ops" not in runner.calls[1].argv
    assert expected_env["KOPIA_PASSWORD"] == "srv-password-1"


@pytest.mark.asyncio
async def test_retention_uses_retention_timeout_from_config(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    assert [call.timeout_s for call in runner.calls] == [
        config.timeouts.retention_s,
        config.timeouts.retention_s,
    ]
    assert config.timeouts.retention_s != config.timeouts.delete_s


@pytest.mark.asyncio
async def test_retention_passes_cancel_event_to_list_and_delete(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [
        _snapshot("kOld", CUTOFF - timedelta(days=1)),
        _snapshot("kNew", CUTOFF + timedelta(hours=1)),
    ]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    gateway = _gateway(config, runner)
    cancel_event = asyncio.Event()
    ctx = SimpleNamespace(cancel_event=cancel_event)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS, ctx=ctx)

    assert outcome.is_ok
    assert len(runner.calls) == 2
    assert all(call.cancel_event is cancel_event for call in runner.calls)


# ──────────────────────────────────────────────
# legacy policy-скрипт вне runtime
# ──────────────────────────────────────────────


def test_runtime_gateway_and_manager_do_not_reference_policy_script_or_flags():
    master_root = Path(__file__).resolve().parents[2]
    sources = [
        (master_root / "app" / "services" / "kopia" / "gateway.py").read_text(
            encoding="utf-8"
        ),
        (master_root / "app" / "services" / "kopia_backup_manager.py").read_text(
            encoding="utf-8"
        ),
    ]
    for source in sources:
        for forbidden in (
            "kopia_policy.sh",
            "--prune",
            "--keep-within",
            "kopia policy set",
        ):
            assert forbidden not in source


@pytest.mark.asyncio
async def test_retention_never_invokes_policy_script_at_runtime(tmp_path):
    config = _make_config(tmp_path)
    snapshots = [_snapshot("kOld", CUTOFF - timedelta(days=1))]
    runner = _RecordingRunner(
        _ok_result(_snapshots_json(snapshots)),
        _ok_result(""),
    )
    # даже если единственный снапшот старше cutoff — он остаётся (keep-newest)
    gateway = _gateway(config, runner)

    outcome = await gateway.apply_retention("demo", RETENTION_DAYS)

    assert outcome.is_ok
    assert outcome.value.deleted_ids == ()
    assert outcome.value.kept_ids == ("kOld",)
    for call in runner.calls:
        joined = " ".join(call.argv)
        assert "policy" not in joined
        assert "kopia_policy" not in joined
        assert call.argv[0] == "kopia"


def test_policy_script_file_is_deprecated_but_kept():
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / "backup" / "scripts" / "kopia_policy.sh"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    assert "DEPRECATED" in text
    assert "KopiaGateway.apply_retention" in text
