from __future__ import annotations

import asyncio
import copy
import json

import pytest
from collections.abc import Mapping

from api.mcp_proxy import mcp_source_revision_digest
from api.task_center import _capability_to_option, _tool_package_to_option
from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult
from backend.agent.diagnosis_role_registry import (
    DEFAULT_AGENT_CONFIG_ROOT,
    DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT,
    REQUIRED_PRODUCTION_ROLE_KEYS,
    DiagnosisRoleRegistry,
)
from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import AgentEvent, ContextBundle, DiagnosisScope
from services.agent_harness.diagnosis_planner import DiagnosisPlanner
from services.mcp_server import TOOLS, execute_tool, trusted_mcp_identity


USER_ID = 7
REGISTRATION_ID = 501
PARAMETERS_SCHEMA = {"type": "object", "additionalProperties": False}


class StaticScopeResolver:
    def resolve(self, scope: DiagnosisScope, user_id: int) -> DiagnosisScope:
        resolved = DiagnosisScope.from_dict(scope.to_dict())
        if resolved.scope_type in {"service", "workload", "pod"}:
            resolved.runtime_target = {"status": "resolved", "pod_name": "contract-pod"}
        return resolved


def _role_registry() -> DiagnosisRoleRegistry:
    registry = DiagnosisRoleRegistry(prompt_root=DEFAULT_AGENT_CONFIG_ROOT)
    registry.load_directory(DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT)
    registry.validate_published_set(set(REQUIRED_PRODUCTION_ROLE_KEYS))
    return registry


def _published_roles():
    roles = _role_registry().list_published()
    assert {role.role_key for role in roles} == set(REQUIRED_PRODUCTION_ROLE_KEYS)
    return roles


def _mcp_registration(registration_id: int, tools: list[dict], scope: dict | None = None) -> dict:
    scope = scope or {
        "scope_type": "service",
        "cluster_name": "cluster-cn",
        "namespace": "namespace-cn",
        "service_name": "service-cn",
    }
    normalized_tools = copy.deepcopy(tools)
    registration = {
        "id": registration_id,
        "user_id": USER_ID,
        "is_active": True,
        "connected": True,
        "expires_at": "2999-01-01T00:00:00+00:00",
        "scope_type": scope["scope_type"],
        "scope_json": scope,
        "allowed_tools_json": json.dumps([tool["name"] for tool in normalized_tools]),
        "tools": normalized_tools,
    }
    for tool in normalized_tools:
        tool["source_revision_digest"] = mcp_source_revision_digest(registration, tool)
    return registration


def _catalog_rows() -> dict:
    roles = _published_roles()
    skill_refs = sorted({ref for role in roles for ref in role.skill_refs})
    tool_refs = sorted({ref for role in roles for ref in role.tool_refs})
    mcp_refs = sorted({ref for role in roles for ref in role.mcp_tool_refs})
    real_tools = {tool["name"]: tool for tool in TOOLS}
    assert set(mcp_refs) <= set(real_tools)

    capabilities = []
    skills = []
    for index, reference in enumerate(skill_refs, 1):
        capability_id = 1000 + index
        capability = {
            "id": capability_id,
            "name": reference,
            "category": "diagnosis",
            "level": "contract",
            "handler_key": f"contract.{reference}",
            "status": "active",
            "risk_level": "low",
            "params_schema": json.dumps(PARAMETERS_SCHEMA),
            "evidence_expectations_json": json.dumps(["arthas_output"]),
        }
        option = _capability_to_option(capability)
        capabilities.append(capability)
        skills.append({
            "id": str(2000 + index),
            "capability_id": str(capability_id),
            "name": reference,
            "status": "published",
            "source_revision_digest": option["source_revision_digest"],
            "evidence_expectation": option["evidence_expectation"],
            "parameters_schema": option["parameters_schema"],
        })

    tool_options = []
    for index, reference in enumerate(tool_refs, 1):
        package = {
            "id": 3000 + index,
            "name": reference,
            "version": "1.0.0",
            "tool_type": "diagnosis",
            "status": "active",
            "launch_command": f"contract-{reference}",
            "parameters_schema": PARAMETERS_SCHEMA,
        }
        tool_options.append(package)

    return {
        "roles": roles,
        "capabilities": capabilities,
        "skills": skills,
        "tools": tool_options,
        "registrations": [_mcp_registration(
            REGISTRATION_ID,
            [real_tools[reference] for reference in mcp_refs],
        )],
    }


