"""Тесты T10: ``service list`` (офлайн-каталог) и ``info`` (сводка F14).

Слой use case + рендер (в процессе, без docker/сети):

======================================  =====================================
Блок                                    Что проверяет
======================================  =====================================
``TestListUseCase``                     каталог по фикстурам Прил. F: URL-таблица
                                        §4.4, регрессии ²/⁴ (мусор caddy,
                                        imap-proxy → «(порт-сервис, HTTP-роутинга
                                        нет)»), фильтр ``--visibility``
``TestCatalogJsonSchema``               JSON-схема ``service list`` §7
``TestCatalogTextRender``               текст-таблица §8: имя, VIS, роутинг/URL
``TestInfoUseCase``                     ``info`` при частичной/полной
                                        недоступности зависимостей — без
                                        исключений (всегда exit 0, §11.2);
                                        пути, окружение, ``project_root_source``
``TestInfoJsonSchema``                  JSON-схема ``info`` §7
``TestInfoTextRender``                  секции §8: CLI / Пути / Зависимости /
                                        Окружение
======================================  =====================================

Фикстуры — манифесты инвентаря Приложения F (F.3): все routing-типы +
``routing: none``; мусорные строки caddy (``https://tls``, ``@sentry``,
``localhost:8000``) в ``conf.d/`` — они не должны стать URL никогда (§11.6.3
регрессии ¹⁻²). Discovery получает ``AppConfig`` с явными путями; порты info
подменяются через ``Ctx``/конструктор (принцип §10.6, без патчей внутренних имён).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apps_platform.cli import Ctx, GlobalOpts, build_ctx
from apps_platform.commands.platform_ops import (
    InfoUseCase,
    caddy_status,
    environment_facts,
    info_paths,
    info_to_json,
    master_status,
    render_info,
    render_info_json,
    render_info_text,
)
from apps_platform.commands.service import (
    ListServicesUseCase,
    catalog_to_json,
    render_catalog,
    render_catalog_json,
    render_catalog_text,
)
from apps_platform.config import AppConfig, UserPrefs, resolve_project_root_source
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    DependencyStatus,
    EnvironmentFacts,
    FailureKind,
    InfoReport,
    MasterInfo,
    ObservationSource,
    ProjectRootSource,
    ServiceCatalog,
    Visibility,
)
from apps_platform.sources.filesystem import NO_HTTP_LABEL, FilesystemDiscovery


def _config(root: Path) -> AppConfig:
    """Тестовый ``AppConfig`` проекта с явными путями (без env ``SERVICES_ROOT``)."""
    return AppConfig(
        root=root,
        ops_config={"core_path": "_core", "services_path": "services"},
        master_url="http://localhost:8001",
        ssl_verify=True,
        api_token=None,
        user_prefs=UserPrefs(),
    )


#: Мусорные строки caddy (регрессия ² §11.6.3): из них URL не вычисляются никогда.
_CADDY_JUNK = """\
https://tls
https://@sentry
https://apps.openedu.urfu.ru@sentry
example.test {
    reverse_proxy http://localhost:8000
}
"""

#: Манифесты фикстур по инвентарю Прил. F (все routing-типы + `none`).
PROD_MANIFESTS = {
    "caddy": (
        "name: caddy\n"
        "visibility: core\n"
        "routing:\n"
        "  - type: port\n"
        "    port: 443\n"
        "    internal_port: 80\n"
        "    container_name: caddy\n"
    ),
    "master": (
        "name: platform-master\n"
        "display_name: Platform Master\n"
        "type: docker-compose\n"
        "visibility: internal\n"
        "routing:\n"
        "  - type: subfolder\n"
        "    base_domain: apps.example.test\n"
        "    path: /admin\n"
        "    internal_port: 8001\n"
        "    container_name: platform-master\n"
        "    strip_prefix: true\n"
        "health:\n"
        "  enabled: true\n"
        "  endpoint: /healthz\n"
        "backup:\n"
        "  enabled: true\n"
        '  schedule: "0 2 * * *"\n'
    ),
    "course-archive-explorer": (
        "name: course-archive-explorer\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: subfolder\n"
        "    base_domain: apps.example.test\n"
        "    internal_port: 8080\n"
        "    container_name: course-archive-explorer-frontend-1\n"
    ),
    "support": (
        "name: support\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: domain\n"
        "    domain: support.example.test\n"
        "    internal_port: 80\n"
        "    container_name: support-zammad-web\n"
        "health:\n"
        "  endpoint: /healthz\n"
        "backup:\n"
        "  enabled: false\n"
    ),
    "urfu-forms": (
        "name: urfu-forms\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: domain\n"
        "    domain: forms.example.test\n"
        "    internal_port: 8000\n"
        "    container_name: urfu_forms_backend\n"
    ),
    "imap-proxy": "name: imap-proxy\nvisibility: internal\nrouting: none\n",
}

#: Порядок каталога (v1): core, public, internal; внутри группы — по имени.
PROD_ORDER = ["caddy", "master", "course-archive-explorer", "support", "urfu-forms", "imap-proxy"]


def _write_service(root: Path, rel: str, manifest: str | None = None) -> Path:
    """Один сервис проекта: каталог + docker-compose.yml (+ service.yml, если задан)."""
    svc_dir = root / rel
    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    if manifest is not None:
        (svc_dir / "service.yml").write_text(manifest, encoding="utf-8")
    return svc_dir


def _make_prod_project(root: Path) -> None:
    """tmp-проект по инвентарю Прил. F + мусор caddy в conf.d + core-каталоги без манифеста."""
    _write_service(root, "_core/caddy", PROD_MANIFESTS["caddy"])
    _write_service(root, "_core/master", PROD_MANIFESTS["master"])
    _write_service(root, "services/public/support", PROD_MANIFESTS["support"])
    _write_service(root, "services/public/urfu-forms", PROD_MANIFESTS["urfu-forms"])
    _write_service(root, "services/public/course-archive-explorer", PROD_MANIFESTS["course-archive-explorer"])
    _write_service(root, "services/internal/imap-proxy", PROD_MANIFESTS["imap-proxy"])
    # Core-раскладка без service.yml (находка приёмки yoga): не сервисы.
    for junk in ("_core/backup", "_core/kopia", "_core/caddy.backup"):
        _write_service(root, junk)
    junk_dir = root / "_core" / "caddy" / "conf.d"
    junk_dir.mkdir()
    (junk_dir / "garbage.caddy").write_text(_CADDY_JUNK, encoding="utf-8")


@pytest.fixture
def prod_project(tmp_path: Path) -> Path:
    """Корень tmp-проекта по фикстурам Прил. F; discovery получает путь через ``AppConfig``."""
    _make_prod_project(tmp_path)
    return tmp_path


class TestListUseCase:
    """Офлайн-каталог (§4.7, §5.2): только ФС, URL-правило §4.4, фильтр VIS."""

    def test_catalog_matches_url_table_and_order(self, prod_project: Path) -> None:
        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()

        assert [entry.name for entry in result.entries] == PROD_ORDER
        entries = {entry.name: entry for entry in result.entries}
        assert entries["support"].url == "https://support.example.test"
        assert entries["urfu-forms"].url == "https://forms.example.test"
        assert entries["course-archive-explorer"].url == "https://apps.example.test/course-archive-explorer"
        assert entries["master"].url == "https://apps.example.test/admin"
        assert entries["caddy"].url is None
        assert entries["caddy"].routing_label == "порт 443"

    def test_regressions_caddy_junk_and_imap_proxy(self, prod_project: Path) -> None:
        """Регрессии ²/⁴: мусор caddy не становится URL; imap-proxy — «URL нет»."""
        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()

        imap = next(entry for entry in result.entries if entry.name == "imap-proxy")
        assert imap.url is None
        assert imap.routing_label == "(порт-сервис, HTTP-роутинга нет)"
        for entry in result.entries:
            rendered = (entry.url or "") + entry.routing_label
            assert "localhost" not in rendered
            assert "http://" not in rendered
            assert "https://tls" not in rendered
            assert "@sentry" not in rendered

    def test_visibility_filter(self, prod_project: Path) -> None:
        use_case = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project)

        public = use_case.run(visibility=Visibility.PUBLIC)
        internal = use_case.run(visibility=Visibility.INTERNAL)
        core = use_case.run(visibility=Visibility.CORE)

        assert [entry.name for entry in public.entries] == [
            "course-archive-explorer",
            "support",
            "urfu-forms",
        ]
        assert [entry.name for entry in internal.entries] == ["imap-proxy"]
        assert [entry.name for entry in core.entries] == ["caddy", "master"]
        for filtered in (public, internal, core):
            assert filtered.source is ObservationSource.FILESYSTEM

    def test_paths_are_relative_to_root(self, prod_project: Path) -> None:
        """JSON §7: ``path`` — относительно project root (``services/public/api``)."""
        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()

        entries = {entry.name: entry for entry in result.entries}
        assert entries["support"].path == Path("services/public/support")
        assert entries["support"].manifest_path == Path("services/public/support/service.yml")
        assert entries["caddy"].path == Path("_core/caddy")

    def test_core_layout_ignores_dirs_without_manifest(self, prod_project: Path) -> None:
        """Приёмка yoga: ``_core/*`` только с ``docker-compose.yml`` (backup/kopia/caddy.backup) — не сервисы."""
        extra = prod_project / "_core" / "extra"
        extra.mkdir()
        (extra / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()

        # Фикстура уже содержит core-каталоги без манифеста — порядок не меняется.
        assert [entry.name for entry in result.entries] == PROD_ORDER

    def test_core_service_with_manifest_without_compose_is_listed(self, prod_project: Path) -> None:
        """Core: каталог только с ``service.yml`` (без ``docker-compose.yml``) — сервис (паритет Master)."""
        contracts = prod_project / "_core" / "contracts"
        contracts.mkdir()
        (contracts / "service.yml").write_text("name: contracts\nvisibility: core\nrouting: none\n", encoding="utf-8")

        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()

        # Core-группа сортируется по имени: caddy < contracts < master.
        assert [entry.name for entry in result.entries] == ["caddy", "contracts", *PROD_ORDER[1:]]

    def test_without_root_paths_stay_absolute(self, prod_project: Path) -> None:
        result = ListServicesUseCase(FilesystemDiscovery(_config(prod_project))).run()

        support = next(entry for entry in result.entries if entry.name == "support")
        assert support.path.is_absolute()

    def test_missing_ops_config_fails_in_composition_root(self, tmp_path: Path) -> None:
        """Нет ops-конфига → ``config_not_found`` (exit 3) на сборке ``Ctx`` (composition root)."""
        empty = tmp_path / "empty"
        empty.mkdir()

        with pytest.raises(PlatformError) as excinfo:
            build_ctx(GlobalOpts(project_dir=empty), system_config_paths=())

        assert excinfo.value.code == "config_not_found"
        assert excinfo.value.exit_code == 3

    def test_env_placeholder_url_is_resolved_or_hidden(self, tmp_path: Path) -> None:
        """M7: неразрешённый ${VAR} в домене не выводится сырым; URL None + label."""
        _write_service(
            tmp_path,
            "services/public/envsvc",
            "name: envsvc\nvisibility: public\nrouting:\n  - type: domain\n"
            "    domain: ${UNRESOLVED_HOST}\n    container_name: envsvc-web\n",
        )
        discovery = FilesystemDiscovery(_config(tmp_path), env={})
        catalog = ListServicesUseCase(discovery, root=tmp_path).run()
        payload = catalog_to_json(catalog)

        entry = catalog.entries[0]
        assert entry.url is None
        assert entry.routing_label == "URL отсутствует"
        assert "${" not in json.dumps(payload, ensure_ascii=False)
        manifest = discovery.list_manifests()[0][1]
        assert "UNRESOLVED_HOST" in manifest.unresolved_env

    def test_env_placeholder_url_resolves_with_env(self, tmp_path: Path) -> None:
        _write_service(
            tmp_path,
            "services/public/envsvc",
            "name: envsvc\nvisibility: public\nrouting:\n  - type: auto_subdomain\n"
            "    base_domain: apps.example.test\n    container_name: envsvc-web\n",
        )
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(tmp_path), env={}), root=tmp_path).run()
        assert catalog.entries[0].url == "https://envsvc.apps.example.test"


class TestCatalogJsonSchema:
    """JSON-схема ``service list`` §7 tech spec (корень-объект, schema_version)."""

    def test_top_level_shape(self, prod_project: Path) -> None:
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        payload = catalog_to_json(catalog)

        assert payload["schema_version"] == 1
        assert payload["source"] == "filesystem"
        assert isinstance(payload["observed_at"], str)
        assert [item["name"] for item in payload["services"]] == PROD_ORDER  # type: ignore[index]

    def test_domain_service_entry(self, prod_project: Path) -> None:
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        payload = catalog_to_json(catalog)
        services = {item["name"]: item for item in payload["services"]}  # type: ignore[index]
        support = services["support"]

        assert support["visibility"] == "public"
        assert support["routing"] == "domain"
        assert support["url"] == "https://support.example.test"
        assert support["path"] == "services/public/support"
        assert support["routes"] == [
            {
                "type": "domain",
                "domain": "support.example.test",
                "internal_port": 80,
                "container_name": "support-zammad-web",
            }
        ]

    def test_subfolder_and_port_entries(self, prod_project: Path) -> None:
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        payload = catalog_to_json(catalog)
        services = {item["name"]: item for item in payload["services"]}  # type: ignore[index]

        assert services["master"]["routing"] == "subfolder"
        assert services["master"]["routes"][0]["base_domain"] == "apps.example.test"  # type: ignore[index]
        assert services["master"]["routes"][0]["path"] == "/admin"  # type: ignore[index]
        assert services["caddy"]["routing"] == "port"
        assert services["caddy"]["url"] is None
        assert services["caddy"]["routes"][0]["port"] == 443  # type: ignore[index]

    def test_port_service_none_routing(self, prod_project: Path) -> None:
        """Регрессия ⁴: ``routing: none`` → ``routing: none`` и ``url: null`` (§7)."""
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        payload = catalog_to_json(catalog)
        services = {item["name"]: item for item in payload["services"]}  # type: ignore[index]
        imap = services["imap-proxy"]

        assert imap["routing"] == "none"
        assert imap["url"] is None
        assert imap["routes"] == []

    def test_forgotten_routing_field_omits_routing_key(self, tmp_path: Path) -> None:
        """Забытое поле ``routing`` ≠ ``none`` (§5.2): ``routing`` не выдумывается."""
        _write_service(tmp_path, "services/public/legacy", "name: legacy\nvisibility: public\n")

        catalog = ListServicesUseCase(FilesystemDiscovery(_config(tmp_path)), root=tmp_path).run()
        payload = catalog_to_json(catalog)
        legacy = payload["services"][0]  # type: ignore[index]

        assert legacy["name"] == "legacy"
        assert "routing" not in legacy
        assert legacy["url"] is None

    def test_render_json_is_single_object_in_stdout(self, prod_project: Path) -> None:
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        out = render_catalog(catalog, fmt="json")

        assert out.stderr == ""
        parsed = json.loads(out.stdout)
        assert parsed == catalog_to_json(catalog)
        assert out == render_catalog_json(catalog)


class TestCatalogTextRender:
    """Текст-таблица §8: имя, VIS, роутинг/URL (колонка §4.4); без цвета."""

    def test_table_lists_all_services_with_labels(self, prod_project: Path) -> None:
        catalog = ListServicesUseCase(FilesystemDiscovery(_config(prod_project)), root=prod_project).run()
        out = render_catalog(catalog)

        assert out.stderr == ""
        assert out.stdout.startswith("SERVICE")
        assert "VIS" in out.stdout.splitlines()[0]
        assert "ROUTING / URL" in out.stdout.splitlines()[0]
        for name in PROD_ORDER:
            assert name in out.stdout
        assert NO_HTTP_LABEL in out.stdout
        assert "https://support.example.test" in out.stdout
        assert "http://" not in out.stdout
        assert "localhost" not in out.stdout

    def test_empty_catalog_renders_header_only(self) -> None:
        out = render_catalog_text(_empty_catalog())

        assert out.stdout.splitlines() == ["SERVICE  VIS  ROUTING / URL"]

    def test_render_dispatch_rejects_wrong_type(self) -> None:
        with pytest.raises(TypeError, match="ServiceCatalog"):
            render_catalog(object())


def _empty_catalog() -> ServiceCatalog:
    """Пустой ``ServiceCatalog`` — без сканирования ФС."""
    return ServiceCatalog(source=ObservationSource.FILESYSTEM, observed_at=datetime.now(UTC), entries=[])


class TestInfoUseCase:
    """``info`` (F14): деградации в отчёт, не в exit; факты путей/окружения."""

    @staticmethod
    def _ctx(
        root: Path,
        *,
        project_dir: Path | None = None,
        docker: object | None = None,
        master: object | None = None,
        lenient: bool = True,
    ) -> Ctx:
        adapters: dict[str, object] = {}
        if docker is not None:
            adapters["docker"] = docker
        if master is not None:
            adapters["master"] = master
        return build_ctx(
            GlobalOpts(project_dir=project_dir if project_dir is not None else root),
            adapters=adapters or None,
            system_config_paths=(),
            lenient=lenient,
        )

    def test_dead_environment_report_has_all_dependencies(self, tmp_path: Path) -> None:
        """Полностью мёртвое окружение → отчёт с причинами, без исключений."""
        empty = tmp_path / "empty"
        empty.mkdir()
        ctx = self._ctx(
            empty,
            docker=_FakeDocker(DependencyStatus(name="docker", available=False, note="docker недоступен")),
            master=_FakeMaster(MasterInfo(available=False, note="Master недоступен: connection refused.")),
        )

        report = InfoUseCase(ctx).run()  # не бросает — всегда exit 0 (§11.2)

        assert [dep.name for dep in report.dependencies] == ["docker", "caddy", "master"]
        by_name = {dep.name: dep for dep in report.dependencies}
        assert by_name["docker"].available is False
        assert by_name["docker"].note == "docker недоступен"
        assert by_name["master"].available is False
        assert by_name["master"].note == "Master недоступен: connection refused."
        assert by_name["caddy"].available is False
        assert by_name["caddy"].note is not None
        assert "conf.d" in by_name["caddy"].note

    def test_partial_availability(self, prod_project: Path) -> None:
        """Частичная доступность: живой Docker, мёртвый Master — причина в note."""
        ctx = self._ctx(
            prod_project,
            docker=_FakeDocker(DependencyStatus(name="docker", available=True, version="27.1.1")),
            master=_FakeMaster(
                MasterInfo(
                    available=True,
                    version="1.4.0",
                    api_version="v2",
                    compatible=False,
                    note="Версия API Master v2 несовместима с ожидаемой v3.",
                )
            ),
        )

        report = InfoUseCase(ctx).run()

        by_name = {dep.name: dep for dep in report.dependencies}
        assert by_name["docker"].available is True
        assert by_name["docker"].version == "27.1.1"
        assert by_name["master"].available is True
        assert by_name["master"].note == "Версия API Master v2 несовместима с ожидаемой v3."
        assert by_name["caddy"].available is True  # conf.d фикстур существует

    def test_master_incompatible_never_raises(self, prod_project: Path) -> None:
        ctx = self._ctx(
            prod_project,
            docker=_FakeDocker(DependencyStatus(name="docker", available=True)),
            master=_FakeMaster(MasterInfo(available=True, compatible=False, note="несовместим")),
        )

        report = InfoUseCase(ctx).run()

        assert report.dependencies  # несовместимость — в отчёте, не в исключении

    def test_caddy_status_by_conf_d(self, prod_project: Path) -> None:
        ok = caddy_status(prod_project)
        assert ok.name == "caddy"
        assert ok.available is True

        missing = caddy_status(prod_project / "elsewhere")
        assert missing.available is False
        assert missing.note is not None and "отсутствует" in missing.note

    def test_caddy_status_not_a_directory(self, tmp_path: Path) -> None:
        (tmp_path / "_core" / "caddy").mkdir(parents=True)
        (tmp_path / "_core" / "caddy" / "conf.d").write_text("", encoding="utf-8")

        status = caddy_status(tmp_path)

        assert status.available is False
        assert status.note is not None and "каталог" in status.note

    def test_paths_sources(self, prod_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("OPS_CONFIG_PATH", str(tmp_path / "custom-ops.yml"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))

        paths = info_paths(prod_project)

        assert paths.ops_config == tmp_path / "custom-ops.yml"
        assert paths.user_config == tmp_path / "xdg-config" / "platform" / "config.yml"
        assert paths.cache_dir == tmp_path / "xdg-cache" / "platform"
        assert paths.locks_dir == prod_project / ".platform-locks"
        assert paths.services_root == prod_project / "services"
        assert paths.core_root == prod_project / "_core"
        assert paths.caddy_conf_d == prod_project / "_core" / "caddy" / "conf.d"

    def test_environment_facts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setenv("PLATFORM_ENV", "staging")

        facts = environment_facts(no_color=False, ssl_verify=True)

        assert facts == EnvironmentFacts(
            no_color=True,
            term="xterm",
            platform_env="staging",
            ssl_verify=True,
            containerized=Path("/.dockerenv").exists(),
        )

    def test_environment_facts_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.delenv("TERM", raising=False)
        monkeypatch.delenv("PLATFORM_ENV", raising=False)

        facts = environment_facts(no_color=True, ssl_verify=False)

        assert facts.no_color is True  # --no-color тоже гасит цвет (§12.1)
        assert facts.term is None
        assert facts.platform_env is None
        assert facts.ssl_verify is False

    def test_master_status_maps_master_info(self) -> None:
        status = master_status(MasterInfo(available=False, note="x"))
        assert status == DependencyStatus(name="master", available=False, note="x")

    def test_master_status_maps_failure_kind_and_http_status(self) -> None:
        status = master_status(
            MasterInfo(
                available=False,
                note="Master недоступен: HTTP 503.",
                failure_kind=FailureKind.HTTP_NON_2XX,
                http_status=503,
            )
        )
        assert status.failure_kind is FailureKind.HTTP_NON_2XX
        assert status.http_status == 503

    def test_project_root_source_levels(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Источник резолвинга корня (flag|env|marker|config|cwd) — §3.3."""
        project = tmp_path / "project"
        project.mkdir()
        empty = tmp_path / "empty"
        empty.mkdir()
        cfg = tmp_path / "system.yml"
        cfg.write_text(f"project_root: {project}\n", encoding="utf-8")
        monkeypatch.delenv("OPS_PROJECT_ROOT", raising=False)

        assert resolve_project_root_source(project) is ProjectRootSource.FLAG
        monkeypatch.setenv("OPS_PROJECT_ROOT", str(project))
        assert resolve_project_root_source() is ProjectRootSource.ENV
        monkeypatch.delenv("OPS_PROJECT_ROOT")
        monkeypatch.chdir(project)
        (project / ".ops-root").write_text("", encoding="utf-8")
        assert resolve_project_root_source() is ProjectRootSource.MARKER
        (project / ".ops-root").unlink()
        monkeypatch.chdir(empty)
        assert resolve_project_root_source(system_config_paths=(cfg,)) is ProjectRootSource.CONFIG
        assert resolve_project_root_source(system_config_paths=()) is ProjectRootSource.CWD

    def test_report_carries_ctx_root_and_source(self, prod_project: Path) -> None:
        ctx = self._ctx(prod_project)
        report = InfoUseCase(ctx).run()

        assert report.project_root == prod_project
        assert report.project_root_source is ProjectRootSource.FLAG
        assert report.cli_version  # F14: версия CLI — только здесь


class _FakeDocker:
    """Подмена порта ``DockerReader`` через конструктор (принцип §10.6)."""

    def __init__(self, status: DependencyStatus) -> None:
        self._status = status

    def container_facts(self, ctx: object = None) -> list[object]:
        return []

    def service_stats(self, matches: list[object], ctx: object = None) -> list[object]:
        return []

    def engine_info(self) -> DependencyStatus:
        return self._status


class _FakeMaster:
    """Подмена порта ``MasterGateway``: ``info`` всегда отвечает типизированно."""

    def __init__(self, info: MasterInfo) -> None:
        self._info = info

    def info(self, ctx: object = None) -> MasterInfo:
        return self._info

    def health_snapshot(self, ctx: object = None) -> object:
        return None

    def last_backups(self, ctx: object = None) -> list[object]:
        return []


class TestInfoJsonSchema:
    """JSON-схема ``info`` §7 tech spec (корень-объект, schema_version)."""

    def _report(self, prod_project: Path) -> InfoReport:
        ctx = build_ctx(
            GlobalOpts(project_dir=prod_project),
            adapters={
                "docker": _FakeDocker(DependencyStatus(name="docker", available=True, version="27.1.1")),
                "master": _FakeMaster(MasterInfo(available=False, note="connection refused")),
            },
            system_config_paths=(),
            lenient=True,
        )
        return InfoUseCase(ctx).run()

    def test_top_level_shape(self, prod_project: Path) -> None:
        payload = info_to_json(self._report(prod_project))

        assert set(payload) == {
            "schema_version",
            "cli_version",
            "project_root",
            "project_root_source",
            "paths",
            "dependencies",
            "environment",
        }
        assert payload["schema_version"] == 1
        assert payload["project_root"] == prod_project.as_posix()
        assert payload["project_root_source"] == "flag"

    def test_paths_keys(self, prod_project: Path) -> None:
        payload = info_to_json(self._report(prod_project))

        assert set(payload["paths"]) == {  # type: ignore[arg-type]
            "ops_config",
            "user_config",
            "cache_dir",
            "locks_dir",
            "services_root",
            "core_root",
            "caddy_conf_d",
        }
        assert payload["paths"]["locks_dir"] == (prod_project / ".platform-locks").as_posix()  # type: ignore[index]
        assert payload["paths"]["services_root"] == (prod_project / "services").as_posix()  # type: ignore[index]
        assert payload["paths"]["core_root"] == (prod_project / "_core").as_posix()  # type: ignore[index]
        assert (
            payload["paths"]["caddy_conf_d"]
            == (  # type: ignore[index]
                prod_project / "_core" / "caddy" / "conf.d"
            ).as_posix()
        )

    def test_dependencies_shape(self, prod_project: Path) -> None:
        payload = info_to_json(self._report(prod_project))
        deps = payload["dependencies"]

        assert [item["name"] for item in deps] == ["docker", "caddy", "master"]  # type: ignore[index]
        docker, caddy, master = deps  # type: ignore[misc]
        assert docker == {"name": "docker", "version": "27.1.1", "available": True}
        assert set(caddy) == {"name", "version", "available"}  # type: ignore[arg-type]
        assert caddy["version"] is None
        assert master["available"] is False
        assert master["note"] == "connection refused"

    def test_dependency_failure_kind_and_http_status_additive(self, prod_project: Path) -> None:
        report = InfoReport(
            cli_version="1.0.0",
            project_root=prod_project,
            project_root_source=ProjectRootSource.FLAG,
            dependencies=[
                DependencyStatus(
                    name="master",
                    available=False,
                    note="Master недоступен: HTTP 503.",
                    failure_kind=FailureKind.HTTP_NON_2XX,
                    http_status=503,
                )
            ],
        )

        payload = info_to_json(report)
        dep = payload["dependencies"][0]  # type: ignore[index]
        assert dep["failure_kind"] == "http_non_2xx"
        assert dep["http_status"] == 503
        out = render_info_text(report)
        assert "http_non_2xx" in out.stdout
        assert "Master недоступен: HTTP 503." in out.stdout

    def test_environment_keys(self, prod_project: Path) -> None:
        payload = info_to_json(self._report(prod_project))

        assert set(payload["environment"]) == {  # type: ignore[arg-type]
            "no_color",
            "term",
            "platform_env",
            "ssl_verify",
            "containerized",
        }

    def test_render_json_matches_builder(self, prod_project: Path) -> None:
        report = self._report(prod_project)
        out = render_info(report, fmt="json")

        assert out.stderr == ""
        assert json.loads(out.stdout) == info_to_json(report)
        assert out == render_info_json(report)


class TestInfoTextRender:
    """Секции info §8: CLI / Пути / Зависимости / Окружение; причины видны."""

    def test_sections_and_dependency_notes(self, prod_project: Path) -> None:
        report = InfoReport(
            cli_version="1.0.0",
            project_root=prod_project,
            project_root_source=ProjectRootSource.MARKER,
            paths=info_paths(prod_project),
            dependencies=[
                DependencyStatus(name="docker", available=True, version="27.1.1"),
                DependencyStatus(name="master", available=False, note="Master недоступен: connection refused."),
            ],
            environment=EnvironmentFacts(no_color=True, term=None, platform_env=None, ssl_verify=True),
        )

        out = render_info_text(report)

        assert out.stderr == ""
        for section in ("CLI", "Пути", "Зависимости", "Окружение"):
            assert section in out.stdout
        assert "маркер .ops-root" in out.stdout
        assert "доступен 27.1.1" in out.stdout
        assert "Master недоступен: connection refused." in out.stdout
        assert "NO_COLOR:     включён" in out.stdout
        assert out == render_info(report)
