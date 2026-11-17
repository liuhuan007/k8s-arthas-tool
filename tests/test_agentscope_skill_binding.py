import json
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from backend.agent.agentscope_agent_factory import AgentScopeAgentFactory
import backend.agent.agentscope_agent_factory as factory_module
from backend.agent.agentscope_runtime_adapter import AgentScopeRuntimeAdapter
from backend.agent.diagnosis_role_contracts import DiagnosisRoleDefinition


def _role():
    return DiagnosisRoleDefinition(
        role_key="cpu-role",
        name="CPU Role",
        description="Analyze CPU evidence",
        domain="cpu",
        symptom_types=("cpu_high",),
        supported_scope_types=("service",),
        prompt_files=(),
        skill_refs=("thread-analysis", "cpu-profile"),
        mcp_tool_refs=(),
        tool_refs=(),
        routing_priority=10,
        collaboration_policy={"mode": "advisory"},
        risk_policy={"direct_execution": "forbidden"},
        input_schema={"type": "object"},
        output_schema={
            "type": "object",
            "properties": {
                "hypotheses": {"type": "array"},
                "observations": {"type": "array"},
                "inferences": {"type": "array"},
                "capability_requests": {"type": "array"},
                "unresolved_items": {"type": "array"},
                "confidence": {"type": "number"},
            },
            "required": [
                "hypotheses",
                "observations",
                "inferences",
                "capability_requests",
                "unresolved_items",
                "confidence",
            ],
            "additionalProperties": False,
        },
        version="1.0.0",
        status="published",
    )


class _Registry:
    def __init__(self, directory):
        self.directory = directory
        self.skill_root = directory.parents[1]
        self.calls = []

    @staticmethod
    def is_admin_user(user_id):
        return False

    def resolve_published_skill_directories(
        self,
        names,
        *,
        user_id,
        is_admin=False,
        expected_digests=None,
    ):
        self.calls.append((list(names), user_id, is_admin, dict(expected_digests or {})))
        return [self.directory]


class _KnowledgeLoader:
    def load_skill_bindings(self, scope, user_id):
        assert scope.scope_type == "service"
        assert user_id == 7
        return {
            "skill_refs": ["thread-analysis", "service-only"],
            "skill_cards": [
                {"name": "thread-analysis", "package_digest": "a" * 64},
                {"name": "service-only", "package_digest": "b" * 64},
            ],
        }


class _ReplySession:
    async def reply_text(self, payload, timeout_seconds):
        return json.dumps(
            {
                "hypotheses": [],
                "observations": [],
                "inferences": [],
                "capability_requests": [],
                "unresolved_items": [],
                "confidence": 0,
            }
        )


class _Factory:
    def __init__(self):
        self.calls = []

    def create_session(self, **payload):
        self.calls.append(payload)
        return _ReplySession()


def test_runtime_injects_only_role_and_service_profile_skill_intersection(tmp_path):
    skill_dir = tmp_path / "thread-analysis" / "1.0.0"
    skill_dir.mkdir(parents=True)
    registry = _Registry(skill_dir)
    factory = _Factory()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=factory,
        skill_registry=registry,
        knowledge_loader=_KnowledgeLoader(),
        timeout_seconds=30,
    )
    context = {
        "session_id": "session-1",
        "user_id": 7,
        "scope_key": "service:prod/orders/order-service",
        "scope": {
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": "order-service",
        },
        "problem": "CPU is high",
        "retrieved_context": {
            "skill_cards": [
                {"name": "cpu-profile", "package_digest": "c" * 64},
            ]
        },
    }

    result = adapter.analyze(_role(), context, [])

    assert result.status == "completed"
    assert registry.calls == [
        (["thread-analysis"], 7, False, {"thread-analysis": "a" * 64})
    ]
    assert factory.calls[0]["skill_directories"] == [skill_dir]
    assert factory.calls[0]["skill_digests"] == {str(skill_dir): "a" * 64}
    assert factory.calls[0]["skill_root"] == registry.skill_root