def _tool_options(catalog: dict) -> list[dict]:
    options = []
    for package in catalog["tools"]:
        option = _tool_package_to_option(package)
        for key in ("distributed", "source_revision_digest"):
            if key in package:
                option[key] = package[key]
        option["evidence_expectation"] = ["task_run"]
        options.append(option)
    return options


def _registry(catalog: dict | None = None, *, authorized: bool = True) -> CapabilityRegistry:
    catalog = catalog or _catalog_rows()
    return CapabilityRegistry(
        role_registry=_role_registry(),
        scope_resolver=StaticScopeResolver(),
        authorization_checker=lambda scope, user_id: authorized,
        task_center_provider=lambda **_: copy.deepcopy(_tool_options(catalog)),
        skill_provider=lambda **_: copy.deepcopy(catalog["skills"]),
        mcp_registration_provider=lambda **_: copy.deepcopy(catalog["registrations"]),
        platform_tool_provider=lambda **_: [],
    )


def _scope(role, scope_type: str | None = None) -> DiagnosisScope:
    scope_type = scope_type or ("service" if "service" in role.supported_scope_types else "node")
    if scope_type == "service":
        return DiagnosisScope(
            scope_type="service",
            cluster_name="cluster-cn",
            namespace="namespace-cn",
            service_name="service-cn",
        )
    if scope_type == "node":
        return DiagnosisScope(scope_type="node", cluster_name="cluster-cn", node_name="node-cn")
    return DiagnosisScope(scope_type="cluster", cluster_name="cluster-cn")


def _context(role, scope: DiagnosisScope) -> ContextBundle:
    return ContextBundle(
        session_id=f"session-{role.role_key}",
        user_id=USER_ID,
        scope=scope.to_dict(),
        runtime_target={"status": "resolved"},
        scope_key=scope.stable_key(),
        problem="Check runtime health",
        problem_analysis={"symptom": {"type": "latency"}},
    )


def _schema_value(schema: dict):
    if "const" in schema:
        return schema["const"]
    if "default" in schema:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    return {
        "string": "com.example.Contract",
        "integer": 1,
        "number": 1.0,
        "boolean": False,
        "array": [],
        "object": {},
    }.get(schema.get("type"), "")


def _valid_params(schema: Mapping) -> dict:
    schema = schema if isinstance(schema, Mapping) else PARAMETERS_SCHEMA
    properties = schema.get("properties") if isinstance(schema.get("properties"), Mapping) else {}
    return {
        name: _schema_value(child)
        for name, child in properties.items()
        if name in schema.get("required", [])
    }


def _requests(role, candidates=()) -> list[dict]:
    options = {
        (option.reference_type, option.reference_id): option
        for option in candidates
    }
    return [
        {
            "source": source,
            "source_id": reference,
            "params": _valid_params(options[(source, reference)].parameters_schema)
            if (source, reference) in options else {},
        }
        for source in ("skill", "mcp_tool", "tool")
        for reference in role.capability_refs[source]
    ]


def _result(role, requests: list[dict]) -> DiagnosisRoleResult:
    return DiagnosisRoleResult(
        role_key=role.role_key,
        role_version=role.version,
        hypotheses=[{"hypothesis_id": "h1", "title": "Runtime health"}],
        capability_requests=requests,
    )


def _plan(registry: CapabilityRegistry, role, requests: list[dict], scope: DiagnosisScope | None = None):
    scope = scope or _scope(role)
    return DiagnosisPlanner(max_steps=100).build_plan(
        _context(role, scope),
        [_result(role, requests)],
        registry.list_candidates(scope, role, USER_ID),
    )


