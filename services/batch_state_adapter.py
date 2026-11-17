#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：7 态适配层（架构设计 §6.3）。

双向映射 4 套既有枚举，但**不修改**任何既有枚举定义：
``ExecutionStatus`` / ``task_logs.status`` / ``connection_state`` / 前端步骤态。

关键兼容决策：``task_logs.status`` 列**只写既有取值集合**；批次专有态
``partial_success`` / ``interrupted`` 仅存于 ``result_json.batch.status_7``
并由新增端点表达 → C5 ``/api/tasks/runs`` 的 ``runs[].status`` 零变化。
"""
from __future__ import annotations

from typing import Dict, Iterable, Tuple

from services.batch_contracts import LEGACY_STATUS_VALUES, STATUS_7

# 7 态 → task_logs.status（既有取值）
STATUS_TO_LEGACY: Dict[str, str] = {
    "pending": "pending",
    "running": "running",
    "success": "success",
    "partial_success": "success",   # 有损但兼容；精确值在 status_7
    "failed": "failed",
    "timeout": "timeout",
    "cancelled": "cancelled",
    "interrupted": "failed",        # + failure_code=connection_lost
}

# task_logs.status → 7 态（反向映射，专有态不可还原）
LEGACY_TO_STATUS: Dict[str, str] = {
    "pending": "pending",
    "running": "running",
    "success": "success",
    "succeeded": "success",
    "completed": "success",
    "failed": "failed",
    "error": "failed",
    "timeout": "timeout",
    "cancelled": "cancelled",
}

# 7 态 → ExecutionStatus（参考，不改其定义）
STATUS_TO_EXECUTION: Dict[str, str] = {
    "pending": "pending",
    "running": "running",
    "success": "succeeded",
    "partial_success": "succeeded",
    "failed": "failed",
    "timeout": "timeout",
    "cancelled": "cancelled",
    "interrupted": "failed",
}

# 7 态 → 前端步骤态（diagnosis-progress.js 的 ○⟳✓✗ + 新增 ⚠）
STATUS_TO_FRONTEND_STEP: Dict[str, str] = {
    "pending": "○",
    "running": "⟳",
    "success": "✓",
    "partial_success": "⚠",
    "failed": "✗",
    "timeout": "✗",
    "cancelled": "✗",
    "interrupted": "⚠",
}

# 合法迁移表（PRD §5.3 状态机；终态不可原位回退）
VALID_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "pending": ("running", "cancelled"),
    "running": ("running", "success", "partial_success", "failed",
                "timeout", "cancelled", "interrupted"),
    "success": (),
    "partial_success": (),
    "failed": (),
    "timeout": (),
    "cancelled": (),
    "interrupted": (),
}

TERMINAL_STATES: frozenset[str] = frozenset({
    "success", "partial_success", "failed", "timeout", "cancelled", "interrupted",
})

# 单目标子任务只允许的终态（PRD §5.3 规则 1）
CHILD_TERMINAL_STATES: frozenset[str] = frozenset({
    "success", "failed", "timeout", "cancelled",
})


def is_valid_status(status_7: str) -> bool:
    """是否为合法 7 态。"""
    return status_7 in STATUS_7


def is_terminal(status_7: str) -> bool:
    """是否为终态（终态不可原位回退）。"""
    return status_7 in TERMINAL_STATES


def is_valid_transition(source: str, target: str) -> bool:
    """合法迁移判定；非法迁移被拒绝（TC-14）。"""
    if source not in STATUS_7 or target not in STATUS_7:
        return False
    return target in VALID_TRANSITIONS[source]


def to_legacy(status_7: str) -> str:
    """7 态 → ``task_logs.status`` 既有取值。"""
    legacy = STATUS_TO_LEGACY.get(status_7, "failed")
    if legacy not in LEGACY_STATUS_VALUES:  # 防御性兜底，绝不写新枚举值
        return "failed"
    return legacy


def from_legacy(status: str) -> str:
    """``task_logs.status`` → 7 态（专有态不可还原，按 success/failed 兜底）。"""
    return LEGACY_TO_STATUS.get(str(status or "").strip().lower(), "failed")


def to_execution_status(status_7: str) -> str:
    """7 态 → ``ExecutionStatus`` 语义（参考映射）。"""
    return STATUS_TO_EXECUTION.get(status_7, "failed")


def to_frontend_step(status_7: str) -> str:
    """7 态 → 前端步骤态。"""
    return STATUS_TO_FRONTEND_STEP.get(status_7, "✗")


def derive_terminal(child_states: Iterable[str]) -> str:
    """批次终态推导**纯函数**（PRD §5.3 规则 4）。

    优先级：``cancelled`` / ``interrupted`` > ``partial_success``（含任一成功）
    > ``timeout``（无成功且含超时） > ``failed``（全失败） > ``success``；
    **存在 running / pending 子任务时批次保持 running**。
    """
    states = [str(item) for item in child_states]
    if not states:
        return "pending"
    if "cancelled" in states:
        return "cancelled"
    if "interrupted" in states:
        return "interrupted"
    if "running" in states:
        return "running"
    if all(state == "pending" for state in states):
        return "pending"

    successes = sum(1 for state in states if state == "success")
    timeouts = sum(1 for state in states if state == "timeout")
    failures = sum(1 for state in states if state in ("failed", "timeout", "cancelled", "interrupted"))
    if successes and failures:
        return "partial_success"
    if successes and successes == len(states):
        return "success"
    if timeouts and not successes:
        return "timeout"
    return "failed"


def is_child_terminal(status_7: str) -> bool:
    """是否为合法的单目标子任务终态。"""
    return status_7 in CHILD_TERMINAL_STATES


__all__ = [
    "STATUS_TO_LEGACY", "LEGACY_TO_STATUS", "STATUS_TO_EXECUTION",
    "STATUS_TO_FRONTEND_STEP", "VALID_TRANSITIONS", "TERMINAL_STATES",
    "CHILD_TERMINAL_STATES", "is_valid_status", "is_terminal",
    "is_valid_transition", "to_legacy", "from_legacy",
    "to_execution_status", "to_frontend_step", "derive_terminal",
    "is_child_terminal",
]