def test_factory_builds_readonly_local_skill_loader_without_live_tools(monkeypatch, tmp_path):
    created = {}

    class _Loader:
        def __init__(self, directory, scan_subdir=False):
            self.directory = directory
            self.scan_subdir = scan_subdir

    class _Toolkit:
        def __init__(self, **kwargs):
            created["toolkit"] = kwargs

    class _Value:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _Agent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    runtime = SimpleNamespace(
        Agent=_Agent,
        AgentState=_Value,
        ContextConfig=_Value,
        LocalSkillLoader=_Loader,
        ModelConfig=_Value,
        ReActConfig=_Value,
        TextBlock=type("TextBlock", (), {}),
        Toolkit=_Toolkit,
        UserMsg=type("UserMsg", (), {}),
    )
    monkeypatch.setattr(factory_module, "_load_agentscope_runtime", lambda: runtime)

    class _Model:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    monkeypatch.setitem(
        sys.modules,
        "backend.agent.agentscope_chat_model",
        SimpleNamespace(ModelGatewayChatModel=_Model),
    )
    skill_dir = tmp_path / "thread-analysis" / "1.0.0"
    skill_dir.mkdir(parents=True)
    skill_bytes = b"---\nname: thread-analysis\ndescription: Thread analysis\n---\n# Thread\n"
    (skill_dir / "SKILL.md").write_bytes(skill_bytes)
    digest = hashlib.sha256()
    encoded_path = b"SKILL.md"
    digest.update(len(encoded_path).to_bytes(4, "big"))
    digest.update(encoded_path)
    digest.update(len(skill_bytes).to_bytes(8, "big"))
    digest.update(skill_bytes)

    session = AgentScopeAgentFactory(completion_port=object()).create_session(
        role=SimpleNamespace(role_key="cpu-role", version="1.0.0"),
        system_prompt="safe",
        user_id=7,
        config_id=None,
        session_id="session-1:cpu-role",
        output_schema={"type": "object"},
        skill_directories=[skill_dir],
        skill_digests={str(skill_dir): digest.hexdigest()},
        skill_root=tmp_path,
    )

    toolkit = created["toolkit"]
    assert toolkit["tools"] == []
    assert toolkit["mcps"] == []
    assert toolkit["tool_groups"] == []
    assert len(toolkit["skills_or_loaders"]) == 1
    snapshot_path = Path(toolkit["skills_or_loaders"][0].directory)
    assert snapshot_path != skill_dir
    assert (snapshot_path / "SKILL.md").read_bytes() == skill_bytes
    assert toolkit["skills_or_loaders"][0].scan_subdir is False
    session.close()


def test_factory_rejects_skill_directory_outside_managed_root(monkeypatch, tmp_path):
    class _Value:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    runtime = SimpleNamespace(
        Agent=_Value,
        AgentState=_Value,
        ContextConfig=_Value,
        LocalSkillLoader=_Value,
        ModelConfig=_Value,
        ReActConfig=_Value,
        TextBlock=type("TextBlock", (), {}),
        Toolkit=_Value,
        UserMsg=type("UserMsg", (), {}),
    )
    monkeypatch.setattr(factory_module, "_load_agentscope_runtime", lambda: runtime)

    class _Model:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    monkeypatch.setitem(
        sys.modules,
        "backend.agent.agentscope_chat_model",
        SimpleNamespace(ModelGatewayChatModel=_Model),
    )
    managed_root = tmp_path / "managed"
    managed_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    skill_bytes = b"---\nname: outside\ndescription: Outside\n---\n# Outside\n"
    (outside / "SKILL.md").write_bytes(skill_bytes)
    digest = hashlib.sha256()
    encoded_path = b"SKILL.md"
    digest.update(len(encoded_path).to_bytes(4, "big"))
    digest.update(encoded_path)
    digest.update(len(skill_bytes).to_bytes(8, "big"))
    digest.update(skill_bytes)

    with pytest.raises(ValueError, match="escaped root"):
        AgentScopeAgentFactory(completion_port=object()).create_session(
            role=SimpleNamespace(role_key="cpu-role", version="1.0.0"),
            system_prompt="safe",
            user_id=7,
            config_id=None,
            session_id="session-1:cpu-role",
            output_schema={"type": "object"},
            skill_directories=[outside],
            skill_digests={str(outside): digest.hexdigest()},
            skill_root=managed_root,
        )