def _single_candidate(registry: CapabilityRegistry, role, source_type: str, reference: str, scope: DiagnosisScope | None = None):
    candidates = registry.list_candidates(scope or _scope(role), role, USER_ID)
    matches = [
        option for option in candidates
        if option.reference_type == source_type and option.reference_id == reference
    ]
    assert len(matches) == 1, [option.to_dict() for option in matches]
    return matches[0]


def test_real_role_declarations_normalize_through_the_real_catalog_converters():
    registry = _registry()
    expected_sources = {
        "skill": {"diagnosis_capability"},
        "mcp_tool": {"mcp_tool"},
        "tool": {"tool_package"},
    }

    for role in _published_roles():
        candidates = registry.list_candidates(_scope(role), role, USER_ID)
        for source, references in role.capability_refs.items():
            for reference in references:
                option = _single_candidate(registry, role, source, reference)
                assert option.role_key == role.role_key
                assert option.source in expected_sources[source]
                assert option.scope_allowed
                assert option.available, option.unavailable_reason
                assert len(option.source_revision_digest) == 64
                assert "connection_id" not in option.parameters_schema.get("properties", {})
                assert "connection_id" not in option.parameters_schema.get("required", [])
                if reference == "profiler_cpu":
                    assert option.risk_level == "medium"
                    assert option.parameters_schema["properties"]["duration"]["const"] == 30
                    assert option.parameters_schema["properties"]["event"]["const"] == "cpu"
                    assert "session_id" not in option.parameters_schema["properties"]


def test_every_real_role_declaration_binds_through_the_planner():
    registry = _registry()
    for role in _published_roles():
        scope = _scope(role)
        requests = _requests(role, registry.list_candidates(scope, role, USER_ID))
        plan = _plan(registry, role, requests, scope)
        assert "unbound_capability_requests" not in plan.metadata, (role.role_key, plan.metadata)
        assert sorted(step.display["name"] for step in plan.steps) == sorted(
            request["source_id"] for request in requests
        ), (role.role_key, plan.to_dict())


@pytest.mark.parametrize(
    ("capability_request", "reason"),
    [
        ({"source": "mcp_tool", "source_id": "not_a_registered_capability", "params": {}},
         "capability_not_offered_to_role"),
        ({"source": "unknown", "source_id": "jvm_dashboard", "params": {}},
         "unknown_source_namespace"),
        ({"source": "mcp_tool", "source_id": "", "params": {}}, "missing_source_id"),
        ({"source": "tool_package", "source_id": "jvm_dashboard", "params": {}},
         "source_namespace_mismatch:mcp_tool"),
    ],
)
def test_invalid_role_requests_expose_precise_binding_failures(capability_request, reason):
    registry = _registry()
    role = registry.get_role("cpu-performance-role")
    plan = _plan(registry, role, [capability_request])
    assert plan.metadata["unbound_capability_requests"] == ({
        "role_key": role.role_key,
        "source": capability_request["source"],
        "source_id": capability_request["source_id"],
        "reason": reason,
    },)
    event = AgentEvent("plan", {"plan": plan.to_dict()}, session_id=plan.session_id, status="completed")
    payload = json.loads(json.dumps(event.to_dict()))["payload"]["plan"]
    assert payload["metadata"]["unbound_capability_requests"][0]["reason"] == reason


def test_duplicate_mcp_bare_reference_is_blocked_but_immutable_id_is_unique():
    catalog = _catalog_rows()
    role = _role_registry().get_published("cpu-performance-role")
    assert role is not None
    source_registration = catalog["registrations"][0]
    tool = next(tool for tool in source_registration["tools"] if tool["name"] == "jvm_dashboard")
    catalog["registrations"] = [
        _mcp_registration(REGISTRATION_ID, [tool]),
        _mcp_registration(REGISTRATION_ID + 1, [tool]),
    ]
    registry = _registry(catalog)

    ambiguous = _plan(registry, role, [{
        "source": "mcp_tool", "source_id": "jvm_dashboard", "params": {"refresh_count": 1},
    }])
    assert ambiguous.metadata["unbound_capability_requests"][0]["reason"] == "ambiguous_capability_reference"

    qualified = _plan(registry, role, [{
        "source": "mcp_tool",
        "source_id": f"mcp_tool:{REGISTRATION_ID}:jvm_dashboard",
        "params": {"refresh_count": 1},
    }])
    assert "unbound_capability_requests" not in qualified.metadata
    assert [(step.execution_source, step.source_id) for step in qualified.steps] == [
        ("mcp_tool", f"{REGISTRATION_ID}:jvm_dashboard"),
    ]


