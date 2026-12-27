"""Главная страница дашборда Platform Manager."""
from nicegui import ui

from app.application.service_operations import get_service_operations
from app.core.access import authorized_callback, get_current_principal
from app.ui.components.base import (
    create_header,
    create_stat_card,
    create_empty_state,
    format_routing,
)


async def render_main_page():
    """Рендер главной страницы дашборда."""
    operations = get_service_operations()
    services = operations.list_services() if operations is not None else []

    # Статистика
    total = len(services)
    running = sum(1 for s in services if s.status == "running")
    stopped = sum(1 for s in services if s.status == "stopped")
    public = sum(1 for s in services if s.visibility == "public")

    # Заголовок
    create_header()

    # Карточки статистики в одну линию
    with ui.row().classes('w-full px-6 gap-4 mt-4'):
        create_stat_card('Всего сервисов', str(total), '📦', 'primary')
        create_stat_card('Запущено', str(running), '🟢', 'positive')
        create_stat_card('Остановлено', str(stopped), '🔴', 'negative')
        create_stat_card('Публичных', str(public), '🌍', 'info')

    # Таблица сервисов с пагинацией (вместо карточек — избегаем WebSocket overflow)
    with ui.column().classes('w-full px-6 mt-6'):
        ui.label('Сервисы').classes('text-h6 font-medium mb-3')

        with ui.tabs().classes('w-full') as tabs:
            tab_all = ui.tab('Все')
            tab_public = ui.tab('Публичные')
            tab_internal = ui.tab('Внутренние')

        with ui.tab_panels(tabs, value=tab_all).classes('w-full'):
            with ui.tab_panel(tab_all):
                _render_services_table(services)

            with ui.tab_panel(tab_public):
                public_services = [s for s in services if s.visibility == "public"]
                _render_services_table(public_services)

            with ui.tab_panel(tab_internal):
                internal_services = [s for s in services if s.visibility == "internal"]
                _render_services_table(internal_services)


def _render_services_table(services):
    """Рендер таблицы сервисов с пагинацией (эффективно для WebSocket)."""
    if not services:
        create_empty_state(
            icon='📭',
            message='Нет сервисов для отображения',
            action_label='Обновить',
            on_action=authorized_callback(lambda: ui.navigate.reload(), mutation=False),
        )
        return

    columns = [
        {'name': 'status', 'label': '', 'field': 'status', 'align': 'center', 'style': 'width: 40px'},
        {'name': 'name', 'label': 'Название', 'field': 'name', 'align': 'left'},
        {'name': 'version', 'label': 'Версия', 'field': 'version', 'align': 'center', 'style': 'width: 80px'},
        {'name': 'routing', 'label': 'Маршруты', 'field': 'routing', 'align': 'left'},
        {'name': 'visibility', 'label': 'Тип', 'field': 'visibility', 'align': 'center', 'style': 'width: 100px'},
        {'name': 'actions', 'label': '', 'field': 'actions', 'align': 'center', 'style': 'width: 120px'},
    ]

    rows = []
    for service in services:
        rows.append({
            'name': service.display_name or service.name,
            'version': service.version or '—',
            'visibility': service.visibility,
            'routing': format_routing(service),
            'service_name': service.name,
            'status': service.status,
        })

    table = ui.table(
        columns=columns,
        rows=rows,
        row_key='name'
    ).classes('w-full').props('flat bordered').props(
        'pagination-label="Строк на странице" pagination-rows-per-page-options="5,10,20,50" '
        'pagination-rows-per-page=10'
    )

    # Статус бейдж
    table.add_slot('body-cell-status', '''
        <q-td :props="props">
            <q-badge :color="props.row.status === 'running' ? 'positive' :
                           props.row.status === 'stopped' ? 'negative' :
                           props.row.status === 'partial' ? 'warning' : 'grey'">
                {{ props.row.status === 'running' ? '▶' :
                   props.row.status === 'stopped' ? '■' :
                   props.row.status === 'partial' ? '●' : '?' }}
            </q-badge>
        </q-td>
    ''')

    # Visibility бейдж
    table.add_slot('body-cell-visibility', '''
        <q-td :props="props">
            <q-badge outline :color="props.row.visibility === 'public' ? 'info' : 'secondary'">
                {{ props.row.visibility === 'public' ? '🌍 Публичный' : '🔒 Внутренний' }}
            </q-badge>
        </q-td>
    ''')

    # Кнопки действий
    table.add_slot('body-cell-actions', '''
        <q-td :props="props">
            <div class="row q-gutter-xs justify-center">
                <q-btn flat dense round icon="visibility"
                       @click="$parent.$emit('view', props.row)"
                       color="primary" />
                <q-btn flat dense round icon="refresh"
                       @click="$parent.$emit('restart', props.row)" />
                <q-btn flat dense round :icon="props.row.status === 'running' ? 'stop' : 'play_arrow'"
                       @click="$parent.$emit('toggle', props.row)"
                       :color="props.row.status === 'running' ? 'negative' : 'positive'" />
            </div>
        </q-td>
    ''')

    table.on(
        'view',
        authorized_callback(
            lambda e: ui.navigate.to(f'/services/{e.args["service_name"]}'),
            mutation=False,
        ),
    )
    table.on(
        'restart',
        authorized_callback(
            lambda e: _handle_action(e.args["service_name"], 'restart'),
            mutation=True,
        ),
    )
    table.on(
        'toggle',
        authorized_callback(lambda e: _handle_toggle(e.args), mutation=True),
    )


async def _handle_toggle(args: dict):
    """Обработка кнопки запуска/остановки."""
    service_name = args["service_name"]
    status = args.get("status", "unknown")
    action = 'deploy' if status != 'running' else 'stop'
    await _handle_action(service_name, action)


async def _handle_action(service_name: str, action: str):
    """Обработка действий с сервисом через прикладной фасад."""
    operations = get_service_operations()
    if operations is None:
        ui.notify('Сервисный фасад недоступен', type='negative')
        return

    action_labels = {
        'deploy': 'Запуск...',
        'restart': 'Перезапуск...',
        'stop': 'Остановка...',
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
        action_done = {'deploy': 'запущен', 'restart': 'перезапущен', 'stop': 'остановлен'}.get(action, 'готово')
        ui.notify(f'{service_name} {action_done}', type='positive')
        ui.navigate.reload()
    else:
        if result.error is not None and result.error.reason:
            msg = result.error.reason
        elif isinstance(payload, dict):
            msg = payload.get('message', 'Неизвестная ошибка')
        else:
            msg = 'Неизвестная ошибка'
        ui.notify(f'Ошибка: {msg}', type='negative')
