"""Страница просмотра логов.

Чтение/экспорт логов выполняются через прикладной фасад
``app.state.log_operations`` (``LogOperations``), без прямого доступа к
менеджеру логов; все callback-и обёрнуты ``authorized_callback``
(экспорт — мутация с аудитом ``logs.export``).
"""
import asyncio
import logging
from nicegui import ui
from datetime import datetime, timezone, timedelta
from typing import List, Optional

from app.core.access import authorized_callback, get_current_principal
from app.services.tail_spec import TailSpec
from app.ui.components.base import (
    create_header,
)
from app.utils.i18n import natural_delta

logger = logging.getLogger(__name__)


class LogsPage:
    """Класс страницы просмотра логов."""

    TIME_RANGES = {
        '1h': timedelta(hours=1),
        '6h': timedelta(hours=6),
        '12h': timedelta(hours=12),
        '24h': timedelta(hours=24),
        '7d': timedelta(days=7),
    }

    def __init__(self):
        self.log_area: Optional[ui.log] = None
        self.service_select: Optional[ui.select] = None
        self.time_range_select: Optional[ui.select] = None
        self.search_input: Optional[ui.input] = None
        self.auto_scroll: bool = True
        self.logs_cache: List[str] = []
        # Phase 4: Loading, export, and auto-refresh
        self.loading: bool = False
        self.loading_spinner: Optional[ui.spinner] = None
        self.auto_refresh: bool = False
        self.refresh_interval: int = 5  # seconds
        self.refresh_timer: Optional[asyncio.Task] = None
        self.export_button: Optional[ui.button] = None
        self.auto_refresh_toggle: Optional[ui.toggle] = None

    def _log_operations(self):
        """Прикладной фасад логов из app.state (LogOperations)."""
        from app.main import app

        return getattr(app.state, 'log_operations', None)

    async def render(self):
        """Рендер страницы логов."""
        # Заголовок
        create_header(
            title='Логи',
            show_refresh=True,
            on_refresh=authorized_callback(lambda: self._load_logs(), mutation=False),
        )

        # Панель фильтров
        with ui.card().classes('w-full px-6 mt-4').props('flat'):
            with ui.row().classes('w-full gap-4 items-end'):
                # Выбор сервиса (имена из фасада, без прямого discovery)
                operations = self._log_operations()
                list_names = getattr(operations, 'list_service_names', None)
                services = list_names() if callable(list_names) else []
                self.service_select = ui.select(
                    options=services,
                    label='Сервис',
                    on_change=authorized_callback(lambda _: self._load_logs(), mutation=False),
                ).props('outlined dense').classes('flex-1')

                # Период времени
                self.time_range_select = ui.select(
                    options={
                        '1h': '1 час',
                        '6h': '6 часов',
                        '12h': '12 часов',
                        '24h': '24 часа',
                        '7d': '7 дней',
                    },
                    value='1h',
                    label='Период',
                    on_change=authorized_callback(lambda _: self._load_logs(), mutation=False),
                ).props('outlined dense').classes('w-40')

                # Поиск
                self.search_input = ui.input(
                    label='Поиск',
                    placeholder='Текст в логах',
                    on_change=authorized_callback(lambda _: self._filter_logs(), mutation=False),
                ).props('outlined dense').classes('flex-1')

                # Кнопки управления
                with ui.row().classes('gap-2'):
                    # Phase 4: Loading spinner
                    self.loading_spinner = ui.spinner(size='sm').classes('hidden')
                    
                    ui.button(
                        'Загрузить',
                        icon='refresh',
                        on_click=authorized_callback(lambda: self._load_logs(), mutation=False),
                    ).props('unelevated')
                    ui.button(
                        'Очистить',
                        icon='clear',
                        on_click=authorized_callback(lambda: self._clear_logs(), mutation=False),
                    ).props('flat')
                    
                    # Phase 4: Export button (мутация: аудит logs.export)
                    self.export_button = ui.button(
                        'Экспорт',
                        icon='download',
                        on_click=authorized_callback(lambda: self._export_logs(), mutation=True),
                    ).props('flat')
                    
                    # Phase 4: Auto-refresh toggle
                    self.auto_refresh_toggle = ui.toggle(
                        {False: 'Авто', True: 'Авто'},
                        value=False,
                        on_change=authorized_callback(
                            lambda e: self._toggle_auto_refresh(e.value),
                            mutation=False,
                        ),
                    ).props('dense flat round').classes('w-20')
                    
                    ui.button(
                        icon='arrow_downward',
                        on_click=authorized_callback(self._toggle_auto_scroll, mutation=False),
                    ).props('flat round').tooltip('Автопрокрутка')

        # Область логов
        with ui.card().classes('w-full px-6 mt-4').props('flat bordered'):
            self.log_container = ui.column().classes('w-full')
            with self.log_container:
                self.log_area = ui.log().classes('w-full h-[500px] font-mono text-sm bg-grey-1 rounded')

        # Статистика
        with ui.row().classes('w-full px-6 mt-2'):
            self.status_label = ui.label('Выберите сервис для просмотра логов').classes('text-caption text-grey-7')
            self.period_label = ui.label('').classes('text-caption text-grey-7 ml-4')

    def _get_since_time(self, range_key: str) -> datetime:
        """Вычисление времени начала периода."""
        delta = self.TIME_RANGES.get(range_key, timedelta(hours=1))
        return datetime.now(timezone.utc) - delta

    async def _load_logs(self):
        """Загрузка логов через прикладной фасад LogOperations."""
        if not self.log_area:
            return

        service_name = self.service_select.value if self.service_select else None
        if not service_name:
            ui.notify('Выберите сервис', type='warning')
            return

        operations = self._log_operations()
        if operations is None:
            ui.notify('Сервис логов недоступен', type='negative')
            return

        # Phase 4: Show loading spinner
        self.loading = True
        if self.loading_spinner:
            self.loading_spinner.classes.remove('hidden')
        if self.export_button:
            self.export_button.props('disable')
        
        # Получаем период
        time_range = self.time_range_select.value if self.time_range_select else '1h'
        since = self._get_since_time(time_range)

        try:
            result = await operations.get_logs(
                service_name,
                tail=TailSpec.Lines(1000),
                since=since.isoformat(),
                principal=get_current_principal(),
            )
            if not result.is_ok:
                error = result.error
                if error is not None and error.kind == 'service_not_found':
                    ui.notify(f'Сервис {service_name} не найден', type='negative')
                else:
                    ui.notify(
                        f"Ошибка загрузки логов: {error.reason if error else 'unknown'}",
                        type='negative',
                    )
                self.status_label.set_text('Ошибка загрузки')
                return
            logs = result.ok or []
            self.logs_cache = logs

            # Отображаем
            self._display_logs()

            self.status_label.set_text(f'Загружено {len(logs)} записей')
            period = self.TIME_RANGES.get(time_range, timedelta(hours=1))
            self.period_label.set_text(f'Период: {natural_delta(period)} назад')
        except Exception as e:
            ui.notify(f'Ошибка загрузки логов: {e}', type='negative')
            self.status_label.set_text('Ошибка загрузки')
        finally:
            # Phase 4: Hide loading spinner
            self.loading = False
            if self.loading_spinner:
                self.loading_spinner.classes.add('hidden')
            if self.export_button:
                self.export_button.props('remove', 'disable')

    async def _export_logs(self):
        """Экспорт логов через LogOperations (аудит logs.export с principal)."""
        service_name = self.service_select.value if self.service_select else None
        if not service_name:
            ui.notify('Выберите сервис для экспорта', type='warning')
            return

        operations = self._log_operations()
        if operations is None:
            ui.notify('Сервис логов недоступен', type='negative')
            return

        try:
            result = await operations.export_logs(
                service_name,
                tail=TailSpec.All,
                principal=get_current_principal(),
            )
            if not result.is_ok or result.ok is None:
                error = result.error
                if error is not None and error.kind == 'service_not_found':
                    ui.notify(f'Сервис {service_name} не найден', type='negative')
                else:
                    ui.notify(
                        f"Ошибка экспорта: {error.reason if error else 'unknown'}",
                        type='negative',
                    )
                return
            export_path = result.ok
            ui.download(export_path)
            ui.notify(f'Экспорт завершён: {export_path.name}', type='positive')
        except Exception as e:
            logger.error("Log export UI failed: %s", type(e).__name__)
            ui.notify(f'Ошибка экспорта: {e}', type='negative')

    def _toggle_auto_refresh(self, enabled: bool):
        """Toggle auto-refresh polling."""
        self.auto_refresh = enabled
        
        if enabled:
            # Start the polling timer
            self._start_auto_refresh()
            ui.notify(f'Автообновление включено ({self.refresh_interval}с)', type='info', timeout=1500)
        else:
            # Stop the polling timer
            self._stop_auto_refresh()
            ui.notify('Автообновление выключено', type='info', timeout=1500)

    def _start_auto_refresh(self):
        """Start auto-refresh polling timer."""
        self._stop_auto_refresh()  # Ensure any existing timer is stopped
        
        async def poll():
            while self.auto_refresh:
                await self._load_logs()
                await asyncio.sleep(self.refresh_interval)
        
        self.refresh_timer = asyncio.create_task(poll())

    def _stop_auto_refresh(self):
        """Stop auto-refresh polling timer."""
        if self.refresh_timer:
            self.refresh_timer.cancel()
            self.refresh_timer = None

    def _display_logs(self):
        """Отображение логов."""
        if not self.log_area:
            return

        self.log_area.clear()
        
        search_term = (self.search_input.value or '').lower() if self.search_input else ''
        
        for log in self.logs_cache:
            # Фильтрация по поиску
            if search_term and search_term not in log.lower():
                continue
            
            # Форматирование
            formatted = self._format_log_entry(log)
            self.log_area.push(formatted)

    def _format_log_entry(self, log: str) -> str:
        """Форматирование записи лога."""
        # Определяем уровень лога
        log_lower = log.lower()
        prefix = '○'
        color_class = ''
        
        if 'error' in log_lower or 'exception' in log_lower or 'fatal' in log_lower:
            prefix = '✗'
            color_class = ' text-red'
        elif 'warning' in log_lower or 'warn' in log_lower:
            prefix = '!'
            color_class = ' text-yellow'
        elif 'debug' in log_lower:
            prefix = '⋯'
            color_class = ' text-grey'
        elif 'info' in log_lower:
            prefix = 'ℹ'
            color_class = ' text-blue'
        elif 'success' in log_lower or 'started' in log_lower or 'ready' in log_lower:
            prefix = '✓'
            color_class = ' text-green'

        return f'<span class="{color_class}">{prefix}</span> {log}'

    def _filter_logs(self):
        """Фильтрация логов по поиску."""
        self._display_logs()
        
        count = sum(1 for log in self.logs_cache 
                   if (self.search_input.value or '').lower() in log.lower())
        self.status_label.set_text(f'Найдено {count} из {len(self.logs_cache)}')

    def _clear_logs(self):
        """Очистка логов."""
        if self.log_area:
            self.log_area.clear()
        self.logs_cache = []
        self.status_label.set_text('Логи очищены')

    def _toggle_auto_scroll(self):
        """Переключение автопрокрутки."""
        self.auto_scroll = not self.auto_scroll
        ui.notify(
            f'Автопрокрутка {"включена" if self.auto_scroll else "выключена"}',
            type='info',
            timeout=1500
        )


async def render_logs_page():
    """Рендер страницы логов."""
    page = LogsPage()
    await page.render()