def _apply_unavailable_case(catalog: dict, case: str, role) -> None:
    registration = catalog["registrations"][0]
    if case == "mcp_inactive":
        registration["is_active"] = False
    elif case == "mcp_disconnected":
        registration["connected"] = False
    elif case == "scope_mismatch":
        registration["scope_json"]["service_name"] = "another-service"
    elif case == "forbidden":
        next(tool for tool in registration["tools"] if tool["name"] == "jvm_dashboard")["risk_level"] = "forbidden"
    elif case in {"distribution_required", "execution_adapter_missing", "source_revision_missing", "tool_inactive"}:
        tool = next(tool for tool in catalog["tools"] if tool["name"] == "jvm.gc_snapshot")
        if case == "distribution_required":
            tool["distributed"] = False
        elif case == "execution_adapter_missing":
            tool["id"] = "jvm.gc_snapshot"
        elif case == "source_revision_missing":
            tool["source_revision_digest"] = ""
        else:
            tool["status"] = "draft"
    elif case == "skill_unmapped":
        next(skill for skill in catalog["skills"] if skill["name"] == "gc-log-analysis")["capability_id"] = ""
    elif case == "skill_unpublished":
        next(skill for skill in catalog["skills"] if skill["name"] == "gc-log-analysis")["status"] = "draft"


@pytest.mark.parametrize(
    ("case", "role_key", "source_type", "reference", "scope_type", "authorized", "reason"),
    [
        ("mcp_inactive", "cpu-performance-role", "mcp_tool", "jvm_dashboard", None, True, "inactive"),
        ("mcp_disconnected", "cpu-performance-role", "mcp_tool", "jvm_dashboard", None, True, "mcp_disconnected"),
        ("scope_mismatch", "cpu-performance-role", "mcp_tool", "jvm_dashboard", None, True, "scope_mismatch"),
        ("forbidden", "cpu-performance-role", "mcp_tool", "jvm_dashboard", None, True, "capability_forbidden"),
        ("distribution_required", "gc-role", "tool", "jvm.gc_snapshot", None, True, "distribution_required"),
        ("execution_adapter_missing", "gc-role", "tool", "jvm.gc_snapshot", None, True, "execution_adapter_missing"),
        ("source_revision_missing", "gc-role", "tool", "jvm.gc_snapshot", None, True, "source_revision_missing"),
        ("tool_inactive", "gc-role", "tool", "jvm.gc_snapshot", None, True, "inactive"),
        ("skill_unmapped", "gc-role", "skill", "gc-log-analysis", None, True, "execution_adapter_missing"),
        ("skill_unpublished", "gc-role", "skill", "gc-log-analysis", None, True, "unpublished"),
        ("scope_not_supported", "gc-role", "tool", "jvm.gc_snapshot", "cluster", True, "scope_not_supported"),
        ("unauthorized", "gc-role", "tool", "jvm.gc_snapshot", None, False, "unauthorized_scope"),
    ],
)
def test_normalized_unavailable_candidates_remain_visible_in_plan_metadata(
    case, role_key, source_type, reference, scope_type, authorized, reason,
):
    catalog = _catalog_rows()
    role = _role_registry().get_published(role_key)
    assert role is not None
    _apply_unavailable_case(catalog, case, role)
    registry = _registry(catalog, authorized=authorized)
    scope = _scope(role, scope_type)
    option = _single_candidate(registry, role, source_type, reference, scope)
    assert option.unavailable_reason.get("code") == reason or (
        reason == "capability_forbidden" and option.risk_level == "forbidden"
    )

    plan = _plan(registry, role, [{
        "source": source_type,
        "source_id": reference,
        "params": _valid_params(option.parameters_schema),
    }], scope)
    assert plan.metadata["unbound_capability_requests"] == ({
        "role_key": role_key,
        "source": source_type,
        "source_id": reference,
        "reason": reason,
    },)


