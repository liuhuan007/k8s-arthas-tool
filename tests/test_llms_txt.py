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
    "connection_unavailable",
    "tool_execution_failed",
    "evidence_hub_failed",
    "arthas_command_failed",
    "arthas_confirmation_required",
    "artifact_collection_failed",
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


def test_document_leaks_no_credentials():
    text = LLMS_TXT.read_text(encoding="utf-8")

    for pattern in FORBIDDEN_PATTERNS:
        assert not re.search(pattern, text), f"llms.txt 疑似泄露凭据: {pattern}"
