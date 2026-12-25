from copy import deepcopy

import pytest

from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.knowledge_context_loader import KnowledgeContextLoader


class _Database:
    def __init__(self, skills):
        self.skills = deepcopy(skills)

    def fetch_all(self, sql, params=()):
        if "diagnosis_cases" in " ".join(sql.lower().split()):
            return []
        return []

    def fetch_one(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        if "from skill_registry" not in normalized:
            return None
        name = params[0]
        candidates = [
            row
            for row in self.skills
            if row["name"] == name and row["status"] == "published"
        ]
        return deepcopy(candidates[-1]) if candidates else None


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="order-service",
    )


def test_profile_yaml_binds_only_published_owner_or_builtin_skill_cards(tmp_path):
    service_dir = tmp_path / "services" / "prod" / "orders" / "order-service"
    service_dir.mkdir(parents=True)
    (service_dir / "PROFILE.yaml").write_text(
        """
service_name: order-service
skill_refs:
  - thread-analysis
  - draft-skill
  - other-owner-skill
  - builtin-skill
  - thread-analysis
""".strip(),
        encoding="utf-8",
    )
    database = _Database(
        [
            {
                "id": 1,
                "name": "thread-analysis",
                "version": "1.2.3",
                "description": "Analyze thread evidence",
                "package_digest": "a" * 64,
                "status": "published",
                "source": "custom",
                "created_by": 7,
            },
            {
                "id": 2,
                "name": "draft-skill",
                "version": "1.0.0",
                "description": "Draft",
                "package_digest": "b" * 64,
                "status": "draft",
                "source": "custom",
                "created_by": 7,
            },
            {
                "id": 3,
                "name": "other-owner-skill",
                "version": "1.0.0",
                "description": "Private",
                "package_digest": "c" * 64,
                "status": "published",
                "source": "custom",
                "created_by": 8,
            },
            {
                "id": 4,
                "name": "builtin-skill",
                "version": "1.0.0",
                "description": "Builtin",
                "package_digest": "d" * 64,
                "status": "published",
                "source": "builtin",
                "created_by": None,
            },
        ]
    )

    result = KnowledgeContextLoader(memory_root=tmp_path, database=database).load(
        _scope(),
        user_id=7,
    )

    assert result["skill_refs"] == [
        "thread-analysis",
        "draft-skill",
        "other-owner-skill",
        "builtin-skill",
    ]
    assert result["skill_cards"] == [
        {
            "name": "thread-analysis",
            "description": "Analyze thread evidence",
            "version": "1.2.3",
            "package_digest": "a" * 64,
        },
        {
            "name": "builtin-skill",
            "description": "Builtin",
            "version": "1.0.0",
            "package_digest": "d" * 64,
        },
    ]


def test_markdown_profile_does_not_create_implicit_skill_bindings(tmp_path):
    service_dir = tmp_path / "services" / "prod" / "orders" / "order-service"
    service_dir.mkdir(parents=True)
    (service_dir / "PROFILE.md").write_text(
        "# Service\nRecommended skill: thread-analysis",
        encoding="utf-8",
    )

    result = KnowledgeContextLoader(memory_root=tmp_path, database=_Database([])).load(
        _scope(),
        user_id=7,
    )

    assert result["skill_refs"] == []
    assert result["skill_cards"] == []


def test_profile_markdown_does_not_shadow_yaml_skill_refs(tmp_path):
    service_dir = tmp_path / "services" / "prod" / "orders" / "order-service"
    service_dir.mkdir(parents=True)
    (service_dir / "PROFILE.md").write_text("# Human profile", encoding="utf-8")
    (service_dir / "PROFILE.yaml").write_text(
        "service_name: order-service\nskill_refs:\n  - thread-analysis\n",
        encoding="utf-8",
    )
    database = _Database(
        [
            {
                "id": 1,
                "name": "thread-analysis",
                "version": "1.0.0",
                "description": "Thread analysis",
                "package_digest": "a" * 64,
                "status": "published",
                "source": "custom",
                "created_by": 7,
            }
        ]
    )

    result = KnowledgeContextLoader(memory_root=tmp_path, database=database).load(
        _scope(),
        user_id=7,
    )

    assert result["profile"] == "# Human profile"
    assert result["skill_refs"] == ["thread-analysis"]
    assert result["skill_cards"][0]["name"] == "thread-analysis"


def test_safe_segment_accepts_unicode_names_and_rejects_traversal():
    """平台按 kubeconfig 的真实集群名建立 memory 目录，中文集群/服务名是常态。
    拒绝中文段会让任何中文命名集群的诊断在计划阶段直接 409（实测：智慧集群 →
    ``unsafe memory scope segment``）；但路径分隔符、相对段、空段与超长段仍必须
    拒绝，防穿越语义不变。"""
    accept = KnowledgeContextLoader._safe_segment
    assert accept("智慧集群") == "智慧集群"
    assert accept("订单-service.v2") == "订单-service.v2"

    for bad in ("", " ", ".", "..", "../x", "a/b", "a\\b", "seg\x00ment", "x" * 129):
        with pytest.raises(ValueError):
            accept(bad)


def test_load_reads_memory_and_playbooks_under_unicode_scope(tmp_path):
    service_dir = tmp_path / "services" / "智慧集群" / "orders" / "订单服务"
    service_dir.mkdir(parents=True)
    (service_dir / "MEMORY.md").write_text("历史：spinCpu 是已知热点", encoding="utf-8")
    (service_dir / "PLAYBOOKS.md").write_text("步骤：先采样后解析", encoding="utf-8")
    (service_dir / "PROFILE.yaml").write_text(
        "service_name: 订单服务\nskill_refs:\n  - thread-analysis\n", encoding="utf-8"
    )

    result = KnowledgeContextLoader(memory_root=tmp_path, database=_Database([])).load(
        DiagnosisScope(
            scope_type="service",
            cluster_name="智慧集群",
            namespace="orders",
            service_name="订单服务",
        ),
        user_id=7,
    )

    assert "spinCpu" in result["semantic_memory"]
    assert "先采样后解析" in result["playbooks"]
    assert result["skill_refs"] == ["thread-analysis"]
