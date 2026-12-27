"""Страница деталей сервиса Platform Manager."""
from nicegui import ui

from app.application.service_operations import get_service_operations
from app.core.access import authorized_callback, get_current_principal
from app.ui.components.base import (
    create_header,
    create_status_chip,
    format_routing,
)


async def render_service_detail_page(service_name: str):
    """Рендер страницы деталей сервиса."""
    operations = get_service_operations()
    service = operations.get_service(service_name) if operations is not None else None

    create_header(title=f'📦 {service_name}')

    if not service:
        with ui.column().classes('w-full px-6 mt-12 items-center'):
            ui.label(f'Сервис {service_name} не найден').classes('text-h6 text-negative')
            ui.button(
                'К списку',
                icon='arrow_back',
                on_click=authorized_callback(lambda: ui.navigate.to('/services'), mutation=False),
            ).props('unelevated').classes('mt-4')
        return

    # Статус + действия
    with ui.card().classes('w-full px-6 mt-4').props('flat bordered'):
        with ui.row().classes('w-full items-center gap-3'):
            create_status_chip(service.status)
            ui.label(service.display_name or service.name).classes('text-h6')
            ui.space()
            ui.button(
                'Запустить',
                icon='play_arrow',
                on_click=authorized_callback(
                    lambda: _run_action(service.name, 'deploy'),
                    mutation=True,
                ),
            ).props('outline color=positive')
            ui.button(
                'Перезапустить',
                icon='refresh',
                on_click=authorized_callback(
                    lambda: _run_action(service.name, 'restart'),
                    mutation=True,
                ),
            ).props('outline')
            ui.button(
                'Остановить',
                icon='stop',
                on_click=authorized_callback(
                    lambda: _run_action(service.name, 'stop'),
                    mutation=True,
                ),
            ).props('outline color=negative')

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
        ui.button(
            'Логи сервиса',
            icon='description',
            on_click=authorized_callback(lambda: ui.navigate.to('/logs'), mutation=False),
        ).props('flat dense')
        ui.button(
            'Бэкапы',
            icon='backup',
            on_click=authorized_callback(lambda: ui.navigate.to('/backups'), mutation=False),
        ).props('flat dense')


def _info_row(label: str, value: str) -> None:
    """Строка «label: value» в карточке информации."""
    with ui.row().classes('w-full items-baseline gap-2 mb-1'):
        ui.label(label).classes('text-caption text-grey-7 w-56 shrink-0')
        ui.label(value).classes('text-body2')


async def _run_action(service_name: str, action: str):
    """Выполнение действия с сервисом через прикладной фасад."""
    operations = get_service_operations()
    if operations is None:
        ui.notify('Сервисный фасад недоступен', type='negative')
        return

    action_labels = {
        'deploy': 'Запуск',
        'restart': 'Перезапуск',
        'stop': 'Остановка',
    }
    action_label = action_labels.get(action)
    if action_label is None:
        return

    ui.notify(f'{action_label} {service_name}...', type='info')
    principal = get_current_principal()
    if action == 'deploy':
        result = await operations.deploy(service_name, principal=principal, build=True, pull=False)
    elif action == 'restart':
        result = await operations.restart(service_name, principal=principal)
    else:
        result = await operations.stop(service_name, principal=principal)

    payload = result.ok if result.is_ok else None
    success = (
        bool(payload.get('success')) or bool(payload.get('partial_success'))
        if isinstance(payload, dict)
        else False
    )
    if success:
        ui.notify(f'{service_name}: {action_label.lower()} успешно', type='positive')
        ui.navigate.reload()
    else:
        if result.error is not None and result.error.reason:
            msg = result.error.reason
        elif isinstance(payload, dict):
            msg = payload.get('message', 'Неизвестная ошибка')
        else:
            msg = 'Неизвестная ошибка'
        ui.notify(f'Ошибка: {msg}', type='negative')
