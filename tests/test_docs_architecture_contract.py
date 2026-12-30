from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tools.check_docs_integrity import main, scan_docs


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / 'docs'
NEW_AUTHORITY = DOCS / 'specs' / '15-intelligent-diagnosis-agent-platform.md'
OLD_AUTHORITY = DOCS / 'specs' / '15-jvm-diagnosis-agent-platform.md'
POSITIONING = (
    '面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、'
    'Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、'
    '安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的'
    '差异化核心能力，但不是唯一诊断域。'
)
CHINESE_POSITIONING = (
    '面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、诊断角色框架、'
    'Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、'
    '安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的'
    '差异化核心能力，但不是唯一诊断域。'
)


def read_document(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding='utf-8')


def section_between(content: str, start: str, end: str | None = None) -> str:
    section_start = content.index(start)
    if end is None:
        return content[section_start:]
    section_end = content.index(end, section_start + len(start))
    return content[section_start:section_end]


def current_agentscope_two_x_authority_sections() -> dict[str, str]:
    runtime_contract = read_document(
        'docs/references/agentscope-2.0.4.post1-runtime-contract.md'
    )
    skill_authority = read_document(
        'docs/specs/12-skill-registry-workflow-engine-gateway.md'
    )
    agent_authority = read_document(
        'docs/specs/15-intelligent-diagnosis-agent-platform.md'
    )

    return {
        'runtime contract': runtime_contract,
        'skill authority': section_between(
            skill_authority,
            '## AgentScope Skill 资产对齐与版本门禁',
            '\n---',
        ),
        'agent authority': section_between(
            agent_authority,
            '## 16. AgentScope 可选推理运行时映射',
        ),
    }


def test_intelligent_diagnosis_spec_is_the_only_agent_platform_authority():
    assert NEW_AUTHORITY.exists()
    assert not OLD_AUTHORITY.exists()

    content = NEW_AUTHORITY.read_text(encoding='utf-8')
    required_contracts = (
        CHINESE_POSITIONING,
        '唯一的产品级 Agent 平台权威',
        'DiagnosisScope',
        'Diagnosis Agent Harness',
        'DiagnosisRole',
        'Model Gateway',
        '问题理解',
        '上下文组装',
        '诊断角色路由',
        'DiagnosisPlan',
        'DiagnosisAction',
        'SafetyGate',
        'Task Center',
        'Evidence',
        'facts',
        'inferences',
        'unresolved_items',
        '版本化诊断报告',
        '诊断案例',
        'data/memory/',
        'MemoryCandidate',
        '`/api/agent/*`',
        '`task_logs.id`',
        '`run_id`',
        '模型输出只能作为 inference，不能单独成为 Evidence',
    )
    for contract in required_contracts:
        assert contract in content

    for scope in ('service', 'workload', 'pod', 'node', 'cluster', 'incident'):
        assert f'`{scope}`' in content

    for domain in (
        'Java/JVM',
        '日志',
        'Kubernetes 资源与事件',
        '系统资源',
        '应用性能',
        '巡检与运维分析',
    ):
        assert domain in content


def test_authority_documents_have_explicit_non_overlapping_ownership():
    overview = read_document('docs/specs/01-system-overview.md')
    diagnosis_center = read_document('docs/specs/03-diagnosis-center.md')
    capability_governance = read_document(
        'docs/specs/12-skill-registry-workflow-engine-gateway.md'
    )

    for content in (overview, diagnosis_center, capability_governance):
        assert POSITIONING in content

    assert '平台定位、目标用户、总体架构、产品与模块边界、菜单/工作台关系、阶段范围和非功能通信策略' in overview
    assert 'Agent Harness 与诊断域契约以 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威' in overview
    assert '能力治理以 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 为权威' in overview
    assert '不定义 `DiagnosisScope`、诊断角色路由、Evidence Schema、报告版本或 Skill DSL' in overview

    assert '高级人工诊断工作台与 Agent 失败回退入口' in diagnosis_center
    assert '快速诊断' in diagnosis_center
    assert '场景执行' in diagnosis_center
    assert '诊断角色工具回退' in diagnosis_center
    assert '执行历史' in diagnosis_center
    for duplicated_heading in (
        '## 4. Skill系统设计',
        '### 4.6 Workflow Engine（技能编排器）',
        '## 8. 根因分析引擎（RCA）',
        '## 9. 知识推荐引擎',
        '## 10. LLM分析引擎',
    ):
        assert duplicated_heading not in diagnosis_center

    assert 'Capability Gateway' in capability_governance
    assert '兼容历史名称 `Agent Tool Gateway`' in capability_governance
    assert '不负责产品级 Agent 会话、诊断角色协调、问题理解、诊断报告或记忆' in capability_governance
    assert 'Task Center 执行交接' in capability_governance
    gateway_history_lines = [
        line for line in capability_governance.splitlines() if 'Agent Tool Gateway' in line
    ]
    assert gateway_history_lines == [
        '> 兼容历史名称 `Agent Tool Gateway` 仅用于说明既有接口来源；平台级权威边界统一称为 `Capability Gateway`。'
    ]


