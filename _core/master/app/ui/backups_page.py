"""Страница управления бэкапами Kopia (T1.5, ADR-004).

Все операции выполняются через прикладной фасад
``app.state.backup_operations`` (``BackupOperations``), без прямого доступа к
менеджеру Kopia или каталогу сервисов. Строки таблицы и события хранят только
``snapshot_id`` (и отображаемые поля), без полных данных строки; restore/delete
принимают только ``snapshot_id`` (+ target/force для restore); create/
retention проверяют сервис на сервере.
"""
import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any, Mapping

import humanize
from nicegui import ui

from app.core.access import authorized_callback, get_current_principal
from app.ui.components.base import create_header, create_empty_state
from app.utils.i18n import natural_time


def _field(record: Any, name: str, default: Any = None) -> Any:
    """Достать поле из dict/ORM-записи."""
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _error_message(error: Any) -> str:
    """Человекочитаемое сообщение typed-ошибки фасада (все kind §4.4)."""
    if error is None:
        return 'неизвестная ошибка'
    kind = getattr(error, 'kind', '')
    reason = getattr(error, 'reason', None)
    messages = {
        'service_not_found': 'Сервис не найден',
        'backup_disabled': 'Бэкап отключён для сервиса',
        'snapshot_not_found': 'Снапшот не найден',
        'snapshot_deleted': 'Снапшот уже удалён',
        'snapshot_service_mismatch': 'Снапшот принадлежит другому сервису',
        'path_traversal': 'Недопустимый путь восстановления',
        'invalid_value': 'Некорректное значение',
        'source_not_found': 'Каталог сервиса для бэкапа не найден',
        'source_empty': 'Каталог сервиса пуст — бэкап не создан',
        'not_configured': 'Kopia не настроена',
        'kopia_unavailable': 'Kopia недоступна',
        'kopia_failed': 'Ошибка операции Kopia',
        'operation_in_progress': 'Операция уже выполняется для этого сервиса',
        'timeout': 'Превышено время ожидания Kopia',
        'cancelled': 'Операция отменена',
        'failed': 'Внутренняя ошибка операции',
    }
    return messages.get(kind) or reason or str(kind) or 'ошибка операции'


