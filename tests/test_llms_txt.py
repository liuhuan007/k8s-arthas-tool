#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""llms.txt 代理入口文档契约测试。

覆盖三件事：路由可无认证访问且 Content-Type 正确、内容含 Agent 必需的章节、
以及文档中引用的每个仓库路径真实存在（防止文档随重构腐化）。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from server import app


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LLMS_TXT = PROJECT_ROOT / "llms.txt"

# 文档中声明为仓库路径的引用：`[repo] some/path.md`
REPO_LINK = re.compile(r"\[repo\]\s+([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)")

REQUIRED_SECTIONS = (
    "## 30 秒速览",
    "## Agent 访问方式",
    "## 安全边界：受治理动作链",
    "## 诊断能力面",
    "## 权威文档",
    "## 硬约束与禁止事项",
)

# Agent 必须能从入口文档拿到的访问事实
REQUIRED_FACTS = (
    "GET /api/health",
    "POST /api/auth/login",
    "/mcp/<token>",
    "/api/mcp/v1/tools",
    "不要求实时 Pod",
    "mcp_scope_invalid",
    "mcp_scope_forbidden",
    "mcp_scope_target_unavailable",
    "diagnosis_list_sessions",
    "diagnosis_get_evidence_bundle",
    "diagnosis_get_scope_context",
    "diagnosis_submit_analysis",
    "evidence_bundle_ready",
    "proactive_diagnosis_brief",
    "agent_session_update",
    "POST /api/toolbox/probe-pod",
    "POST /api/toolbox/cleanup-pod",
    "diagnosis://sessions/<session_id>/evidence-bundle",
    "connection_unavailable",
    "tool_execution_failed",
    "evidence_hub_failed",
    "arthas_command_failed",
    "arthas_confirmation_required",
    "execution_adapter_missing",
    "governed_execution_required",
    "needs_confirmation",
    "CapabilityRegistry → SafetyGate → ActionExecutor → Task Center",
    "facts",
    "inferences",
    "unresolved_items",
    "jvm_dashboard → thread_top → thread_stack → jvm_info → profiler_cpu",
)

# 不得出现真实凭据形态的内容
FORBIDDEN_PATTERNS = (
    r"sk-[A-Za-z0-9]{16,}",
    r"BEGIN [A-Z ]*PRIVATE KEY",
    r"Bearer\s+[A-Za-z0-9_.\-]{20,}",
    r"(?i)(password|passwd|secret|api[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{8,}",
)

DOCUMENTED_ROUTES = (
    ("GET", "/api/health"),
    ("POST", "/api/auth/login"),
    ("GET", "/api/mcp/v1/tools"),
    ("POST", "/api/mcp/v1/tools/<tool_name>/call"),
    ("POST", "/api/mcp/v1/execute"),
    ("POST", "/api/toolbox/probe-pod"),
    ("POST", "/api/toolbox/cleanup-pod"),
    ("POST", "/api/gc/analyze"),
    ("POST", "/api/gc/download"),
    ("POST", "/api/gc/info"),
    ("POST", "/api/gc/preview"),
    ("POST", "/api/agent/sessions"),
    ("GET", "/api/agent/sessions"),
    ("POST", "/api/agent/sessions/<session_id>/run"),
    ("GET", "/api/agent/sessions/<session_id>/bundle"),
    ("POST", "/api/agent/sessions/<session_id>/feedback"),
    ("GET", "/api/diagnosis/status/<execution_id>"),
    ("GET", "/api/diagnosis/connections/<connection_id>/info"),
    ("POST", "/api/diagnosis/execute"),
    ("POST", "/api/diagnosis/cancel/<execution_id>"),
    ("POST", "/api/diagnosis/execute-skill"),
    ("POST", "/api/diagnosis/batch-execute"),
    ("POST", "/api/tasks/diagnosis/execute"),
    ("GET", "/api/toolbox/capabilities"),
    ("POST", "/api/toolbox/capabilities/<int:cap_id>/execute"),
    ("GET", "/api/mcp/tokens"),
    ("POST", "/api/mcp/tokens"),
    ("DELETE", "/api/mcp/tokens/<int:token_id>"),
    ("POST", "/api/mcp/tokens/<int:token_id>/toggle"),
    ("POST", "/api/mcp/tokens/<int:token_id>/bind"),
    ("GET", "/api/mcp/config/<int:token_id>"),
)

# llms.txt 以不带类型转换器的形式书写这些路径；映射到真实规则以便逐项校验
DOCUMENTED_ROUTE_ALIASES = {
    "/api/diagnosis/cancel/<execution_id>": "/api/diagnosis/cancel/<execution_id>",
    "/api/toolbox/capabilities/<id>/execute": "/api/toolbox/capabilities/<int:cap_id>/execute",
    "/api/mcp/tokens/<token_id>": "/api/mcp/tokens/<int:token_id>",
    "/api/mcp/tokens/<token_id>/toggle": "/api/mcp/tokens/<int:token_id>/toggle",
    "/api/mcp/tokens/<token_id>/bind": "/api/mcp/tokens/<int:token_id>/bind",
    "/api/mcp/config/<token_id>": "/api/mcp/config/<int:token_id>",
}