def test_overview_body_keeps_agent_and_capability_ownership_out_of_diagnosis_center():
    overview = read_document('docs/specs/01-system-overview.md')
    diagnosis_center = read_document('docs/specs/03-diagnosis-center.md')

    for forbidden in (
        '诊断中心 │  7. AI 分析 + 生成报告',
        '| **诊断中心** | 异常识别、能力推荐、诊断方案编排、AI RCA、报告生成、案例沉淀',
        '├── 🤖 AI 诊断（Level 4）',
        '└── ⚙️ 能力管理（管理员）',
        '    └── 知识库',
    ):
        assert forbidden not in overview

    assert '人工快速诊断、场景执行、诊断角色工具回退、原始结果/产物展示和执行历史' in overview
    assert '问题理解、诊断角色协调、诊断假设、计划、版本化报告、案例和记忆候选' in overview
    assert 'Skill、Workflow、MCP 与 Capability Gateway 管理入口' in overview

    for forbidden in ('AI RCA', '报告生成', '案例沉淀', '知识候选生成'):
        assert forbidden not in diagnosis_center


def test_capability_governance_examples_do_not_own_reasoning_or_bypass_task_center():
    capability_governance = read_document(
        'docs/specs/12-skill-registry-workflow-engine-gateway.md'
    )

    for forbidden in (
        'Agent理解诊断步骤',
        'Agent根据结果判断下一步',
        '生成诊断结论',
        '根本原因：',
        '优化建议：',
        "tool['handler'](params)",
        'return await self._execute_arthas_command(step)',
        'return await self._execute_kubectl(step)',
        "db.insert('task_logs'",
        "'handler': self._execute_capability",
    ):
        assert forbidden not in capability_governance

    for required in (
        'validated Skill metadata',
        'executable steps',
        'Evidence refs',
        'artifacts',
        'authorization → availability → SafetyGate → one Task Center run',
        'shared `run_context`',
        '`task_logs.id`',
        '`run_id`',
        'TaskExecutionGateway',
    ):
        assert required in capability_governance


def test_workflow_execute_api_is_only_a_governed_compatibility_adapter():
    capability_governance = read_document(
        'docs/specs/12-skill-registry-workflow-engine-gateway.md'
    )
    p0_api_table = section_between(
        capability_governance,
        '### 0.2 P0必须实现的API',
        '\n---',
    )
    workflow_api = section_between(
        capability_governance,
        '### 8.2 Workflow Engine API',
        '### 8.3 Capability Gateway API',
    )

    for section in (p0_api_table, workflow_api):
        assert 'POST /api/skills/orchestrator/execute' in section
        assert 'compatibility-only' in section
        assert 'Capability Gateway' in section
        assert 'SafetyGate' in section
        assert 'Task Center' in section
        assert '`task_logs.id`' in section
        assert '`run_id`' in section
        assert 'shared `run_context`' in section

    assert '非独立执行入口' in workflow_api
    assert '不得直接调用 Workflow Engine' in workflow_api
    assert 'authorization → availability → SafetyGate → one Task Center run' in workflow_api