class BackupsPage:
    """Класс страницы управления бэкапами с polling и уведомлениями."""

    def __init__(self):
        self.backups_container: Optional[ui.column] = None
        self.settings_container: Optional[ui.column] = None
        self.service_select: Optional[ui.select] = None
        self.status_filter: Optional[ui.select] = None
        self.current_backups: List[Dict[str, Any]] = []
        self.selected_service: Optional[str] = None
        self.polling_task: Optional[asyncio.Task] = None
        self.polling_interval = 5  # секунды
        self.loading = False

    def _backup_operations(self):
        """Прикладной фасад бэкапов из app.state (BackupOperations)."""
        from app.main import app

        return getattr(app.state, 'backup_operations', None)

    async def render(self):
        """Рендер страницы бэкапов."""
        operations = self._backup_operations()
        list_names = getattr(operations, 'list_service_names', None)
        services = list_names() if callable(list_names) else []

        # Заголовок с кнопкой обновления
        create_header(
            title='Бэкапы',
            show_refresh=True,
            on_refresh=authorized_callback(lambda: self._refresh(), mutation=False),
        )

        # Панель управления
        with ui.card().classes('w-full px-6 mt-4').props('flat'):
            with ui.row().classes('w-full gap-4 items-end'):
                # Выбор сервиса
                self.service_select = ui.select(
                    options=services,
                    label='Сервис',
                    on_change=authorized_callback(self._on_service_change, mutation=False),
                ).props('outlined dense').classes('flex-1')

                # Фильтр по статусу
                self.status_filter = ui.select(
                    options=[
                        {'label': 'Все статусы', 'value': ''},
                        {'label': '🟢 Успешно', 'value': 'created'},
                        {'label': '🟡 В процессе', 'value': 'uploading'},
                        {'label': '🔴 Ошибка', 'value': 'failed'},
                    ],
                    label='Статус'
                ).props('outlined dense').classes('w-40')

                # Кнопки действий
                with ui.row().classes('gap-2'):
                    ui.button(
                        'Обновить',
                        icon='refresh',
                        on_click=authorized_callback(
                            lambda: self._load_backups(force=True),
                            mutation=False,
                        ),
                    ).props('unelevated')

                    ui.button(
                        'Создать бэкап',
                        icon='add_circle',
                        on_click=authorized_callback(
                            lambda: self._create_backup_dialog(),
                            mutation=True,
                        ),
                    ).props('unelevated color=primary')

        # Вкладки: Бэкапы и Настройки
        with ui.card().classes('w-full px-6 mt-4').props('flat bordered'):
            with ui.tabs().classes('w-full') as tabs:
                tab_backups = ui.tab('Бэкапы')
                tab_settings = ui.tab('Настройки')

            with ui.tab_panels(tabs, value=tab_backups).classes('w-full'):
                # Вкладка Бэкапы
                with ui.tab_panel(tab_backups):
                    self.backups_container = ui.column().classes('w-full')
                    with self.backups_container:
                        create_empty_state(
                            icon='📦',
                            message='Выберите сервис для просмотра бэкапов'
                        )

                # Вкладка Настройки
                with ui.tab_panel(tab_settings):
                    self.settings_container = ui.column().classes('w-full')
                    with self.settings_container:
                        self._render_settings()

        # Запуск polling при выборе сервиса
        self.service_select.on(
            'update:model-value',
            authorized_callback(lambda: self._start_polling(), mutation=False),
        )

    async def _on_service_change(self):
        """Обработчик изменения выбранного сервиса."""
        self.selected_service = self.service_select.value
        if self.selected_service:
            await self._load_backups()
            self._start_polling()
        else:
            self._stop_polling()
            self._clear_backups_table()

    def _clear_backups_table(self):
        """Очистка таблицы бэкапов."""
        if self.backups_container:
            self.backups_container.clear()
            with self.backups_container:
                create_empty_state(
                    icon='📦',
                    message='Выберите сервис для просмотра бэкапов'
                )

    async def _load_backups(self, force: bool = False):
        """Загрузка списка бэкапов через прикладной фасад BackupOperations."""
        if not self.selected_service:
            return

        if self.loading and not force:
            return

        operations = self._backup_operations()
        if operations is None:
            self._show_error('Сервис бэкапов недоступен')
            return

        self.loading = True
        try:
            if self.backups_container:
                self.backups_container.clear()
                with self.backups_container:
                    ui.spinner(size='lg').classes('self-center my-8')

            result = await operations.list(
                self.selected_service,
                principal=get_current_principal(),
            )
            if not result.is_ok:
                ui.notify(
                    f'Ошибка загрузки: {_error_message(result.error)}',
                    type='negative',
                )
                self._show_error('Не удалось загрузить бэкапы')
                return

            records = result.ok or []
            self.current_backups = [
                {
                    'snapshot_id': str(_field(record, 'snapshot_id', '')),
                    'service_name': _field(record, 'service_name', self.selected_service),
                    'status': _field(record, 'status', 'created'),
                    'created_at': _field(record, 'created_at'),
                    'size_bytes': _field(record, 'size_bytes'),
                    'retention_days': _field(record, 'retention_days', 7),
                }
                for record in records
                if _field(record, 'status', 'created') != 'deleted'
            ]
            self._render_backups_table()
        except Exception as e:
            ui.notify(f'Ошибка загрузки: {e}', type='negative')
            self._show_error('Не удалось загрузить бэкапы')
        finally:
            self.loading = False

    def _render_backups_table(self):
        """Рендер таблицы бэкапов (только snapshot_id и отображаемые поля)."""
        if not self.backups_container:
            return

        self.backups_container.clear()

        if not self.current_backups:
            create_empty_state(
                icon='📭',
                message=f'Нет бэкапов для {self.selected_service}',
                action_label='Создать бэкап',
                on_action=authorized_callback(
                    lambda: self._create_backup_dialog(),
                    mutation=True,
                ),
            )
            return

        # Применяем фильтр по статусу
        filtered = self.current_backups
        status_filter = self.status_filter.value
        if status_filter:
            filtered = [b for b in self.current_backups if b.get('status') == status_filter]

        if not filtered:
            create_empty_state(
                icon='🔍',
                message='Нет бэкапов с выбранным статусом',
                action_label='Сбросить фильтр',
                on_action=authorized_callback(
                    lambda: self.status_filter.set_value(''),
                    mutation=False,
                ),
            )
            return

        # Заголовок таблицы
        ui.label(f'Бэкапы: {self.selected_service} ({len(filtered)} из {len(self.current_backups)})') \
            .classes('text-h6 mb-4')

        # Колонки таблицы с сортировкой
        columns = [
            {'name': 'snapshot_id', 'label': 'ID', 'field': 'snapshot_id', 'align': 'left', 'style': 'width: 100px', 'sortable': True},
            {'name': 'created_at', 'label': 'Создан', 'field': 'created_at', 'align': 'left', 'sortable': True, 'sort': 'desc'},
            {'name': 'status', 'label': 'Статус', 'field': 'status', 'align': 'center', 'style': 'width: 80px', 'sortable': True},
            {'name': 'size', 'label': 'Размер', 'field': 'size', 'align': 'right', 'sortable': True},
            {'name': 'retention_days', 'label': 'Хранение', 'field': 'retention_days', 'align': 'center', 'sortable': True},
            {'name': 'actions', 'label': 'Действия', 'field': 'actions', 'align': 'center', 'style': 'width: 150px'},
        ]

        # Подготовка строк: только snapshot_id и отображаемые поля, без полных данных
        rows = []
        for backup in filtered:
            snapshot_id = str(backup.get('snapshot_id', ''))
            rows.append({
                'snapshot_id': snapshot_id,
                'created_at': self._format_datetime(backup.get('created_at')),
                'status': self._get_status_emoji(backup.get('status', 'created')),
                'status_label': backup.get('status', 'created'),
                'size': self._format_size(backup.get('size_bytes')),
                'size_bytes': backup.get('size_bytes'),
                'retention_days': f"{backup.get('retention_days', 7)} дн.",
            })

        table = ui.table(
            columns=columns,
            rows=rows,
            row_key='snapshot_id'
        ).classes('w-full').props('flat bordered').props(
            'pagination-label="Строк на странице" pagination-rows-per-page-options="5,10,20,50" '
            'pagination-rows-per-page=10'
        )

        # Слот для ID (короткое отображение полного snapshot_id)
        table.add_slot('body-cell-snapshot_id', '''
            <q-td :props="props">
                {{ props.row.snapshot_id.length > 8
                    ? props.row.snapshot_id.slice(0, 8) + '...'
                    : props.row.snapshot_id }}
            </q-td>
        ''')

        # Слот для статуса с тултипом
        table.add_slot('body-cell-status', '''
            <q-td :props="props">
                <q-tooltip>
                    {{ props.row.status_label }}
                </q-tooltip>
                <div style="font-size: 1.5em;">
                    {{ props.row.status }}
                </div>
            </q-td>
        ''')

        # Слот для размера с тултипом точного значения
        table.add_slot('body-cell-size', '''
            <q-td :props="props">
                <q-tooltip>
                    {{ props.row.size_bytes }} байт
                </q-tooltip>
                {{ props.row.size }}
            </q-td>
        ''')

        # Слот для действий: событие передаёт только snapshot_id
        table.add_slot('body-cell-actions', '''
            <q-td :props="props">
                <div class="row q-gutter-xs justify-center">
                    <q-btn flat dense round icon="restore"
                           @click="$parent.$emit('restore', props.row.snapshot_id)"
                           color="primary"
                           tooltip="Восстановить" />
                    <q-btn flat dense round icon="delete"
                           @click="$parent.$emit('delete', props.row.snapshot_id)"
                           color="negative"
                           tooltip="Удалить" />
                </div>
            </q-td>
        ''')

        # Обработчики событий
        table.on(
            'restore',
            authorized_callback(
                lambda e: self._restore_backup_dialog(e.args),
                mutation=True,
            ),
        )
        table.on(
            'delete',
            authorized_callback(
                lambda e: self._delete_backup_dialog(e.args),
                mutation=True,
            ),
        )

    def _format_datetime(self, dt_str) -> str:
        """Форматирование даты и времени."""
        if isinstance(dt_str, datetime):
            dt = dt_str
        else:
            try:
                dt = datetime.fromisoformat(str(dt_str).replace('Z', '+00:00'))
            except (ValueError, TypeError):
                return str(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return natural_time(dt)

    def _format_size(self, size_bytes: Optional[int]) -> str:
        """Форматирование размера с помощью humanize."""
        if size_bytes is None:
            return '—'
        return humanize.naturalsize(size_bytes, binary=True)

    def _get_status_emoji(self, status: str) -> str:
        """Получение эмодзи по статусу."""
        emoji_map = {
            'created': '🟢',
            'uploaded': '🟢',
            'uploading': '🟡',
            'failed': '🔴',
            'deleted': '⚫',
        }
        return emoji_map.get(status, '⚪')

    def _show_error(self, message: str):
        """Отображение состояния ошибки."""
        if self.backups_container:
            self.backups_container.clear()
            with self.backups_container:
                create_empty_state(
                    icon='❌',
                    message=message,
                    action_label='Повторить',
                    on_action=authorized_callback(
                        lambda: self._load_backups(force=True),
                        mutation=False,
                    ),
                )

    def _start_polling(self):
        """Запуск периодического обновления данных."""
        self._stop_polling()
        if self.selected_service:
            self.polling_task = asyncio.create_task(self._polling_loop())

    def _stop_polling(self):
        """Остановка polling."""
        if self.polling_task and not self.polling_task.done():
            self.polling_task.cancel()
            self.polling_task = None

    async def _polling_loop(self):
        """Цикл периодического обновления."""
        while True:
            try:
                await asyncio.sleep(self.polling_interval)
                await self._load_backups()
            except asyncio.CancelledError:
                break
            except Exception as e:
                # Логируем ошибку, но продолжаем polling
                import logging
                logging.getLogger(__name__).error(f'Polling error: {e}')

    async def _refresh(self):
        """Ручное обновление."""
        if self.selected_service:
            await self._load_backups(force=True)
        else:
            ui.notify('Выберите сервис для обновления', type='info')

    # Диалоговые окна
    async def _create_backup_dialog(self):
        """Диалог создания бэкапа (сервис проверяется фасадом на сервере)."""
        if not self.selected_service:
            ui.notify('Выберите сервис', type='warning')
            return

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Создание бэкапа').classes('text-h6 mb-4')
            ui.label(f'Сервис: {self.selected_service}').classes('mb-4')
            dry_run_checkbox = ui.checkbox('Dry-run (проверка без создания снапшота)', value=False)

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button(
                    'Отмена',
                    on_click=authorized_callback(lambda: dialog.close(), mutation=False),
                ).props('flat')
                ui.button(
                    'Создать',
                    on_click=authorized_callback(
                        lambda: self._create_backup(dry_run_checkbox.value, dialog),
                        mutation=True,
                    ),
                ).props('unelevated color=primary')

        dialog.open()

    async def _create_backup(self, dry_run: bool, dialog):
        """Создание бэкапа через BackupOperations."""
        dialog.close()
        operations = self._backup_operations()
        if operations is None:
            ui.notify('Сервис бэкапов недоступен', type='negative')
            return

        ui.notify('Создание бэкапа...', type='info', timeout=None)
        try:
            result = await operations.create(
                self.selected_service,
                principal=get_current_principal(),
                dry_run=dry_run,
            )
            if not result.is_ok:
                ui.notify(
                    f'Ошибка: {_error_message(result.error)}',
                    type='negative',
                )
                return
            if dry_run:
                ui.notify(f'Dry-run завершён для {self.selected_service}', type='positive')
            else:
                snapshot_id = _field(result.ok, 'snapshot_id', '')
                ui.notify(f'Бэкап создан: {snapshot_id}', type='positive')
            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    async def _restore_backup_dialog(self, snapshot_id: str):
        """Диалог восстановления: событие передаёт только snapshot_id."""
        if isinstance(snapshot_id, (list, tuple)) and snapshot_id:
            snapshot_id = snapshot_id[0]
        snapshot_id = str(snapshot_id)

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Восстановление бэкапа').classes('text-h6 mb-4')
            ui.label(f'Снапшот: {snapshot_id[:12]}...').classes('mb-4')

            ui.label('Целевая директория (опционально, по умолчанию — директория сервиса)').classes('mb-2')
            target_input = ui.input(placeholder='/path/to/restore').props('outlined')
            force_checkbox = ui.checkbox('Восстановить БД (force)', value=False)

            ui.label('⚠️ Текущие данные будут заменены!', color='negative').classes('mb-4')

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button(
                    'Отмена',
                    on_click=authorized_callback(lambda: dialog.close(), mutation=False),
                ).props('flat')
                ui.button(
                    'Восстановить',
                    on_click=authorized_callback(
                        lambda: self._restore_backup(
                            snapshot_id,
                            target_input.value or None,
                            force_checkbox.value,
                            dialog,
                        ),
                        mutation=True,
                    ),
                ).props('unelevated color=warning')

        dialog.open()

    async def _restore_backup(
        self,
        snapshot_id: str,
        target: Optional[str],
        force: bool,
        dialog,
    ):
        """Восстановление снапшота через BackupOperations (authoritative по ID)."""
        dialog.close()
        operations = self._backup_operations()
        if operations is None:
            ui.notify('Сервис бэкапов недоступен', type='negative')
            return

        ui.notify('Восстановление...', type='info', timeout=None)
        try:
            result = await operations.restore(
                snapshot_id,
                target=target or None,
                force=bool(force),
                principal=get_current_principal(),
                service_name=self.selected_service,
            )
            if not result.is_ok:
                ui.notify(
                    f'Ошибка: {_error_message(result.error)}',
                    type='negative',
                )
                return
            ui.notify('Восстановление завершено', type='positive')
            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    async def _delete_backup_dialog(self, snapshot_id: str):
        """Диалог подтверждения удаления (событие передаёт только snapshot_id)."""
        if isinstance(snapshot_id, (list, tuple)) and snapshot_id:
            snapshot_id = snapshot_id[0]
        snapshot_id = str(snapshot_id)

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Удаление бэкапа').classes('text-h6 mb-4')
            ui.label(f'Снапшот: {snapshot_id[:12]}...').classes('mb-2')
            ui.label('Вы уверены? Это действие нельзя отменить.', color='negative').classes('mb-4')

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button(
                    'Отмена',
                    on_click=authorized_callback(lambda: dialog.close(), mutation=False),
                ).props('flat')
                ui.button(
                    'Удалить',
                    on_click=authorized_callback(
                        lambda: self._delete_backup(snapshot_id, dialog),
                        mutation=True,
                    ),
                ).props('unelevated color=negative')

        dialog.open()

    async def _delete_backup(self, snapshot_id: str, dialog):
        """Удаление снапшота через BackupOperations (authoritative по ID)."""
        dialog.close()
        operations = self._backup_operations()
        if operations is None:
            ui.notify('Сервис бэкапов недоступен', type='negative')
            return

        ui.notify('Удаление...', type='info', timeout=None)
        try:
            result = await operations.delete(
                str(snapshot_id),
                principal=get_current_principal(),
            )
            if not result.is_ok:
                ui.notify(
                    f'Ошибка: {_error_message(result.error)}',
                    type='negative',
                )
                return
            ui.notify('Удалено', type='positive')
            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    def _render_settings(self):
        """Рендер вкладки настроек политики хранения."""
        operations = self._backup_operations()
        list_names = getattr(operations, 'list_service_names', None)
        services = list_names() if callable(list_names) else []

        with self.settings_container:
            ui.label('Политики хранения').classes('text-h6 mb-4')
            ui.label(
                'Снапшоты сервиса старше N дней удаляются через Kopia '
                '(list/delete); минимум один самый свежий снапшот сохраняется. '
                'Расписание и retention_days задаются в service.yml (секция '
                'backup) и здесь не меняются.'
            ).classes('text-body2 mb-6')

            with ui.card().classes('p-4'):
                ui.label('Применить политику к сервису').classes('text-subtitle1 mb-3')
                with ui.row().classes('w-full gap-4 items-end'):
                    self.policy_service_select = ui.select(
                        options=services,
                        label='Сервис',
                        value=None,
                    ).props('outlined dense').classes('flex-1')
                    self.retention_days_input = ui.number(
                        label='Дней хранения',
                        min=1,
                        max=3650,
                        value=7,
                        format='%.0f'
                    ).props('outlined dense').classes('flex-1')
                    ui.button(
                        'Применить политику',
                        icon='policy',
                        on_click=authorized_callback(
                            lambda: self._apply_retention_policy(
                                self.policy_service_select.value,
                                self.retention_days_input.value
                            ),
                            mutation=True,
                        ),
                    ).props('unelevated color=primary')

            ui.separator().classes('my-6')

            with ui.card().classes('p-4'):
                ui.label('Информация').classes('text-subtitle1 mb-3')
                ui.label('''Применение политики запускает retention для выбранного
сервиса: снапшоты старше заданного числа дней будут удалены, минимум один
самый свежий сохранится. Значение применяется только к текущему запуску и не
меняет service.yml/BackupConfig.''').classes('text-body2')

    async def _apply_retention_policy(self, service_name: str, retention_days):
        """Применить политику хранения через BackupOperations (сервис проверяется сервером)."""
        if not service_name:
            ui.notify('Выберите сервис', type='warning')
            return
        try:
            days = int(retention_days)
        except (TypeError, ValueError):
            ui.notify('Некорректное значение дней хранения', type='warning')
            return

        operations = self._backup_operations()
        if operations is None:
            ui.notify('Сервис бэкапов недоступен', type='negative')
            return

        ui.notify(f'Применение политики к {service_name}...', type='info', timeout=None)
        try:
            result = await operations.retention(
                service_name,
                days,
                principal=get_current_principal(),
            )
            if not result.is_ok:
                ui.notify(
                    f'Ошибка: {_error_message(result.error)}',
                    type='negative',
                )
                return
            ui.notify(f'Политика применена: хранение {days} дн. для {service_name}', type='positive')
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')


async def render_backups_page():
    """Рендер страницы бэкапов."""
    page = BackupsPage()
    await page.render()
