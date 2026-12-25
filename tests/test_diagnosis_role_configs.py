import json

import pytest

from backend.agent.diagnosis_role_registry import (
    DEFAULT_AGENT_CONFIG_ROOT,
    DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT,
    REQUIRED_PRODUCTION_ROLE_KEYS,
    DiagnosisRoleConfigError,
    DiagnosisRoleRegistry,
    create_default_diagnosis_role_registry,
)


def _role(role_key="cpu-performance-role", **overrides):
    value = {
        "role_key": role_key, "name": "CPU Role", "description": "CPU analysis",
        "domain": "cpu", "symptom_types": ["cpu_high"], "supported_scope_types": ["pod"],
        "prompt_files": ["cpu.md"], "skill_refs": [], "mcp_tool_refs": [], "tool_refs": [],
        "routing_priority": 1, "collaboration_policy": {"mode": "advisory", "parallel_execution": False},
        "risk_policy": {"default_level": "low", "direct_execution": "forbidden", "requires_safety_gate": True},
        "input_schema": {"type": "object"}, "output_schema": {"type": "object"},
        "version": "1.0.0", "status": "published",
    }
    value.update(overrides)
    return value


def _write(root, name, value):
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(json.dumps(value), encoding="utf-8")


def test_production_configuration_has_exact_explicit_role_keys():
    registry = create_default_diagnosis_role_registry()
    assert {role.role_key for role in registry.list_published()} == REQUIRED_PRODUCTION_ROLE_KEYS
    assert registry.config_root == DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT.resolve()
    assert registry.prompt_root == DEFAULT_AGENT_CONFIG_ROOT.resolve()


def test_production_roles_declare_real_mcp_tools_in_mcp_tool_refs():
    registry = create_default_diagnosis_role_registry()
    expected = {
        "cpu-performance-role": (
            "jvm_dashboard",
            "thread_top",
            "thread_stack",
            "jvm_info",
            "profiler_cpu",
        ),
        "application-performance-role": (
            "trace_method",
            "watch_method",
            "profiler_cpu",
        ),
        "jvm-diagnosis-role": ("jvm_info", "jvm_dashboard", "memory_info"),
        "memory-oom-role": ("memory_info", "jvm_info", "jvm_dashboard"),
        "thread-concurrency-role": ("deadlock_detect", "thread_stack", "thread_dump"),
        "k8s-workload-role": ("pod_status", "pod_metrics"),
    }

    for role_key, mcp_tool_refs in expected.items():
        role = registry.get_published(role_key)
        assert role.mcp_tool_refs == mcp_tool_refs
        assert not set(role.mcp_tool_refs) & set(role.tool_refs)


def test_direct_registry_uses_loaded_directory_as_its_prompt_root(tmp_path):
    (tmp_path / "cpu.md").write_text("prompt", encoding="utf-8")
    _write(tmp_path, "role.yaml", _role())

    registry = DiagnosisRoleRegistry()
    registry.load_directory(tmp_path)

    assert registry.prompt_root == tmp_path.resolve()
    assert registry.read_prompt_files(registry.get_published("cpu-performance-role")) == [
        ("cpu.md", "prompt")
    ]


def test_failed_reload_does_not_replace_existing_registry(tmp_path):
    good = tmp_path / "good"; _write(good, "cpu.yaml", _role()); (good / "cpu.md").write_text("prompt")
    registry = DiagnosisRoleRegistry(); registry.load_directory(good)
    broken = tmp_path / "broken"; _write(broken, "bad.yaml", _role(role_key="bad-role", status="invalid"))
    with pytest.raises(DiagnosisRoleConfigError): registry.load_directory(broken)
    assert registry.get_published("cpu-performance-role") is not None


@pytest.mark.parametrize(
    ("prompt", "error"),
    [
        ("missing.md", "does not exist"),
        ("../outside.md", "must not contain '..'"),
        ("/absolute.md", "must be relative"),
        (r"\\absolute.md", "must be relative"),
    ],
)
def test_prompt_paths_reject_missing_and_escaping_files(tmp_path, prompt, error):
    _write(tmp_path, "role.yaml", _role(prompt_files=[prompt]))
    with pytest.raises(DiagnosisRoleConfigError, match=error):
        DiagnosisRoleRegistry().load_directory(tmp_path)


@pytest.mark.parametrize("override", [
    {"status": "invalid"}, {"supported_scope_types": ["invalid"]},
    {"input_schema": {"command": "kubectl"}},
    {"risk_policy": {"default_level": "unsafe", "direct_execution": "allowed", "requires_safety_gate": False}},
])
def test_schema_status_scope_and_risk_policy_are_validated(tmp_path, override):
    _write(tmp_path, "role.yaml", _role(**override))
    with pytest.raises(DiagnosisRoleConfigError): DiagnosisRoleRegistry().load_directory(tmp_path)


def test_duplicate_keys_and_invalid_yaml_fail_closed(tmp_path):
    (tmp_path / "cpu.md").write_text("prompt", encoding="utf-8")
    _write(tmp_path, "a.yaml", _role()); _write(tmp_path, "b.yaml", _role())
    with pytest.raises(DiagnosisRoleConfigError, match="duplicate role_key"): DiagnosisRoleRegistry().load_directory(tmp_path)
    invalid_root = tmp_path / "invalid"
    invalid_root.mkdir(); (invalid_root / "bad.yaml").write_text("role_key: [broken", encoding="utf-8")
    with pytest.raises(DiagnosisRoleConfigError, match="invalid YAML"):
        DiagnosisRoleRegistry().load_directory(invalid_root)


def test_required_types_non_object_yaml_and_published_set_are_enforced(tmp_path):
    (tmp_path / "list.yaml").write_text("[]", encoding="utf-8")
    with pytest.raises(DiagnosisRoleConfigError, match="definition must be an object"):
        DiagnosisRoleRegistry().load_directory(tmp_path)
    (tmp_path / "list.yaml").unlink()
    invalid = _role(); invalid.pop("name"); _write(tmp_path, "invalid.yaml", invalid)
    with pytest.raises(DiagnosisRoleConfigError, match="missing required field 'name'"):
        DiagnosisRoleRegistry().load_directory(tmp_path)
    (tmp_path / "invalid.yaml").unlink(); (tmp_path / "cpu.md").write_text("prompt", encoding="utf-8")
    _write(tmp_path, "published.yaml", _role()); _write(tmp_path, "draft.yaml", _role("draft-role", status="draft"))
    registry = DiagnosisRoleRegistry(); registry.load_directory(tmp_path)
    assert [role.role_key for role in registry.list_published()] == ["cpu-performance-role"]
    assert registry.read_prompt_files(registry.get_published("cpu-performance-role")) == [("cpu.md", "prompt")]
    with pytest.raises(DiagnosisRoleConfigError, match="missing: missing-role"):
        registry.validate_published_set({"cpu-performance-role", "missing-role"})
    with pytest.raises(DiagnosisRoleConfigError, match="not published: draft-role"):
        registry.validate_published_set({"cpu-performance-role", "draft-role"})


def test_symlinked_prompt_escaping_root_is_rejected_or_skipped(tmp_path):
    outside = tmp_path.parent / "outside.md"; outside.write_text("outside", encoding="utf-8")
    link = tmp_path / "link.md"
    try: link.symlink_to(outside)
    except OSError: pytest.skip("symbolic links are unavailable")
    _write(tmp_path, "role.yaml", _role(prompt_files=["link.md"]))
    with pytest.raises(DiagnosisRoleConfigError, match="outside config root"):
        DiagnosisRoleRegistry().load_directory(tmp_path)