def test_agent_authority_consumes_capabilities_and_uses_scope_as_the_core_object():
    agent_authority = read_document(
        'docs/specs/15-intelligent-diagnosis-agent-platform.md'
    )

    for forbidden in (
        '### 5.2 Skill 标准格式',
        '### 5.3 Skill 导入与维护',
        '### 6.2 Tool Gateway 执行链',
        '### 9.1 诊断中心',
        '### 9.3 Skill 管理中心',
        '### 9.4 MCP 管理中心',
        '导入 → 校验 → 草稿 → 测试 → 发布',
        '平台的业务核心对象不应只停留在 Pod 或连接，而应提升到 **Java Service**',
        '### ADR-001：平台对象从 Pod 提升到 Java Service',
    ):
        assert forbidden not in agent_authority

    for required in (
        '`DiagnosisScope` 是平台核心对象',
        'Agent Workbench 是产品主入口',
        'Diagnosis Center 是高级人工诊断与失败回退入口',
        'Agent-facing capability requirements',
        'DiagnosisAction envelope',
        'Evidence expectations',
        'Capability Gateway handoff',
        'non-Java workload',
        'Scope Workspace Contract',
        'baseline logs',
        'baseline Kubernetes resources/events',
        'baseline system resources',
        'baseline application performance',
        'baseline inspection/operations analysis',
        'deepest Java/JVM and Arthas specialization',
    ):
        assert required in agent_authority

    for scope in ('service', 'workload', 'pod', 'node', 'cluster', 'incident'):
        assert f'`{scope}` workspace' in agent_authority

    acceptance = section_between(
        agent_authority,
        '## 14. 验收标准',
        '## 15. 与其他文档关系',
    )
    for required in (
        'service/workload/pod/node/cluster/incident',
        '日志基线',
        'Kubernetes 资源与事件基线',
        '系统资源基线',
        '应用性能基线',
        '巡检与运维分析基线',
        'non-Java workload',
        'Java/JVM 与 Arthas 深度专项',
    ):
        assert required in acceptance


def test_api_plan_and_compression_follow_the_scope_centered_authority():
    api_design = read_document('docs/specs/07-api-design.md')
    implementation_plan = read_document(
        'docs/specs/15-intelligent-diagnosis-agent-platform.md'
    )
    compression = read_document('docs/DOCS_COMPRESSION.md')
    agent_api = section_between(
        api_design,
        '## 8. Agent Session API（P0 目标契约）',
        '\n---',
    )
    archive_candidates = section_between(
        compression,
        '## 4. 可删除或归档候选',
        '## 5. 后续压缩执行批次',
    )

    for required in (
        '`scope_type`',
        '`scope`',
        '`POST /api/agent/sessions`',
        '`POST /api/agent/sessions/{session_id}/messages`',
        '`POST /api/agent/sessions/{session_id}/run`',
        '`POST /api/agent/sessions/{session_id}/actions/{action_id}/confirm`',
        '`GET /api/agent/sessions/{session_id}/events`',
        '`GET /api/agent/sessions/{session_id}/reports`',
        'Capability Gateway',
        'Task Center',
        '`task_logs.id`',
        '`run_id`',
    ):
        assert required in agent_api

    for compatibility_route in ('/analyze', '/plan', '/confirm-action', '/execute'):
        assert compatibility_route not in agent_api

    assert CHINESE_POSITIONING in implementation_plan
    assert '`DiagnosisScope` 是平台核心对象' in implementation_plan
    assert '`DiagnosisRunOrchestrator`' in implementation_plan
    assert '`plan_start`' in implementation_plan
    assert '`memory_candidate_start`' in implementation_plan
    assert '本项目必须按 Arthas/JVM 诊断定位收敛' not in implementation_plan

    active_keep = section_between(
        compression,
        '## 3. 当前建议保留的 active 文档',
        '## 4. 可删除或归档候选',
    )
    assert '[`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md)' in active_keep
    assert '[`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md)' in active_keep
    assert '03-diagnosis-center.md' not in archive_candidates
    assert '12-skill-registry-workflow-engine-gateway.md' not in archive_candidates
    assert '### 4.1 可以优先从 active 目录删除的重复文件' in compression
    assert '### 4.2 建议归档但需先同步内容的文件' in compression
    assert '实施计划的重命名历史和契约测试中的旧路径不存在断言' in compression


