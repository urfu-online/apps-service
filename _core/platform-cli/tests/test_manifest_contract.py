"""Тесты канонического manifest/routing контракта CLI (T3.2, ADR-008 §1–§4).

Parity-тест читает тот же repo-level набор
``_core/contracts/manifest/manifest-routing-cases.json``, что и Master
(``_core/master/tests/unit/test_manifest_parity.py``): одинаковые canonical
entries, effective visibility и коды диагностик на каждом golden-кейсе.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
import yaml

from apps_platform.core import manifest_contract
from apps_platform.core.models import (
    Diagnostic,
    FindingLevel,
    ManifestIssue,
    Routing,
    RoutingEntry,
    ServiceManifest,
    ServiceRef,
    Visibility,
)

CONTRACT_DIR = Path(__file__).resolve().parents[2] / "contracts" / "manifest"
CASES_FILE = CONTRACT_DIR / "manifest-routing-cases.json"
SCHEMA_FILE = CONTRACT_DIR / "manifest-routing.schema.json"

REQUIRED_CATEGORIES = {
    "valid",
    "invalid",
    "legacy",
    "unknown-type",
    "internal+path",
    "visibility-mismatch",
    "routing-none",
    "path-shadow",
    "invalid-name",
    "missing-visibility",
    "invalid-visibility",
    "container-name",
    "health-endpoint",
}


def _cases() -> list[dict]:
    return json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]


class TestGoldenParity:
    """Master↔CLI golden: canonical entries/visibility/диагностики совпадают."""

    def test_all_golden_cases_match_expected(self) -> None:
        for case in _cases():
            result = manifest_contract.normalize(
                yaml.safe_load(case["yaml"]),
                case["layout_visibility"],
                case["service_name"],
            )
            expected = case["expected"]
            canonical = [manifest_contract.routing_entry_to_dict(entry) for entry in result.routing]
            assert canonical == expected["routing"], case["id"]
            assert result.visibility is not None and result.visibility.value == expected["visibility"], case["id"]
            assert result.routing_none is expected["routing_none"], case["id"]
            assert result.routing_present is expected["routing_present"], case["id"]
            assert sorted(diag.code for diag in result.diagnostics) == sorted(expected["diagnostic_codes"]), case["id"]
            assert result.issue_code == expected.get("issue_code"), case["id"]

    def test_cases_cover_required_categories(self) -> None:
        categories = {case["category"] for case in _cases()}
        assert categories.issuperset(REQUIRED_CATEGORIES)

    def test_schema_matches_contract_constants(self) -> None:
        schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        contract = schema["x-contract"]
        assert contract["schema_version"] == 1
        assert set(contract["route_types"]) == manifest_contract.KNOWN_ROUTE_TYPES
        assert contract["defaults"]["auto_subdomain_base_domain"] == manifest_contract.DEFAULT_AUTO_SUBDOMAIN_BASE
        assert contract["defaults"]["internal_port"] == manifest_contract.DEFAULT_INTERNAL_PORT
        assert contract["defaults"]["strip_prefix"] is True
        entry_enum = set(schema["$defs"]["routingEntry"]["properties"]["type"]["enum"])
        assert entry_enum == manifest_contract.KNOWN_ROUTE_TYPES
        assert len(contract["legacy_normalization"]) >= 5
        assert len(contract["cross_field_rules"]) >= 5
        known_codes = set(contract["diagnostic_codes"]) | {"manifest/missing", "manifest/invalid-yaml"}
        for case in _cases():
            assert set(case["expected"]["diagnostic_codes"]) <= known_codes, case["id"]


class TestNormalize:
    """normalize(raw, layout_visibility, service_name) → NormalizeResult."""

    def test_effective_visibility_from_layout_and_declared_mismatch(self) -> None:
        raw = {
            "name": "bridge",
            "visibility": "public",
            "routing": [{"type": "domain", "domain": "internal.example.test", "container_name": "web"}],
        }
        result = manifest_contract.normalize(raw, "internal", "bridge")
        assert result.visibility is Visibility.INTERNAL
        assert result.manifest is not None
        assert result.manifest.visibility is Visibility.INTERNAL
        assert result.manifest.declared_visibility is Visibility.PUBLIC
        assert [diag.code for diag in result.diagnostics] == ["manifest/visibility-dir"]

    def test_auto_subdomain_canonical_and_default_base(self) -> None:
        raw = {
            "name": "auto-svc",
            "visibility": "public",
            "routing": [{"type": "auto_subdomain", "container_name": "auto-web"}],
        }
        result = manifest_contract.normalize(raw, "public", "auto-svc")
        entry = result.routing[0]
        assert entry.type is Routing.AUTO_SUBDOMAIN
        assert entry.base_domain == manifest_contract.DEFAULT_AUTO_SUBDOMAIN_BASE
        assert entry.internal_port == 8000
        assert entry.strip_prefix is True

    def test_legacy_auto_subdomain_only_without_type(self) -> None:
        raw = {
            "name": "legacy",
            "visibility": "public",
            "routing": [
                {"auto_subdomain": True, "auto_subdomain_base": "legacy.example.test", "container_name": "legacy-web"},
                {"type": "future", "auto_subdomain": True},
                {
                    "type": "domain",
                    "domain": "explicit.example.test",
                    "auto_subdomain": True,
                    "container_name": "explicit-web",
                },
            ],
        }
        result = manifest_contract.normalize(raw, "public", "legacy")
        assert [entry.type for entry in result.routing] == [Routing.AUTO_SUBDOMAIN, Routing.DOMAIN]
        assert result.routing[0].base_domain == "legacy.example.test"
        assert result.routing[1].domain == "explicit.example.test"
        codes = sorted(diag.code for diag in result.diagnostics)
        assert codes == ["manifest/legacy-field-ignored", "manifest/unknown-route-type"]

    def test_routing_none_valid_and_forgotten_warns(self) -> None:
        none_result = manifest_contract.normalize(
            {"name": "imap", "visibility": "internal", "routing": "none"}, "internal", "imap"
        )
        assert none_result.routing_none is True
        assert none_result.routing_present is True
        assert none_result.manifest is not None and none_result.manifest.routing == []
        assert [(diag.code, diag.level) for diag in none_result.diagnostics] == [
            ("manifest/routing", FindingLevel.NOTE)
        ]

        forgotten = manifest_contract.normalize({"name": "legacy", "visibility": "public"}, "public", "legacy")
        assert forgotten.routing_none is False
        assert forgotten.routing_present is False
        assert forgotten.manifest is not None and forgotten.manifest.routing is None
        assert [(diag.code, diag.level) for diag in forgotten.diagnostics] == [
            ("manifest/routing", FindingLevel.WARNING)
        ]

    def test_invalid_entry_dropped_but_other_entries_and_service_kept(self) -> None:
        raw = {
            "name": "svc",
            "visibility": "public",
            "routing": [
                {"type": "domain", "domain": "ok.example.test", "container_name": "web"},
                {"type": "domain", "container_name": "no-domain"},
                {"type": "subfolder", "path": "/m", "container_name": "sub"},
                {"type": "port", "container_name": "port"},
            ],
        }
        result = manifest_contract.normalize(raw, "public", "svc")
        assert result.manifest is not None
        assert [entry.domain for entry in result.routing] == ["ok.example.test"]
        assert sorted(diag.code for diag in result.diagnostics) == [
            "manifest/routing-entry",
            "manifest/routing-entry",
            "manifest/routing-entry",
        ]

    def test_non_mapping_is_fatal_invalid_yaml(self) -> None:
        result = manifest_contract.normalize("just a string", "public", "api")
        assert result.manifest is None
        assert result.issue_code == manifest_contract.ISSUE_INVALID_YAML
        assert "not-mapping" in (result.issue_detail or "")


class TestValidate:
    """validate(manifest) → list[Diagnostic] для ручных/нормализованных манифестов."""

    def test_path_for_internal_and_path_shadow(self) -> None:
        internal = ServiceManifest(
            name="bridge",
            visibility=Visibility.INTERNAL,
            routing=[
                RoutingEntry(
                    type=Routing.DOMAIN,
                    domain="bridge.example.test",
                    container_name="web",
                    internal_port=8000,
                ),
                RoutingEntry(
                    type=Routing.PATH,
                    domain="bridge.example.test",
                    path="/bridge",
                    container_name="bridge",
                    internal_port=8080,
                ),
            ],
        )
        diagnostics = manifest_contract.validate(internal)
        assert {(diag.code, diag.level) for diag in diagnostics} == {("manifest/path-for-internal", FindingLevel.ERROR)}

        shadow = ServiceManifest(
            name="shadow",
            visibility=Visibility.PUBLIC,
            routing=[
                RoutingEntry(
                    type=Routing.DOMAIN,
                    domain="shadow.example.test",
                    container_name="web",
                    internal_port=8000,
                ),
                RoutingEntry(
                    type=Routing.PATH,
                    domain="shadow.example.test",
                    path="/api",
                    container_name="api",
                    internal_port=8000,
                ),
                RoutingEntry(
                    type=Routing.PATH,
                    domain="shadow.example.test",
                    path="/api/v2",
                    container_name="api-v2",
                    internal_port=8000,
                ),
            ],
        )
        diagnostics = manifest_contract.validate(shadow)
        assert [diag.code for diag in diagnostics] == ["manifest/path-shadow"]
        assert diagnostics[0].level is FindingLevel.WARNING

    def test_routing_states_and_unresolved_env(self) -> None:
        explicit_none = ServiceManifest(name="imap", visibility=Visibility.INTERNAL, routing=[], routing_none=True)
        diagnostics = manifest_contract.validate(explicit_none)
        assert [(diag.code, diag.level) for diag in diagnostics] == [("manifest/routing", FindingLevel.NOTE)]

        forgotten = ServiceManifest(name="legacy", visibility=Visibility.PUBLIC)
        assert [diag.code for diag in manifest_contract.validate(forgotten)] == ["manifest/routing"]

        unresolved = ServiceManifest(
            name="env",
            visibility=Visibility.PUBLIC,
            routing=[
                RoutingEntry(
                    type=Routing.DOMAIN,
                    domain="${API_HOST}",
                    container_name="web",
                    internal_port=8000,
                )
            ],
            unresolved_env=("API_HOST",),
        )
        diagnostics = manifest_contract.validate(unresolved)
        assert [diag.code for diag in diagnostics] == ["manifest/unresolved-env"]
        assert "${" not in diagnostics[0].detail


class TestResolveEnvPlaceholder:
    """resolve_env_placeholder(value, env): env, иначе default, иначе (None, False)."""

    @pytest.mark.parametrize(
        ("value", "env", "expected"),
        [
            ("example.com", {}, ("example.com", True)),
            ("${HOST}", {"HOST": "env.example.test"}, ("env.example.test", True)),
            ("${HOST}", {}, (None, False)),
            ("${HOST:-fallback.example.test}", {}, ("fallback.example.test", True)),
            (
                "${HOST:-fallback.example.test}",
                {"HOST": "env.example.test"},
                ("env.example.test", True),
            ),
            ("${HOST:-}", {}, (None, False)),
            ("${A}/${B:-b}", {"A": "a"}, ("a/b", True)),
            ("${A}/${B:-b}", {"A": "a", "B": "bb"}, ("a/bb", True)),
            ("${A}/${B}", {"A": "a"}, (None, False)),
            (None, {}, (None, True)),
        ],
    )
    def test_resolution(self, value: str | None, env: dict[str, str], expected: tuple[str | None, bool]) -> None:
        assert manifest_contract.resolve_env_placeholder(value, env) == expected


class TestManifestIssueModel:
    """M7: ManifestIssue(ref, code, detail) — frozen и сохраняет исходный код."""

    def test_manifest_issue_fields_are_frozen(self) -> None:
        ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
        issue = ManifestIssue(ref=ref, code="invalid-yaml", detail="YAML syntax: bad")
        assert issue.code == "invalid-yaml"
        assert issue.detail == "YAML syntax: bad"
        with pytest.raises(dataclasses.FrozenInstanceError):
            issue.code = "other"  # type: ignore[misc]

    def test_diagnostic_defaults(self) -> None:
        diagnostic = Diagnostic(code="manifest/path-shadow", detail="x")
        assert diagnostic.level is FindingLevel.WARNING
        assert diagnostic.index is None