def test_registered_thread_dump_requires_an_owned_diagnosis_session(conformant_database):
    registry = _registry()
    role = registry.get_role("thread-concurrency-role")
    option = _single_candidate(registry, role, "mcp_tool", "thread_dump")
    assert option.available
    assert option.source_id == f"{REGISTRATION_ID}:thread_dump"

    with trusted_mcp_identity(USER_ID, REGISTRATION_ID):
        result = json.loads(asyncio.run(execute_tool(
            "thread_dump",
            {"session_id": "session-contract", "action_id": "action-contract"},
        )))
    assert result["status"] == "failed"
    assert result["reason_code"] == "diagnosis_access_denied"
    from models import db
    assert db.count("profiler_tasks") == db.count("task_logs") == 0


def test_production_catalog_binds_declared_skills_and_tools(conformant_database):
    from models import db

    db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "pytest-catalog-user", "x", "admin", "active"),
    )
    registry = CapabilityRegistry(
        role_registry=_role_registry(),
        scope_resolver=StaticScopeResolver(),
    )
    missing = []
    for role in _published_roles():
        scope = _scope(role)
        candidates = registry.list_candidates(scope, role, USER_ID)
        for source in ("skill", "tool"):
            for reference in role.capability_refs[source]:
                matches = [
                    option for option in candidates
                    if option.reference_type == source and option.reference_id == reference
                ]
                if len(matches) != 1:
                    missing.append({
                        "role_key": role.role_key,
                        "source": source,
                        "source_id": reference,
                        "reason": "missing" if not matches else "ambiguous_capability_reference",
                    })
                    continue
                option = matches[0]
                if option.available or not option.unavailable_reason.get("code"):
                    missing.append({
                        "role_key": role.role_key,
                        "source": source,
                        "source_id": reference,
                        "reason": "unavailable_reason_missing",
                    })
    assert not missing, json.dumps(missing, ensure_ascii=False, indent=2)


def test_task_center_default_options_exclude_draft_role_tools(conformant_database):
    from api.task_center import get_user_tool_options
    from backend.core.diagnosis_capabilities import ROLE_ANALYSIS_TOOL_PACKAGES

    default_options = get_user_tool_options(USER_ID, user_role="admin")
    catalog_options = get_user_tool_options(
        USER_ID, user_role="admin", include_unavailable=True,
    )
    default_names = {option["name"] for option in default_options}
    catalog_names = {option["name"] for option in catalog_options}

    assert not default_names.intersection(ROLE_ANALYSIS_TOOL_PACKAGES)
    assert set(ROLE_ANALYSIS_TOOL_PACKAGES) <= catalog_names


def test_production_mcp_declarations_bind_to_an_owned_registration(conformant_database):
    from models import db

    db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "pytest-catalog-user", "x", "admin", "active"),
    )
    references = sorted({
        reference
        for role in _published_roles()
        for reference in role.mcp_tool_refs
    })
    real_tools = {tool["name"]: tool for tool in TOOLS}
    registration = _mcp_registration(
        REGISTRATION_ID,
        [real_tools[reference] for reference in references],
    )
    registry = CapabilityRegistry(
        role_registry=_role_registry(),
        scope_resolver=StaticScopeResolver(),
        mcp_registration_provider=lambda **_: [registration],
    )
    missing = []
    for role in _published_roles():
        scope = _scope(role)
        candidates = registry.list_candidates(scope, role, USER_ID)
        for reference in role.mcp_tool_refs:
            matches = [
                option for option in candidates
                if option.reference_type == "mcp_tool" and option.reference_id == reference
            ]
            if len(matches) != 1 or not matches[0].available:
                missing.append({
                    "role_key": role.role_key,
                    "source": "mcp_tool",
                    "source_id": reference,
                    "reason": matches[0].unavailable_reason if matches else "missing",
                })
    assert not missing, json.dumps(missing, ensure_ascii=False, indent=2)