def test_docs_index_records_reading_order_and_task_two_preservation():
    readme = read_document('docs/README.md')
    compression = read_document('docs/DOCS_COMPRESSION.md')
    ordered_authorities = (
        'docs/specs/01-system-overview.md',
        'docs/specs/15-intelligent-diagnosis-agent-platform.md',
        'docs/specs/03-diagnosis-center.md',
        'docs/specs/12-skill-registry-workflow-engine-gateway.md',
    )

    assert POSITIONING in readme
    positions = [readme.index(path) for path in ordered_authorities]
    assert positions == sorted(positions)
    assert 'Task 2 不物理删除或归档任何文档' in compression
    assert '保留旧 15 文档中的全部独有内容和既有未提交扩展' in compression
    assert '01 / 03 / 12 / 15' in compression


def test_no_effective_old_authority_filename_references_remain():
    excluded = {
        DOCS
        / 'archive'
        / 'plans'
        / '2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md',
        Path(__file__).resolve(),
    }
    roots = ('docs', 'tests', 'static', 'api', 'backend', 'services')
    matches = []
    excluded_directories = {
        '__pycache__',
        '.git',
        '.pytest_cache',
        '.mypy_cache',
        '.ruff_cache',
        'node_modules',
    }

    for root_name in roots:
        for path in (ROOT / root_name).rglob('*'):
            if (
                not path.is_file()
                or path.resolve() in excluded
                or any(part in excluded_directories for part in path.parts)
            ):
                continue
            raw_content = path.read_bytes()
            if b'\x00' in raw_content:
                continue
            content = raw_content.decode('utf-8', errors='ignore')
            if '15-jvm-diagnosis-agent-platform' in content:
                matches.append(path.relative_to(ROOT).as_posix())

    assert matches == []


def test_docs_integrity_cli_can_fail_on_broken_links(tmp_path, monkeypatch):
    docs_root = tmp_path / 'docs'
    docs_root.mkdir()
    (docs_root / 'index.md').write_text('[missing](missing.md)\n', encoding='utf-8')
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'check_docs_integrity.py',
            '--root',
            str(docs_root),
            '--fail-on-broken-links',
        ],
    )

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 1


def test_docs_integrity_cli_can_fail_on_active_archive_duplicates(tmp_path, monkeypatch):
    docs_root = tmp_path / 'docs'
    (docs_root / 'archive').mkdir(parents=True)
    (docs_root / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    (docs_root / 'archive' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'check_docs_integrity.py',
            '--root',
            str(docs_root),
            '--fail-on-active-duplicates',
        ],
    )

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 1


def test_active_docs_have_no_exact_archive_duplicates():
    assert scan_docs(DOCS)['exact_duplicates'] == []


def test_agentscope_two_x_contract_is_recorded_in_each_authority_document():
    authority_sections = current_agentscope_two_x_authority_sections()
    construction_model = (
        'agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + '
        'ContextConfig + ReActConfig'
    )
    mcp_boundary = (
        '即使 AgentScope `MCPClient` 能被 Toolkit 直接调用，生产 P0 也不得传入 '
        'live MCP client，仍只传递 capability descriptors/proposals。'
    )
    required_facts = (
        'agentscope==2.0.4.post1',
        'Python 3.11',
        construction_model,
        'Agent.__init__',
        '不接收独立 `formatter` 参数',
        'AgentCoordinator',
        'skills_or_loaders',
        'agentscope.skill.LocalSkillLoader',
        'agentscope.tool._builtin.SkillViewer',
        'agentscope.workspace.LocalWorkspace',
        'Skill.markdown',
        '只读、非 MCP',
        '不自动执行 `scripts/`',
        '.mcp',
        'skills/',
        'sessions/',
        'SHA-256',
        '全目录 digest',
        'data/skills/',
        'package_manifest_json',
        'PROFILE.yaml.skill_refs',
        'frontmatter',
        'CapabilityRegistry -> SafetyGate -> ActionExecutor -> '
        'Task Center -> task_logs.id（对外 run_id） -> Evidence',
    )

    combined = '\n'.join(authority_sections.values())
    for required_fact in required_facts:
        assert required_fact in combined, required_fact
    assert mcp_boundary in combined

    for required_fact in ('SubAgentTemplate', 'TeamCreate', 'AgentCreate', 'TeamSay'):
        assert required_fact in authority_sections['agent authority']

    assert 'RequireExternalExecutionEvent' in authority_sections['runtime contract']
    assert 'RequireExternalExecutionEvent' in authority_sections['agent authority']