# 兼容层中已退役的真实入口；每个都必须 fail closed 为 410，不得留执行旁路。
# 文档表格按蓝图前缀书写，因此同时给出其在 `/api/diagnosis` 行内的相对形式。
RETIRED_DIAGNOSIS_ROUTES = (
    ("/api/diagnosis/execute", "POST /execute"),
    ("/api/diagnosis/cancel/<execution_id>", "POST /cancel/<execution_id>"),
    ("/api/diagnosis/execute-skill", "POST /execute-skill"),
    ("/api/diagnosis/batch-execute", "POST /batch-execute"),
)


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def test_llms_txt_file_exists_and_is_utf8_text():
    assert LLMS_TXT.is_file(), "llms.txt must exist at the repository root"
    raw = LLMS_TXT.read_bytes()
    assert b"\x00" not in raw, "llms.txt must be plain text, not UTF-16 or binary"
    raw.decode("utf-8")


def test_route_is_public_and_serves_plain_text(client):
    response = client.get("/llms.txt", buffered=True)

    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert "utf-8" in response.content_type
    assert response.data.decode("utf-8").startswith("# K8s Arthas")


def test_route_content_matches_the_versioned_file(client):
    response = client.get("/llms.txt", buffered=True)

    assert response.data.decode("utf-8") == LLMS_TXT.read_text(encoding="utf-8")


def test_document_covers_required_sections():
    text = LLMS_TXT.read_text(encoding="utf-8")

    missing = [section for section in REQUIRED_SECTIONS if section not in text]
    assert not missing, f"llms.txt 缺少必需章节: {missing}"


def test_document_states_the_access_contract():
    text = LLMS_TXT.read_text(encoding="utf-8")

    missing = [fact for fact in REQUIRED_FACTS if fact not in text]
    assert not missing, f"llms.txt 缺少 Agent 必需的访问事实: {missing}"


def test_every_referenced_repo_path_exists():
    """引用的仓库路径必须真实存在，否则文档会把 Agent 引向不存在的文件。"""
    text = LLMS_TXT.read_text(encoding="utf-8")
    referenced = sorted(set(REPO_LINK.findall(text)))

    assert referenced, "应至少引用一个 [repo] 路径"
    missing = [path for path in referenced if not (PROJECT_ROOT / path).exists()]
    assert not missing, f"llms.txt 引用了不存在的仓库路径: {missing}"


def _declared_route_is_registered(method: str, route: str) -> bool:
    target = DOCUMENTED_ROUTE_ALIASES.get(route, route)
    return any(
        rule.rule == target and method in rule.methods
        for rule in app.url_map.iter_rules()
    )


def test_documented_routes_exist_with_the_declared_methods():
    missing = [
        f"{method} {route}"
        for method, route in DOCUMENTED_ROUTES
        if not _declared_route_is_registered(method, route)
    ]
    assert not missing, f"llms.txt 声明的路由不存在或方法不匹配: {missing}"


@pytest.mark.parametrize(
    "route,documented_as",
    RETIRED_DIAGNOSIS_ROUTES,
    ids=[route for route, _ in RETIRED_DIAGNOSIS_ROUTES],
)
def test_documented_retired_diagnosis_routes_fail_closed(client, route, documented_as):
    """文档声明为退役的入口必须真实 fail closed，不能留可执行的旧旁路。"""
    text = LLMS_TXT.read_text(encoding="utf-8")

    assert documented_as in text, f"llms.txt 必须如实声明退役入口 {documented_as}"
    assert _declared_route_is_registered("POST", route), route

    response = client.post(route)

    assert response.status_code in (401, 302, 410), (
        f"{route} 应 fail closed（未登录或退役 410），实际 {response.status_code}"
    )
    if response.status_code == 410:
        assert "governed_action_required" in response.get_data(as_text=True)


def test_document_names_the_full_cancel_path_not_a_bare_keyword():
    """`cancel` 是带路径参数的真实路由；只写裸关键字会让 Agent 调用不存在的路径。"""
    text = LLMS_TXT.read_text(encoding="utf-8")

    assert "POST /cancel/<execution_id>" in text
    assert "`execute` / `cancel` /" not in text


def test_documented_mcp_tool_inventory_matches_runtime():
    from services.mcp_server import TOOLS

    text = LLMS_TXT.read_text(encoding="utf-8")
    section = text.split("### MCP 工具（", 1)[1].split("### 诊断能力", 1)[0]
    declared_count = int(section.split(" 个）", 1)[0])
    runtime_names = [tool["name"] for tool in TOOLS]

    assert len(runtime_names) == len(set(runtime_names))
    assert declared_count == len(runtime_names)
    assert all(re.search(rf"`{re.escape(name)}`", section) for name in runtime_names)


def test_rest_route_summary_does_not_pin_a_stale_absolute_count():
    text = LLMS_TXT.read_text(encoding="utf-8")

    assert not re.search(r"\d+\s*条路由", text), (
        "路由总数会随注册变化；文档应描述蓝图边界并逐项校验关键路由"
    )


def test_document_leaks_no_credentials():
    text = LLMS_TXT.read_text(encoding="utf-8")

    for pattern in FORBIDDEN_PATTERNS:
        assert not re.search(pattern, text), f"llms.txt 疑似泄露凭据: {pattern}"
