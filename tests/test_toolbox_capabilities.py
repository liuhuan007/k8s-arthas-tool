"""Diagnosis capability catalog tests."""

import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.core.diagnosis_capabilities import (
    AI_DIAGNOSIS,
    DIAGNOSIS_TOOLS,
    QUICK_TOOLS,
    SCENARIOS,
)
from models.db import Database
from services.authorization_service import AuthorizationService


@pytest.fixture
def capability_database(tmp_path):
    database = Database.for_path(tmp_path / "capabilities.db")
    database.initialize()
    return database


def test_quick_tools_count():
    assert len(QUICK_TOOLS) >= 5


def test_diagnosis_tools_count():
    assert len(DIAGNOSIS_TOOLS) >= 5


def test_scenarios_count():
    assert len(SCENARIOS) >= 3


def test_ai_diagnosis_count():
    assert len(AI_DIAGNOSIS) >= 1


def test_capability_fields():
    for capability in QUICK_TOOLS + DIAGNOSIS_TOOLS:
        assert "name" in capability
        assert "category" in capability
        assert "level" in capability
        assert "arthas_command" in capability
        assert capability["level"] in [1, 2]


def test_scenario_steps():
    for scenario in SCENARIOS:
        assert "steps_json" in scenario
        steps = json.loads(scenario["steps_json"])
        assert len(steps) >= 2
        for step in steps:
            assert "step" in step
            assert "command" in step
            assert "desc" in step


def test_risk_levels():
    valid_levels = {"low", "medium", "high"}
    all_capabilities = QUICK_TOOLS + DIAGNOSIS_TOOLS + SCENARIOS + AI_DIAGNOSIS
    for capability in all_capabilities:
        assert capability.get("risk_level") in valid_levels


def test_parameters_schema_valid():
    all_capabilities = QUICK_TOOLS + DIAGNOSIS_TOOLS + SCENARIOS
    for capability in all_capabilities:
        schema_text = capability.get("parameters_schema", "{}")
        if schema_text and schema_text != "{}":
            schema = json.loads(schema_text)
            assert isinstance(schema, list)
            for field in schema:
                assert "name" in field
                assert "label" in field


def test_seed_capabilities_idempotent(capability_database):
    count_before = capability_database.count("diagnosis_capabilities")

    capability_database.initialize()

    assert count_before > 0
    assert capability_database.count("diagnosis_capabilities") == count_before


def test_schema_initializes_capability_catalog(capability_database):
    count = capability_database.count("diagnosis_capabilities")
    assert count > 0

    categories = capability_database.fetch_all(
        "SELECT DISTINCT category FROM diagnosis_capabilities"
    )
    category_names = {row["category"] for row in categories}
    assert {"quick", "tool", "scenario", "ai"} <= category_names


def test_capability_api_list(capability_database):
    all_capabilities = capability_database.fetch_all(
        "SELECT * FROM diagnosis_capabilities ORDER BY level, id"
    )
    assert all_capabilities

    quick_capabilities = capability_database.fetch_all(
        "SELECT * FROM diagnosis_capabilities WHERE category = 'quick'"
    )
    assert len(quick_capabilities) >= 5

    tool_capabilities = capability_database.fetch_all(
        "SELECT * FROM diagnosis_capabilities WHERE category = 'tool'"
    )
    assert len(tool_capabilities) >= 5


def test_related_capabilities_format(capability_database):
    rows = capability_database.fetch_all(
        "SELECT id, name, related_capabilities FROM diagnosis_capabilities"
    )
    for row in rows:
        related = json.loads(row["related_capabilities"])
        assert isinstance(related, list)
        assert all(isinstance(capability_id, int) for capability_id in related)


def test_capability_access_policy_is_admin_public_or_private_owner_only():
    admin = SimpleNamespace(id=1, is_admin=True)
    owner = SimpleNamespace(id=7, is_admin=False)
    other_user = SimpleNamespace(id=8, is_admin=False)

    assert AuthorizationService.can_access_capability(admin, {"visibility": "private", "created_by": 8})
    assert AuthorizationService.can_access_capability(other_user, {"visibility": "public", "created_by": 7})
    assert AuthorizationService.can_access_capability(owner, {"visibility": "private", "created_by": 7})
    assert not AuthorizationService.can_access_capability(other_user, {"visibility": "private", "created_by": 7})
    assert not AuthorizationService.can_access_capability(owner, {"visibility": "group", "created_by": 7})


def test_capability_access_filter_uses_only_visibility_and_created_by():
    user = SimpleNamespace(id=7, is_admin=False)

    where_sql, params = AuthorizationService.capability_access_filter(user)

    assert where_sql == "(visibility = ? OR (visibility = ? AND created_by = ?))"
    assert params == ("public", "private", 7)