def test_agentscope_single_role_authorities_record_proven_runtime_and_deferrals():
    authorities = {
        'runtime contract': read_document(
            'docs/references/agentscope-2.0.4.post1-runtime-contract.md'
        ),
        'agent authority': read_document(
            'docs/specs/15-intelligent-diagnosis-agent-platform.md'
        ),
    }
    required_runtime_facts = (
        'AGENT_ROLE_RUNTIME=agentscope',
        'AgentScopeAgentFactory',
        'ModelGatewayChatModel',
        'DefaultModelGatewayCompletionPort',
        'Agent.reply()',
        'Toolkit(tools=[], skills_or_loaders=[LocalSkillLoader(...)], mcps=[], tool_groups=[])',
        'ReActConfig(max_iters=1)',
        'request cannot select runtime',
        'fail closed without builtin fallback',
    )

    combined = '\n'.join(authorities.values())
    for required_fact in required_runtime_facts:
        assert required_fact in combined, required_fact
    for deferred_item in (
        'LocalWorkspace',
        'SubAgentTemplate + TeamCreate + AgentCreate + TeamSay',
    ):
        assert deferred_item in authorities['agent authority']


def test_completed_single_role_design_rejects_stale_preimplementation_claims():
    historical_design = (
        ROOT
        / 'docs/archive/specs/'
        / '2026-07-21-agentscope-single-role-runtime-design.md'
    )
    design = read_document(
        'docs/references/agentscope-2.0.4.post1-runtime-contract.md'
    )
    stale_claims = (
        '当前 AgentScope adapter 必须注入外部 `analysis_driver`',
        '没有创建真实 `agentscope.agent.Agent`',
        '`AgentCoordinator` 当前明确拒绝 AgentScope 使用 Model Gateway',
        '实际始终使用 builtin',
        '没有 Model Gateway-backed `ChatModelBase` 实现',
        '没有真实 AgentScope Agent.reply 集成测试',
    )

    assert not historical_design.exists()
    assert 'The verified P0 implementation' in design
    for stale_claim in stale_claims:
        assert stale_claim not in design


def test_completed_single_role_plan_matches_version_and_task_log_authority():
    historical_plan = (
        ROOT
        / 'docs/archive/plans/'
        / '2026-07-21-agentscope-single-role-runtime-implementation-plan.md'
    )
    contract = read_document(
        'docs/references/agentscope-2.0.4.post1-runtime-contract.md'
    )

    assert not historical_plan.exists()
    assert 'agentscope==2.0.4.post1' in contract
    assert 'AgentDelegationTask.id' in contract
    assert 'AGENT_ROLE_RUNTIME=agentscope' in contract


def test_single_role_completion_audit_cites_exact_final_review_evidence():
    audit = read_document(
        'docs/release/agentscope-single-role-completion-audit.md'
    )
    exact_tests = (
        'test_missing_agentscope_distribution_imports_no_agentscope_submodule',
        'test_mismatched_agentscope_distribution_imports_no_agentscope_submodule',
        'test_factory_builds_fresh_real_sessions_without_shared_task_state',
        'test_default_factory_object_graph_has_only_bounded_analysis_authority',
        'test_agentscope_success_log_uses_coordinator_task_id_not_request_context',
        'test_agentscope_failure_log_uses_same_task_id_not_request_context',
        'test_completed_single_role_design_rejects_stale_preimplementation_claims',
        'test_completed_single_role_plan_matches_version_and_task_log_authority',
    )

    for test_name in exact_tests:
        assert test_name in audit
    assert '2048/20-message/reused-session' in audit
    assert 'deferred non-blocking coverage' in audit


def test_agentscope_current_sections_do_not_regress_to_one_x_contracts():
    readme = read_document('docs/README.md')
    compression = read_document('docs/DOCS_COMPRESSION.md')
    current_sections = {
        **current_agentscope_two_x_authority_sections(),
        'docs index': section_between(readme, '## 7. AgentScope 2.x 契约'),
        'compression record': section_between(
            compression,
            '## 9. AgentScope 2.x 契约',
        ),
    }
    forbidden_one_x_contracts = (
        'agentscope==1.0.21',
        'ReActAgent',
        'InMemoryMemory',
        'MsgHub',
    )

    for section_name, content in current_sections.items():
        for forbidden_contract in forbidden_one_x_contracts:
            if section_name == 'runtime contract':
                continue
            assert forbidden_contract not in content, (
                f'{section_name}: {forbidden_contract} is not a 2.x contract'
            )


