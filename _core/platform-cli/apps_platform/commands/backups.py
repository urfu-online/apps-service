"""Команды управления бэкапами Kopia: backup create/list/restore/delete.

Хелперы остаются в ``apps_platform.legacy_cli``; обращения идут через ``_cli``.

Два синтаксиса группы:

- ``platform backup <subcommand> ...`` — подкоманды create/list/restore/delete;
- ``platform backup <service>`` — устаревший синтаксис (= ``backup create``).

Почему legacy-разбор живёт в :meth:`_BackupGroup.resolve_command`, а не в
позиционном аргументе callback'а: ``TyperGroup.parse_args`` (как и
``click.MultiCommand.parse_args``) обрабатывает параметры группы **до**
резолва подкоманды — позиционный аргумент callback'а съедал бы первый токен,
и ``backup create <svc>`` разбирался как ``service="create"`` + подкоманда
``<svc>`` → ``No such command`` (exit 2). Скрытая команда ``__legacy__``
перехватывает неизвестный одиночный токен и исполняет устаревший путь.
"""

from __future__ import annotations

import asyncio

from typer.core import TyperGroup

from apps_platform import legacy_cli as _cli
from apps_platform.api_client import get_api_client

app = _cli.app


def _platform_error_exit(exc: _cli.PlatformError) -> _cli.typer.Exit:
    """v1-граница: печать ``PlatformError`` без JSON и exit по compat-адаптеру."""
    _cli.console.print(f"[red]❌ {exc.message}[/red]")
    return _cli.typer.Exit(_cli.legacy_exit_code(exc))


class _BackupGroup(TyperGroup):
    """Группа backup: подкоманды + legacy-разбор неизвестного одиночного токена."""

    def resolve_command(self, ctx: _cli.typer.Context, args: list[str]):
        if len(args) == 1 and self.get_command(ctx, args[0]) is None:
            legacy = self.get_command(ctx, "__legacy__")
            if legacy is not None:
                # Legacy-синтаксис: `platform backup <service>` → скрытая команда.
                return args[0], legacy, list(args)
        return super().resolve_command(ctx, args)


# Группа команд для управления бэкапами Kopia
backup_app = _cli.typer.Typer(name="backup", help="Управление бэкапами Kopia", cls=_BackupGroup)
app.add_typer(backup_app)


@backup_app.callback(invoke_without_command=True)
def backup_callback(ctx: _cli.typer.Context) -> None:
    """Группа команд бэкапов: ``create``/``list``/``restore``/``delete``.

    Голый ``platform backup`` (без токенов) → help группы; одиночный
    неизвестный токен разбирает :meth:`_BackupGroup.resolve_command`.
    """
    if ctx.invoked_subcommand is None:
        _cli.console.print(ctx.get_help())


@backup_app.command("__legacy__", hidden=True)
def backup_legacy(
    service: str = _cli.typer.Argument(..., help="Имя сервиса (устаревший синтаксис)"),
) -> None:
    """Создать бэкап сервиса (устаревший синтаксис ``platform backup <service>``)."""
    _cli.console.print("[yellow]⚠️  Команда 'platform backup' устарела, используйте 'platform backup create'[/yellow]")
    asyncio.run(_backup_create_async(service))


async def _ensure_backup_enabled(service_name: str) -> None:
    """Проверка, что бэкапы включены в service.yml."""
    try:
        services = _cli.get_services()
        service_path = _cli.get_service_or_fail(services, service_name)
    except _cli.PlatformError as exc:
        raise _platform_error_exit(exc) from exc
    service_yml_path = service_path / "service.yml"

    if not service_yml_path.exists():
        _cli.console.print("[red]❌ Файл service.yml не найден[/red]")
        raise _cli.typer.Exit(1)

    service_config = await asyncio.to_thread(lambda: _cli.yaml.safe_load(service_yml_path.read_text(encoding="utf-8")))

    backup_config = service_config.get("backup", {})
    if not backup_config.get("enabled", False):
        _cli.console.print("[yellow]⚠️  Бэкапы не включены в service.yml[/yellow]")
        raise _cli.typer.Exit(1)


@backup_app.command("create")
def backup_create(
    service: str = _cli.typer.Argument(..., help="Имя сервиса"),
) -> None:
    """Создать бэкап сервиса (Kopia)."""
    asyncio.run(_backup_create_async(service))


async def _backup_create_async(service_name: str) -> None:
    """Асинхронная реализация создания бэкапа."""
    await _ensure_backup_enabled(service_name)

    try:
        async with get_api_client() as client:
            result = await client.create_backup(service_name)
            _cli.console.print(f"[green]✅ Бэкап создан: {result.get('snapshot_id', 'N/A')}[/green]")
            if "message" in result:
                _cli.console.print(f"[blue]ℹ️  {result['message']}[/blue]")
    except _cli.typer.Exit:
        raise
    except _cli.PlatformError as e:
        raise _platform_error_exit(e) from e
    except Exception as e:
        _cli.console.print(f"[red]❌ Ошибка: {e}[/red]")
        raise _cli.typer.Exit(1) from e


