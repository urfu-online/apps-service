"""Shell-логика install-server.sh / update-platform.sh (приёмка стенда yoga, п.5/п.9).

Юнит-проверки bash-блоков, которые помечены маркерами BEGIN/END в скриптах
корня репозитория (блок извлекается и исполняется настоящим bash):

- ``resolve_admin_password``: пароль переиспользуется из существующего
  ``.platform-credentials``, иначе генерируется новый — credentials не
  расходятся с реальным паролем пользователя admin (п.9);
- ``ensure_ops_master_url``: идемпотентная запись ``master_url:
  https://<domain>/admin`` в gitignored ``.ops-config.local.yml`` — CLI
  deep-merge'ит local-override поверх tracked ``.ops-config.yml`` (п.5);
- статические проверки: seed-скрипт выставляет пароль и существующему
  пользователю (EXISTS-ветка), файл credentials содержит публичный MASTER_URL.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

CORE_DIR = Path(__file__).resolve().parents[3]
REPO_ROOT = CORE_DIR.parent
INSTALL_SERVER = REPO_ROOT / "install-server.sh"
UPDATE_PLATFORM = REPO_ROOT / "update-platform.sh"


def _extract_block(script: Path, marker: str) -> str:
    """Бash-блок между ``# BEGIN:<marker>`` и ``# END:<marker>``."""
    text = script.read_text(encoding="utf-8")
    pattern = rf"# BEGIN:{marker}\n(.*?)# END:{marker}"
    match = re.search(pattern, text, re.DOTALL)
    assert match is not None, f"в {script.name} нет блока {marker}"
    return match.group(1)


def _run_bash(block: str, body: str) -> str:
    """Исполнить извлечённый блок + команду в bash; вернуть stdout (strip)."""
    result = subprocess.run(  # noqa: S603 — блок из того же репозитория
        ["bash", "-c", f"{block}\n{body}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"bash failed: {result.stderr}"
    return result.stdout.strip()


# ──────────────────────────────────────────────
# resolve_admin_password (install-server.sh, шаг 7)
# ──────────────────────────────────────────────


def test_resolve_admin_password_reuses_existing_credentials(tmp_path):
    creds = tmp_path / ".platform-credentials"
    creds.write_text(
        "# Platform API credentials\nMASTER_URL=https://x/admin\n"
        "API_TOKEN=1\nADMIN_USERNAME=admin\nADMIN_PASSWORD=OldS3cretPass123\n",
        encoding="utf-8",
    )
    block = _extract_block(INSTALL_SERVER, "ADMIN_PASSWORD_RESOLVE")
    password = _run_bash(block, f'resolve_admin_password "{creds}"')
    assert password == "OldS3cretPass123"


def test_resolve_admin_password_generates_when_no_credentials(tmp_path):
    block = _extract_block(INSTALL_SERVER, "ADMIN_PASSWORD_RESOLVE")
    password = _run_bash(block, f'resolve_admin_password "{tmp_path / "none"}"')
    # openssl rand -base64 18 | tr -d '/+=' | cut -c1-20 → 20 alphanumeric символов
    assert re.fullmatch(r"[A-Za-z0-9]{20}", password), password


def test_resolve_admin_password_ignores_empty_credentials_value(tmp_path):
    creds = tmp_path / ".platform-credentials"
    creds.write_text("ADMIN_PASSWORD=\nADMIN_USERNAME=admin\n", encoding="utf-8")
    block = _extract_block(INSTALL_SERVER, "ADMIN_PASSWORD_RESOLVE")
    password = _run_bash(block, f'resolve_admin_password "{creds}"')
    assert re.fullmatch(r"[A-Za-z0-9]{20}", password), password


def test_seed_script_sets_password_for_existing_user_too():
    """EXISTS-ветка seed-скрипта выставляет пароль: hash совпадает с файлом."""
    text = INSTALL_SERVER.read_text(encoding="utf-8")
    seed = text.split('SMOKE_ADMIN_PASSWORD="$ADMIN_PASSWORD"', 1)[1].split("\nPY\n", 1)[0]
    assert 'password = os.environ["SMOKE_ADMIN_PASSWORD"]' in seed
    # CREATED и EXISTS ветки обе присваивают user.password из одного значения
    assert seed.count("user.password = password") == 2


def test_credentials_file_uses_public_master_url():
    """MASTER_URL в .platform-credentials — публичный (через Caddy /admin),
    внутренний http://platform-master:8000 остаётся комментарием."""
    text = INSTALL_SERVER.read_text(encoding="utf-8")
    assert 'echo "MASTER_URL=https://${PLATFORM_DOMAIN}/admin"' in text
    assert "MASTER_INTERNAL_URL=http://platform-master:8000" in text


# ──────────────────────────────────────────────
# ensure_ops_master_url (install-server.sh, шаг 5)
# ──────────────────────────────────────────────

_URL = "https://apps.example.test/admin"


def test_ensure_ops_master_url_creates_file(tmp_path):
    target = tmp_path / ".ops-config.local.yml"
    block = _extract_block(INSTALL_SERVER, "OPS_LOCAL_MASTER_URL")
    _run_bash(block, f'ensure_ops_master_url "{target}" "{_URL}"')
    assert target.read_text(encoding="utf-8").strip().endswith(f"master_url: {_URL}")


def test_ensure_ops_master_url_updates_existing_key_keeps_rest(tmp_path):
    target = tmp_path / ".ops-config.local.yml"
    target.write_text(
        "environment: server\nsome_key: value\nmaster_url: http://localhost:8001\nother: 1\n",
        encoding="utf-8",
    )
    block = _extract_block(INSTALL_SERVER, "OPS_LOCAL_MASTER_URL")
    _run_bash(block, f'ensure_ops_master_url "{target}" "{_URL}"')
    content = target.read_text(encoding="utf-8")
    assert f"master_url: {_URL}" in content
    assert "http://localhost:8001" not in content
    assert "environment: server" in content
    assert "some_key: value" in content
    assert "other: 1" in content


def test_ensure_ops_master_url_appends_when_key_missing(tmp_path):
    target = tmp_path / ".ops-config.local.yml"
    target.write_text("environment: server\n", encoding="utf-8")
    block = _extract_block(INSTALL_SERVER, "OPS_LOCAL_MASTER_URL")
    _run_bash(block, f'ensure_ops_master_url "{target}" "{_URL}"')
    content = target.read_text(encoding="utf-8")
    assert "environment: server" in content
    assert f"master_url: {_URL}" in content


def test_ensure_ops_master_url_is_idempotent(tmp_path):
    target = tmp_path / ".ops-config.local.yml"
    block = _extract_block(INSTALL_SERVER, "OPS_LOCAL_MASTER_URL")
    _run_bash(block, f'ensure_ops_master_url "{target}" "{_URL}"')
    _run_bash(block, f'ensure_ops_master_url "{target}" "{_URL}"')
    content = target.read_text(encoding="utf-8")
    assert content.count("master_url:") == 1


@pytest.mark.parametrize("script", [INSTALL_SERVER, UPDATE_PLATFORM])
def test_update_platform_has_same_master_url_logic(script: Path):
    """update-platform.sh обеспечивает master_url так же, как install-server.sh."""
    text = script.read_text(encoding="utf-8")
    assert "ensure_ops_master_url" in text
    if script is UPDATE_PLATFORM:
        assert "ensure_cli_master_url" in text
        assert "PLATFORM_DOMAIN" in text