def test_active_completion_plan_defers_only_agentscope_2x_team_api():
    completion_plan = (
        ROOT
        / 'docs/archive/plans/'
        / '2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md'
    )
    authority = read_document(
        'docs/specs/15-intelligent-diagnosis-agent-platform.md'
    )
    team_api = 'SubAgentTemplate + TeamCreate + AgentCreate + TeamSay'

    assert not completion_plan.exists()
    assert team_api in authority
    assert 'P1 评估' in authority


def test_task_twelve_document_dispositions_are_recorded():
    compression = read_document('docs/DOCS_COMPRESSION.md')
    expected_documents = (
        'docs/specs/11-agent-integration-architecture.md',
        'docs/plans/12-skill-registry-plan.md',
        'docs/archive/plans/2026-07-09-agent-harness-phase0-contract-plan.md',
        'docs/archive/plans/2026-06-19-connection-pool.md',
        'docs/plans/13-maintainability-plan.md',
        'docs/references/phase7-architecture.md',
        'docs/references/system_design.md',
        'docs/archive/review/architecture-review.md',
        'docs/archive/review/review-sync-status.md',
        'docs/specs/05-toolbox.md',
        'docs/specs/portforward-vs-tunnel-decision.md',
    )

    for document in expected_documents:
        assert document in compression
    assert 'Task 12' in compression
    assert '独有内容去向' in compression
    assert '处置理由' in compression


def test_task_twelve_current_docs_use_the_new_roadmap_and_real_end_marker():
    compression = read_document('docs/DOCS_COMPRESSION.md')
    skill_spec = read_document(
        'docs/specs/12-skill-registry-workflow-engine-gateway.md'
    )
    agent_authority = read_document(
        'docs/specs/15-intelligent-diagnosis-agent-platform.md'
    )

    current_state = section_between(
        compression,
        '## 3. 当前建议保留的 active 文档',
        '## 4. 可删除或归档候选',
    )
    archive_candidates = section_between(
        compression,
        '## 4. 可删除或归档候选',
        '## 5. 后续压缩执行批次',
    )

    assert 'docs/MVP_ARCHITECTURE.md' in current_state
    assert 'docs/specs/15-intelligent-diagnosis-agent-platform.md' in current_state
    assert 'docs/plans/11-intelligent-diagnosis-platform-roadmap.md' not in current_state
    assert 'docs/plans/11-agent-integration-plan.md' not in current_state
    assert 'docs/archive/plans/12-skill-registry-plan.md' in archive_candidates
    assert '已重写的 `11-agent-integration-plan.md`' not in archive_candidates

    assert skill_spec.rstrip().endswith('**文档结束**')
    assert 'Diagnosis Agent Harness' in agent_authority
    assert 'Capability Gateway' in agent_authority


def test_diagnosis_role_authority_uses_target_terminology_and_runtime_contract():
    authority = read_document('docs/specs/15-intelligent-diagnosis-agent-platform.md')
    runtime_contract = read_document(
        'docs/references/agentscope-2.0.4.post1-runtime-contract.md'
    )
    release_baseline = read_document(
        'docs/specs/release-baseline.md'
    )

    for required in (
        'DiagnosisRoleDefinition',
        'DiagnosisRoleRegistry',
        'DiagnosisRoleRouter',
        'AgentCoordinator',
        'AgentDelegationTask',
        'DiagnosisRoleResult',
        'role_key',
        'AGENT_ROLE_RUNTIME',
        'agent_delegation_tasks',
    ):
        assert required in authority

    forbidden_current_chain = (
        'ExpertDefinition',
        'ExpertTask',
        'ExpertResult',
        'ExpertRegistry',
        'ExpertRouter',
        'ExpertCoordinator',
        'expert_key',
        'agent_expert_tasks',
        'AGENT_EXPERT_RUNTIME',
    )
    authority_current = section_between(
        authority,
        '## 0. 权威定位与职责边界',
    )
    for content in (authority_current, runtime_contract, release_baseline):
        for forbidden in forbidden_current_chain:
            assert forbidden not in content

    for required in (
        'AgentCoordinator',
        'AgentDelegationTask.id',
        'DiagnosisRoleResult',
        'AGENT_ROLE_RUNTIME=agentscope',
    ):
        assert required in runtime_contract