@backup_app.command("list")
def backup_list(
    service: str = _cli.typer.Argument(..., help="Имя сервиса"),
) -> None:
    """Показать список снапшотов сервиса."""
    asyncio.run(_backup_list_async(service))


async def _backup_list_async(service_name: str) -> None:
    """Асинхронная реализация списка снапшотов."""
    await _ensure_backup_enabled(service_name)

    try:
        async with get_api_client() as client:
            snapshots = await client.list_backups(service_name)
            if not snapshots:
                _cli.console.print("[yellow]⚠️  Снапшотов не найдено[/yellow]")
                return

            table = _cli.Table(title=f"Снапшоты сервиса {service_name}")
            table.add_column("ID", style="cyan")
            table.add_column("Создан", style="magenta")
            table.add_column("Размер", style="blue")
            table.add_column("Статус", style="yellow")

            for snap in snapshots:
                snapshot_id = snap.get("snapshot_id", "N/A")
                created_at = snap.get("created_at", "N/A")
                size_bytes = snap.get("size_bytes", 0)
                status = snap.get("status", "unknown")

                # Форматирование размера
                if size_bytes >= 1024**3:
                    size_str = f"{size_bytes / (1024**3):.2f} GB"
                elif size_bytes >= 1024**2:
                    size_str = f"{size_bytes / (1024**2):.2f} MB"
                elif size_bytes >= 1024:
                    size_str = f"{size_bytes / 1024:.2f} KB"
                else:
                    size_str = f"{size_bytes} B"

                table.add_row(snapshot_id, created_at, size_str, status)

            _cli.console.print(table)
    except _cli.typer.Exit:
        raise
    except _cli.PlatformError as e:
        raise _platform_error_exit(e) from e
    except Exception as e:
        _cli.console.print(f"[red]❌ Ошибка: {e}[/red]")
        raise _cli.typer.Exit(1) from e


@backup_app.command("restore")
def backup_restore(
    service: str = _cli.typer.Argument(..., help="Имя сервиса"),
    snapshot_id: str = _cli.typer.Argument(..., help="ID снапшота"),
    target: str = _cli.typer.Option(None, "--target", "-t", help="Целевой путь (опционально)"),
    force: bool = _cli.typer.Option(False, "--force", "-f", help="Принудительное восстановление"),
) -> None:
    """Восстановить снапшот сервиса."""
    asyncio.run(_backup_restore_async(service, snapshot_id, target, force))


async def _backup_restore_async(
    service_name: str,
    snapshot_id: str,
    target: str | None,
    force: bool,
) -> None:
    """Асинхронная реализация восстановления."""
    await _ensure_backup_enabled(service_name)

    try:
        async with get_api_client() as client:
            result = await client.restore_backup(service_name, snapshot_id, target, force)
            _cli.console.print(f"[green]✅ Восстановление запущено: {result.get('operation_id', 'N/A')}[/green]")
            if "message" in result:
                _cli.console.print(f"[blue]ℹ️  {result['message']}[/blue]")
    except _cli.typer.Exit:
        raise
    except _cli.PlatformError as e:
        raise _platform_error_exit(e) from e
    except Exception as e:
        _cli.console.print(f"[red]❌ Ошибка: {e}[/red]")
        raise _cli.typer.Exit(1) from e


@backup_app.command("delete")
def backup_delete(
    snapshot_id: str = _cli.typer.Argument(..., help="ID снапшота"),
    force: bool = _cli.typer.Option(False, "--force", "-f", help="Пропустить подтверждение"),
) -> None:
    """Удалить снапшот."""
    if not force:
        confirm = _cli.typer.confirm(f"Вы уверены, что хотите удалить снапшот {snapshot_id}?")
        if not confirm:
            _cli.console.print("[yellow]⚠️ Операция отменена[/yellow]")
            raise _cli.typer.Exit(0)
    asyncio.run(_backup_delete_async(snapshot_id))


async def _backup_delete_async(snapshot_id: str) -> None:
    """Асинхронная реализация удаления снапшота."""
    try:
        async with get_api_client() as client:
            result = await client.delete_backup(snapshot_id)
            _cli.console.print(f"[green]✅ Снапшот удалён: {result.get('message', 'Успешно')}[/green]")
    except _cli.typer.Exit:
        raise
    except _cli.PlatformError as e:
        raise _platform_error_exit(e) from e
    except Exception as e:
        _cli.console.print(f"[red]❌ Ошибка: {e}[/red]")
        raise _cli.typer.Exit(1) from e
