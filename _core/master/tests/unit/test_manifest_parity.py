"""Parity-тест Master↔CLI на repo-level golden-контракте (T3.2, ADR-008 §4).

Читает тот же ``_core/contracts/manifest/manifest-routing-cases.json``, что и
``_core/platform-cli/tests/test_manifest_contract.py``: canonical entries,
effective visibility и коды диагностик обязаны совпадать на каждом кейсе.
Расхождение — красный CI в обоих проектах (spec-gate).
"""
import json
from pathlib import Path

import yaml

from app.services.routing_contract import (
    DEFAULT_AUTO_SUBDOMAIN_BASE,
    KNOWN_ROUTE_TYPES,
    normalize_manifest,
)

CONTRACT_DIR = Path(__file__).resolve().parents[3] / "contracts" / "manifest"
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


def _cases():
    return json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]


def test_all_golden_cases_match_expected():
    for case in _cases():
        result = normalize_manifest(
            yaml.safe_load(case["yaml"]),
            layout_visibility=case["layout_visibility"],
            service_ref=f"services/{case['layout_visibility']}/{case['service_name']}",
            service_name=case["service_name"],
        )
        expected = case["expected"]
        assert result.issue_code == expected.get("issue_code"), case["id"]
        assert result.routing == expected["routing"], case["id"]
        assert result.visibility == expected["visibility"], case["id"]
        assert result.routing_none is expected["routing_none"], case["id"]
        assert result.routing_present is expected["routing_present"], case["id"]
        assert sorted(diag.code for diag in result.diagnostics) == sorted(
            expected["diagnostic_codes"]
        ), case["id"]


def test_cases_cover_required_categories():
    categories = {case["category"] for case in _cases()}
    assert REQUIRED_CATEGORIES <= categories


def test_schema_matches_contract_constants():
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    contract = schema["x-contract"]
    assert contract["schema_version"] == 1
    assert set(contract["route_types"]) == set(KNOWN_ROUTE_TYPES)
    assert contract["defaults"]["auto_subdomain_base_domain"] == DEFAULT_AUTO_SUBDOMAIN_BASE
    assert contract["defaults"]["internal_port"] == 8000
    assert contract["defaults"]["strip_prefix"] is True
    entry_enum = set(schema["$defs"]["routingEntry"]["properties"]["type"]["enum"])
    assert entry_enum == set(KNOWN_ROUTE_TYPES)
    assert len(contract["legacy_normalization"]) >= 5
    assert len(contract["cross_field_rules"]) >= 5
    known_codes = set(contract["diagnostic_codes"]) | {"manifest/missing", "manifest/invalid-yaml"}
    for case in _cases():
        assert set(case["expected"]["diagnostic_codes"]) <= known_codes, case["id"]
