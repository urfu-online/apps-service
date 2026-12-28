"""Health-роуты: явный ``GET /snapshot`` вместо NiceGUI catch-all.

CLI ``platform2 status`` дёргает ``/api/health/snapshot``; без явного роута
запрос проваливался в NiceGUI catch-all и писал WARNING в лог master.
"""

import pytest
from fastapi import HTTPException

from app.api.routes.health import get_health_snapshot, router


def test_snapshot_route_is_registered():
    paths = {route.path for route in router.routes}
    assert "/snapshot" in paths


async def test_snapshot_returns_explicit_404():
    with pytest.raises(HTTPException) as excinfo:
        await get_health_snapshot(current_user=object())
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "health snapshot not implemented"
