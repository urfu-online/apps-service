"""Страница деталей сервиса Platform Manager."""
import asyncio

from nicegui import ui

from app.ui.components.base import (
    create_header,
    create_status_chip,
    format_routing,
)


async def render_service_detail_page(service_name: str):
    """Рендер страницы деталей сервиса."""
    from app.main import app

    service = app.state.discovery.get_service(service_name)

    create_header(title=f'📦 {service_name}')

    if not service:
        with ui.column().classes('w-full px-6 mt-12 items-center'):
            ui.label(f'Сервис {service_name} не найден').classes('text-h6 text-negative')
            ui.button('К списку', icon='arrow_back', on_click=lambda: ui.navigate.to('/services')) \
                .props('unelevated').classes('mt-4')
        return

    # Статус + действия
    with ui.card().classes('w-full px-6 mt-4').props('flat bordered'):
        with ui.row().classes('w-full items-center gap-3'):
            create_status_chip(service.status)
            ui.label(service.display_name or service.name).classes('text-h6')
            ui.space()
            ui.button('Запустить', icon='play_arrow', on_click=lambda: _run_action(service.name, 'deploy')) \
                .props('outline color=positive')
            ui.button('Перезапустить', icon='refresh', on_click=lambda: _run_action(service.name, 'restart')) \
                .props('outline')
            ui.button('Остановить', icon='stop', on_click=lambda: _run_action(service.name, 'stop')) \
                .props('outline color=negative')

    # Информация о сервисе
    with ui.card().classes('w-full px-6 mt-4').props('flat bordered'):
        ui.label('Информация').classes('text-subtitle1 mb-3')
        _info_row('Версия', service.version or '—')
        _info_row('Описание', service.description or '—')
        _info_row('Видимость', '🌍 Публичный' if service.visibility == 'public' else '🔒 Внутренний')
        _info_row('Маршруты', format_routing(service))
        _info_row('Последнее развёртывание',
                  service.last_deployed.strftime('%Y-%m-%d %H:%M UTC') if service.last_deployed else '—')
        _info_row('Контейнеры', ', '.join(service.container_ids) if service.container_ids else '—')

    # Бэкап и health
    with ui.row().classes('w-full px-6 mt-4 gap-4 items-stretch'):
        with ui.card().classes('flex-1 p-4').props('flat bordered'):
            ui.label('Бэкап').classes('text-subtitle1 mb-2')
            if service.backup and service.backup.enabled:
                ui.label(f'Расписание: {service.backup.schedule}').classes('text-body2')
                ui.label(f'Хранение: {service.backup.retention_days} дн.').classes('text-body2')
            else:
                ui.label('Отключён (секция backup в service.yml)').classes('text-body2 text-grey-7')
        with ui.card().classes('flex-1 p-4').props('flat bordered'):
            ui.label('Health check').classes('text-subtitle1 mb-2')
            if service.health and service.health.enabled:
                ui.label(f'Endpoint: {service.health.endpoint}').classes('text-body2')
                ui.label(f'Интервал: {service.health.interval}').classes('text-body2')
            else:
                ui.label('Отключён').classes('text-body2 text-grey-7')

    # Быстрые переходы
    with ui.row().classes('w-full px-6 mt-4 gap-2'):
        ui.button('Логи сервиса', icon='description', on_click=lambda: ui.navigate.to('/logs')) \
            .props('flat dense')
        ui.button('Бэкапы', icon='backup', on_click=lambda: ui.navigate.to('/backups')) \
            .props('flat dense')


def _info_row(label: str, value: str) -> None:
    """Строка «label: value» в карточке информации."""
    with ui.row().classes('w-full items-baseline gap-2 mb-1'):
        ui.label(label).classes('text-caption text-grey-7 w-56 shrink-0')
        ui.label(value).classes('text-body2')


async def _run_action(service_name: str, action: str):
    """Выполнение действия с сервисом (аналогично действиям в таблицах)."""
    from app.main import app

    service = app.state.discovery.get_service(service_name)
    if not service:
        ui.notify(f'Сервис {service_name} не найден', type='negative')
        return

    actions = {
        'deploy': ('Запуск', app.state.docker.deploy_service),
        'restart': ('Перезапуск', app.state.docker.restart_service),
        'stop': ('Остановка', app.state.docker.stop_service),
    }

    action_label, action_func = actions.get(action, ('Действие', None))
    if not action_func:
        return

    ui.notify(f'{action_label} {service_name}...', type='info')
    result = await action_func(service)

    if result.get('success'):
        ui.notify(f'{service_name}: {action_label.lower()} успешно', type='positive')
        ui.navigate.reload()
    else:
        ui.notify(f'Ошибка: {result.get("message", "Неизвестная ошибка")}', type='negative')
