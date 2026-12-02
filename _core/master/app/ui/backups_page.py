"""Страница управления бэкапами Kopia.

Все операции выполняются in-process через KopiaBackupManager
(тот же паттерн, что и на других страницах UI).
"""
import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Dict
import humanize
from nicegui import ui

from app.ui.components.base import create_header, create_empty_state
from app.utils.i18n import natural_time


class BackupsPage:
    """Класс страницы управления бэкапами с polling и уведомлениями."""

    def __init__(self):
        self.backups_container: Optional[ui.column] = None
        self.settings_container: Optional[ui.column] = None
        self.service_select: Optional[ui.select] = None
        self.status_filter: Optional[ui.select] = None
        self.current_backups: List[Dict] = []
        self.selected_service: Optional[str] = None
        self.polling_task: Optional[asyncio.Task] = None
        self.polling_interval = 5  # секунды
        self.loading = False

    def _backup_manager(self):
        """KopiaBackupManager из app.state (None, если Kopia недоступна)."""
        from app.main import app
        return getattr(app.state, 'backup', None)

    async def render(self):
        """Рендер страницы бэкапов."""
        from app.main import app

        # Заголовок с кнопкой обновления
        create_header(title='Бэкапы', show_refresh=True, on_refresh=lambda: self._refresh())

        # Панель управления
        with ui.card().classes('w-full px-6 mt-4').props('flat'):
            with ui.row().classes('w-full gap-4 items-end'):
                # Выбор сервиса
                services = list(app.state.discovery.services.keys())
                self.service_select = ui.select(
                    options=services,
                    label='Сервис',
                    on_change=self._on_service_change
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
                        on_click=lambda: self._load_backups(force=True)
                    ).props('unelevated')

                    ui.button(
                        'Создать бэкап',
                        icon='add_circle',
                        on_click=lambda: self._create_backup_dialog()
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
        self.service_select.on('update:model-value', lambda: self._start_polling())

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
        """Загрузка списка бэкапов через KopiaBackupManager."""
        if not self.selected_service:
            return

        if self.loading and not force:
            return

        self.loading = True
        try:
            # Показываем спиннер
            self.backups_container.clear()
            with self.backups_container:
                ui.spinner(size='lg').classes('self-center my-8')

            manager = self._backup_manager()
            if not manager:
                self._show_error('Kopia-менеджер недоступен (не настроена БД)')
                return

            self.current_backups = await manager.list_snapshots(self.selected_service)
            self._render_backups_table()
        except Exception as e:
            ui.notify(f'Ошибка загрузки: {e}', type='negative')
            self._show_error('Не удалось загрузить бэкапы')
        finally:
            self.loading = False

    def _render_backups_table(self):
        """Рендер таблицы бэкапов."""
        if not self.backups_container:
            return

        self.backups_container.clear()

        if not self.current_backups:
            create_empty_state(
                icon='📭',
                message=f'Нет бэкапов для {self.selected_service}',
                action_label='Создать бэкап',
                on_action=lambda: self._create_backup_dialog()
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
                on_action=lambda: self.status_filter.set_value('')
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

        # Подготовка строк
        rows = []
        for backup in filtered:
            snapshot_id = backup.get('snapshot_id', '')
            # Безопасное сокращение snapshot_id
            display_id = snapshot_id[:8] + '...' if len(snapshot_id) > 8 else snapshot_id
            rows.append({
                'snapshot_id': display_id,
                'created_at': self._format_datetime(backup['created_at']),
                'status': self._get_status_emoji(backup['status']),
                'size': self._format_size(backup.get('size_bytes')),
                'retention_days': f"{backup.get('retention_days', 7)} дн.",
                # Полные данные строки для тултипов и кнопок действий
                'backup_data': backup,
            })

        table = ui.table(
            columns=columns,
            rows=rows,
            row_key='snapshot_id'
        ).classes('w-full').props('flat bordered').props(
            'pagination-label="Строк на странице" pagination-rows-per-page-options="5,10,20,50" '
            'pagination-rows-per-page=10'
        )

        # Слот для статуса с тултипом
        table.add_slot('body-cell-status', '''
            <q-td :props="props">
                <q-tooltip>
                    {{ props.row.backup_data.status }}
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
                    {{ props.row.backup_data.size_bytes }} байт
                </q-tooltip>
                {{ props.row.size }}
            </q-td>
        ''')

        # Слот для действий
        table.add_slot('body-cell-actions', '''
            <q-td :props="props">
                <div class="row q-gutter-xs justify-center">
                    <q-btn flat dense round icon="restore"
                           @click="$parent.$emit('restore', props.row.backup_data)"
                           color="primary"
                           tooltip="Восстановить" />
                    <q-btn flat dense round icon="delete"
                           @click="$parent.$emit('delete', props.row.backup_data)"
                           color="negative"
                           tooltip="Удалить" />
                </div>
            </q-td>
        ''')

        # Обработчики событий
        table.on('restore', lambda e: self._restore_backup_dialog(e.args))
        table.on('delete', lambda e: self._delete_backup_dialog(e.args))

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
                    on_action=lambda: self._load_backups(force=True)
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
        """Диалог создания бэкапа."""
        if not self.selected_service:
            ui.notify('Выберите сервис', type='warning')
            return

        from app.main import app
        service = app.state.discovery.get_service(self.selected_service)
        if service and service.backup and not service.backup.enabled:
            ui.notify(
                f'Бэкап отключён для {self.selected_service} (секция backup в service.yml)',
                type='warning'
            )
            return

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Создание бэкапа').classes('text-h6 mb-4')
            ui.label(f'Сервис: {self.selected_service}').classes('mb-4')
            dry_run_checkbox = ui.checkbox('Dry-run (проверка без создания снапшота)', value=False)

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button('Отмена', on_click=dialog.close).props('flat')
                ui.button('Создать', on_click=lambda: self._create_backup(dry_run_checkbox.value, dialog)) \
                    .props('unelevated color=primary')

        dialog.open()

    async def _create_backup(self, dry_run: bool, dialog):
        """Создание бэкапа через KopiaBackupManager."""
        dialog.close()
        ui.notify('Создание бэкапа...', type='info', timeout=None)

        try:
            manager = self._backup_manager()
            if not manager:
                ui.notify('Kopia-менеджер недоступен', type='negative')
                return

            if dry_run:
                result = await manager.dry_run_backup(self.selected_service)
                if 'error' in result:
                    ui.notify(f'Ошибка dry-run: {result["error"]}', type='negative')
                else:
                    ui.notify(f'Dry-run завершён: {result}', type='positive')
            else:
                record = await manager.run_backup(self.selected_service)
                ui.notify(f'Бэкап создан: {record.snapshot_id}', type='positive')

            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    async def _restore_backup_dialog(self, backup_data: Dict):
        """Диалог восстановления бэкапа с выбором целевой директории."""
        snapshot_id = backup_data['snapshot_id']
        service_name = backup_data['service_name']

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Восстановление бэкапа').classes('text-h6 mb-4')
            ui.label(f'Сервис: {service_name}').classes('mb-2')
            ui.label(f'Снапшот: {snapshot_id[:12]}...').classes('mb-4')

            ui.label('Целевая директория (опционально, по умолчанию — директория сервиса)').classes('mb-2')
            target_input = ui.input(placeholder='/path/to/restore').props('outlined')

            ui.label('⚠️ Текущие данные будут заменены!', color='negative').classes('mb-4')

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button('Отмена', on_click=dialog.close).props('flat')
                ui.button('Восстановить', on_click=lambda: self._restore_backup(
                    service_name, snapshot_id, target_input.value, dialog
                )).props('unelevated color=warning')

        dialog.open()

    async def _restore_backup(self, service_name: str, snapshot_id: str, target: str, dialog):
        """Восстановление снапшота через KopiaBackupManager."""
        dialog.close()
        ui.notify('Восстановление...', type='info', timeout=None)

        try:
            manager = self._backup_manager()
            if not manager:
                ui.notify('Kopia-менеджер недоступен', type='negative')
                return

            result = await manager.restore_snapshot(
                service_name, snapshot_id, target=target or None, force=False
            )
            message = result.get('message') if isinstance(result, dict) else None
            ui.notify(f'Восстановление завершено{f": {message}" if message else ""}', type='positive')
            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    async def _delete_backup_dialog(self, backup_data: Dict):
        """Диалог подтверждения удаления бэкапа."""
        snapshot_id = backup_data['snapshot_id']

        with ui.dialog() as dialog, ui.card().classes('p-6 w-96'):
            ui.label('Удаление бэкапа').classes('text-h6 mb-4')
            ui.label(f'Снапшот: {snapshot_id[:12]}...').classes('mb-2')
            ui.label('Вы уверены? Это действие нельзя отменить.', color='negative').classes('mb-4')

            with ui.row().classes('justify-end gap-2 mt-4'):
                ui.button('Отмена', on_click=dialog.close).props('flat')
                ui.button('Удалить', on_click=lambda: self._delete_backup(snapshot_id, dialog)) \
                    .props('unelevated color=negative')

        dialog.open()

    async def _delete_backup(self, snapshot_id: str, dialog):
        """Удаление снапшота через KopiaBackupManager."""
        dialog.close()
        ui.notify('Удаление...', type='info', timeout=None)

        try:
            manager = self._backup_manager()
            if not manager:
                ui.notify('Kopia-менеджер недоступен', type='negative')
                return

            result = await manager.delete_snapshot(snapshot_id)
            message = result.get('message') if isinstance(result, dict) else None
            ui.notify(f'Удалено{f": {message}" if message else ""}', type='positive')
            await self._load_backups(force=True)
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')

    def _render_settings(self):
        """Рендер вкладки настроек политики хранения."""
        from app.main import app

        with self.settings_container:
            ui.label('Политики хранения').classes('text-h6 mb-4')
            ui.label(
                'Kopia поддерживает удаление снапшотов старше N дней '
                '(prune --keep-within). Расписание бэкапов задаётся в service.yml '
                '(секция backup) и здесь не меняется.'
            ).classes('text-body2 mb-6')

            with ui.card().classes('p-4'):
                ui.label('Применить политику к сервису').classes('text-subtitle1 mb-3')
                with ui.row().classes('w-full gap-4 items-end'):
                    services = list(app.state.discovery.services.keys())
                    self.policy_service_select = ui.select(
                        options=services,
                        label='Сервис',
                        value=None,
                        on_change=self._on_policy_service_change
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
                        on_click=lambda: self._apply_retention_policy(
                            self.policy_service_select.value,
                            self.retention_days_input.value
                        )
                    ).props('unelevated color=primary')

            ui.separator().classes('my-6')

            with ui.card().classes('p-4'):
                ui.label('Информация').classes('text-subtitle1 mb-3')
                ui.label('''Применение политики запускает задание очистки Kopia (prune)
для выбранного сервиса: снапшоты старше заданного числа дней будут удалены.
Значение по умолчанию подставляется из секции backup в service.yml сервиса.''').classes('text-body2')

    def _on_policy_service_change(self):
        """Подстановка текущего значения retention_days из конфигурации сервиса."""
        service_name = self.policy_service_select.value
        if not service_name:
            return
        from app.main import app
        service = app.state.discovery.get_service(service_name)
        if service and service.backup:
            self.retention_days_input.set_value(service.backup.retention_days)

    async def _apply_retention_policy(self, service_name: str, retention_days):
        """Применить политику хранения (enforce retention) к сервису."""
        if not service_name:
            ui.notify('Выберите сервис', type='warning')
            return
        try:
            days = int(retention_days)
        except (TypeError, ValueError):
            ui.notify('Некорректное значение дней хранения', type='warning')
            return

        ui.notify(f'Применение политики к {service_name}...', type='info', timeout=None)

        try:
            manager = self._backup_manager()
            if not manager:
                ui.notify('Kopia-менеджер недоступен', type='negative')
                return

            await manager.enforce_retention(service_name, days)
            ui.notify(f'Политика применена: хранение {days} дн. для {service_name}', type='positive')
        except Exception as e:
            ui.notify(f'Ошибка: {e}', type='negative')


async def render_backups_page():
    """Рендер страницы бэкапов."""
    page = BackupsPage()
    await page.render()
