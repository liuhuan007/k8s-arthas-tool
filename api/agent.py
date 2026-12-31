#!/usr/bin/env python3
"""Agent Chat API 路由

本模块提供 AI Agent 对话的 API 路由：
- POST /api/agent/send_message  发送消息到 AI Agent（流式 SSE）

该端点是旧前端的兼容入口，内部归属 Diagnosis Agent Harness：
- 接受 agent-chat.js 的消息格式（单条 message + session_id）
- 自动获取异常检测事件作为上下文
- 维护会话消息历史
- 委托给 ai_chat.py 的流式对话逻辑

Author: Phase 7 T07
Created: 2026-05-26
"""

import json
import logging
import secrets
from datetime import datetime, timezone
from flask import Blueprint, request, jsonify, Response, stream_with_context
from flask_login import login_required, current_user
from werkzeug.exceptions import BadRequest

from models.db import _DbProxy
from services.incident_review import takeover_id as _takeover_id
from services.agent_harness import agent_runtime
from services.agent_harness.contracts import (
    AgentEvent,
    CorrelationResult,
    DiagnosisPlan,
    DiagnosisScope,
    PlanStep,
    event_to_sse_payload,
    normalize_security_key,
    sanitize_model_analysis,
)
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.diagnosis_planner import validate_capability_params
from services.agent_harness.diagnostic_reporter import DeterministicDiagnosisReporter
from services.agent_harness.problem_analyzer import ProblemAnalyzer
from services.agent_harness.scope_resolver import ScopeResolver
from services.agent_harness.session_store import get_agent_session_store
from services.agent_harness.capability_registry import get_default_capability_registry
from services.agent_harness.correlation_analyzer import CorrelationAnalyzer
from services.agent_harness.contracts import Evidence
from services.agent_harness.evidence_collector import EvidenceCollector
from services.agent_harness.report_context import (
    ReportContextError,
    load_current_plan,
    load_evidence,
    load_hypotheses,
)
from services.agent_harness.report_writer import (
    ReportConflictError,
    ReportDataCorruptError,
    ReportGenerationError,
    ReportNotFoundError,
    ReportWriter,
)
from services.agent_harness.case_promoter import CasePromotionError, CasePromoter
from services.agent_harness.memory_candidate_extractor import MemoryCandidateError, MemoryCandidateExtractor
from services.agent_harness.diagnosis_run_orchestrator import DiagnosisRunOrchestrator, RUN_TRIGGERS

log = logging.getLogger(__name__)

agent_bp = Blueprint('agent', __name__)
db = _DbProxy()
_OWNED_SESSION_CONTEXT_MAX_CHARS = 2048


def _without_connection_id(value):
    if type(value) is dict:
        return {
            key: _without_connection_id(child)
            for key, child in value.items()
            if normalize_security_key(key) != "connection_id"
        }
    if type(value) in {list, tuple}:
        return [_without_connection_id(item) for item in value]
    return value


def _public_event_dict(event: dict) -> dict:
    return AgentEvent(
        event.get("type", "message"),
        ActionExecutor._redact_payload(event.get("payload", {})),
        session_id=event.get("session_id", ""),
        status=event.get("status", "pending"),
        role_key=event.get("role_key", ""),
        run_id=event.get("run_id", ""),
        hypothesis_id=event.get("hypothesis_id", ""),
        plan_step_id=event.get("plan_step_id", ""),
        action_id=event.get("action_id", ""),
        round_index=event.get("round_index", 0),
        sequence_no=event.get("sequence_no", 0),
        created_at=event.get("created_at") or "",
    ).to_dict()


def _resolve_agent_runtime_scope_target(scope: DiagnosisScope, user_id: int):
    """复用 MCP/Task Center 的 service/workload 到 Ready Pod 解析边界。"""
    return agent_runtime.resolve_runtime_scope_target(scope, user_id)


def _agent_scope_resolver() -> ScopeResolver:
    return agent_runtime.build_agent_scope_resolver(db)

@agent_bp.route('/api/agent/send_message', methods=['POST'])
@login_required
def send_message():
    """发送消息到 AI Agent（流式 SSE）

    请求体：
    {
        "message": "用户消息",
        "session_id": "可选，会话 ID",
        "connection_id": "可选，连接 ID",
        "stream": true
    }

    响应：Diagnosis Agent 兼容 SSE 流
    """
    d = request.json or {}
    message = (d.get('message') or '').strip()
    session_id = d.get('session_id') or ''
    connection_id = d.get('connection_id') or ''
    stream = d.get('stream', True)

    if not message:
        return jsonify({"success": False, "error": "消息不能为空"}), 400

    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id) if session_id else {}
    if session and session.get("scope_corrupt"):
        return jsonify({
            "success": False,
            "status": "corrupt_session_scope",
            "error": "session scope is corrupt",
        }), 409

    if session:
        scope = DiagnosisScope.from_dict(session["scope"])
    else:
        try:
            scope = _scope_from_request(d, message)
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400

    scope = _agent_scope_resolver().resolve(scope, current_user.id)
    requested_connection_id = connection_id
    visible_connection_id = str(scope.runtime_target.get("connection_id") or "")
    if requested_connection_id and (
        scope.runtime_target.get("status") != "resolved"
        or not visible_connection_id
        or requested_connection_id != visible_connection_id
    ):
        return jsonify({
            "success": False,
            "status": "runtime_target_unavailable",
            "error": "runtime target is unavailable",
        }), 403
    connection_id = visible_connection_id

    if session:
        store.update_session(session["id"], current_user.id, scope=scope)
    else:
        session = store.create_session(
            current_user.id,
            d.get("scene") or "diagnosis",
            scope,
            message,
            session_id=secrets.token_hex(8),
        )
    session_id = session["id"]

    anomaly_context = _fetch_anomaly_context(connection_id)
    analysis = sanitize_model_analysis(ProblemAnalyzer().analyze(message, scope=scope))
    anomaly_events = _fetch_anomaly_events_list(connection_id) if stream else []
    store.append_event(
        session_id,
        AgentEvent(
            "message",
            {"role": "system", "content": _bounded_scope_context_text(scope)},
            status="completed",
        ),
        user_id=current_user.id,
    )
    store.append_event(
        session_id,
        AgentEvent("message", {"role": "user", "content": message}, status="completed"),
        user_id=current_user.id,
    )
    store.append_event(
        session_id,
        AgentEvent("analysis", analysis, status="completed"),
        user_id=current_user.id,
    )

    reason = (
        "兼容入口仅返回 Diagnosis Agent Harness 的确定性分析；"
        "请使用 /api/agent/sessions/* 完成诊断角色、计划、执行和报告闭环。"
    )
    if anomaly_context:
        analysis = dict(analysis)
        analysis["anomaly_context_available"] = True
    if stream:
        return _fallback_diagnosis_response(
            store,
            session_id,
            current_user.id,
            analysis,
            reason,
            anomaly_events,
        )
    return _fallback_diagnosis_json(
        store,
        session_id,
        current_user.id,
        analysis,
        reason,
    )


def _recent_model_messages(store, session_id: str, user_id: int) -> list:
    events = store.list_recent_events(
        session_id,
        user_id=user_id,
        limit=50,
        event_type="message",
    )
    system_messages = [
        event["payload"]
        for event in events
        if event["payload"].get("role") == "system"
    ]
    conversation = [
        event["payload"]
        for event in events
        if event["payload"].get("role") in {"user", "assistant"}
    ][-20:]
    messages = []
    if system_messages:
        messages.append(system_messages[-1])
    messages.extend(conversation)
    return messages


def _scope_context_text(scope: DiagnosisScope) -> str:
    lines = [
        f"Diagnosis scope: {scope.stable_key()}",
        f"Scope type: {scope.scope_type}",
    ]
    field_names = {
        "service": ("cluster_name", "namespace", "service_name"),
        "workload": (
            "cluster_name",
            "namespace",
            "workload_kind",
            "workload_name",
        ),
        "pod": ("cluster_name", "namespace", "pod_name", "container_name"),
        "node": ("cluster_name", "node_name"),
        "cluster": ("cluster_name",),
        "incident": ("incident_id",),
    }[scope.scope_type]
    for field_name in field_names:
        value = getattr(scope, field_name)
        if value:
            lines.append(f"{field_name}: {value}")
    runtime_status = scope.runtime_target.get("status") or "unknown"
    lines.append(f"Runtime status: {runtime_status}")
    return "\n".join(lines)


def _bounded_scope_context_text(scope: DiagnosisScope) -> str:
    return _scope_context_text(scope)[:_OWNED_SESSION_CONTEXT_MAX_CHARS]


def _attach_session_id_to_sync_response(result, session_id: str):
    if not hasattr(result, "get_json"):
        return result
    status_code = getattr(result, "status_code", 200)
    if status_code >= 400:
        return result
    data = result.get_json(silent=True)
    if not isinstance(data, dict):
        return result
    data["session_id"] = session_id
    result.set_data(json.dumps(data, ensure_ascii=False))
    result.content_type = "application/json; charset=utf-8"
    return result


def _scope_from_request(data: dict, problem: str) -> DiagnosisScope:
    explicit_scope = data.get("scope")
    if isinstance(explicit_scope, DiagnosisScope):
        return DiagnosisScope.from_dict(explicit_scope.to_dict())
    if isinstance(explicit_scope, dict):
        return DiagnosisScope.from_dict(explicit_scope)

    connection_id = data.get("connection_id") or ""
    if not isinstance(connection_id, str):
        raise ValueError("connection_id must be a string")
    cluster_name = data.get("cluster_name") or ""
    namespace = data.get("namespace") or ""
    pod_name = data.get("pod_name") or data.get("preferred_pod_name") or ""
    if connection_id:
        parts = connection_id.split("/")
        cluster_name = cluster_name or (parts[0] if len(parts) > 0 else "")
        namespace = namespace or (parts[1] if len(parts) > 1 else "")
        pod_name = pod_name or (parts[2].split("@", 1)[0] if len(parts) > 2 else "")

    runtime_target = {
        key: value
        for key, value in {
            "connection_id": connection_id,
            "pod_name": pod_name,
            "container_name": data.get("container_name") or data.get("container") or "",
            "java_pid": data.get("java_pid"),
        }.items()
        if value not in (None, "")
    }
    scope_type = data.get("scope_type") or ""
    if not isinstance(scope_type, str):
        raise ValueError("scope_type must be a string")
    scope_type = scope_type.lower()
    if scope_type == "incident" or data.get("incident_id"):
        return DiagnosisScope(
            scope_type="incident",
            incident_id=data.get("incident_id") or "",
            related_scopes=data.get("related_scopes") or [],
            metadata=data.get("metadata") or {},
        )
    if scope_type == "node" or data.get("node_name"):
        return DiagnosisScope(
            scope_type="node",
            cluster_name=cluster_name,
            node_name=data.get("node_name") or "",
            metadata=data.get("metadata") or {},
        )
    if scope_type == "workload" or data.get("workload_name"):
        return DiagnosisScope(
            scope_type="workload",
            cluster_name=cluster_name,
            namespace=namespace,
            workload_kind=data.get("workload_kind") or "",
            workload_name=data.get("workload_name") or "",
            runtime_target=runtime_target,
            metadata=data.get("metadata") or {},
        )
    if scope_type == "pod" or pod_name:
        return DiagnosisScope(
            scope_type="pod",
            cluster_name=cluster_name,
            namespace=namespace,
            pod_name=pod_name,
            pod_uid=data.get("pod_uid"),
            container_name=data.get("container_name") or data.get("container") or "",
            runtime_target=runtime_target,
            metadata=data.get("metadata") or {},
        )

    service_name = data.get("service_name") or ""
    if not service_name:
        match = ProblemAnalyzer.SERVICE_PATTERN.search(problem or "")
        service_name = match.group(1) if match else ""
    if scope_type == "cluster" or (cluster_name and not service_name):
        return DiagnosisScope(
            scope_type="cluster",
            cluster_name=cluster_name,
            metadata=data.get("metadata") or {},
        )
    if not cluster_name and not namespace and not service_name:
        metadata = dict(data.get("metadata") or {})
        metadata.setdefault("compatibility_source", "unscoped_chat")
        return DiagnosisScope(
            scope_type="incident",
            incident_id=data.get("incident_id") or f"chat-{secrets.token_hex(8)}",
            metadata=metadata,
        )
    return DiagnosisScope(
        scope_type="service",
        cluster_name=cluster_name,
        namespace=namespace,
        service_name=service_name,
        runtime_target=runtime_target,
        metadata=data.get("metadata") or {},
    )


@agent_bp.route('/api/agent/sessions', methods=['POST'])
@login_required
def create_agent_session():
    d = request.json or {}
    problem = (d.get('problem') or d.get('message') or '').strip()
    if not problem:
        return jsonify({"success": False, "error": "问题描述不能为空"}), 400

    if d.get("scene") == "anomaly_auto":
        return jsonify({"success": False, "error": "主动诊断场景只能由系统服务账户创建"}), 400
    try:
        scope = _scope_from_request(d, problem)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    scope = _agent_scope_resolver().resolve(scope, current_user.id)
    analysis = sanitize_model_analysis(ProblemAnalyzer().analyze(problem, scope=scope))
    store = get_agent_session_store(database=db)
    session = store.create_session(
        current_user.id,
        d.get("scene") or "diagnosis",
        scope,
        problem,
    )
    store.append_event(
        session["session_id"],
        AgentEvent("analysis", analysis, status="completed"),
        user_id=current_user.id,
    )
    return jsonify({"success": True, "session": session, "analysis": analysis})


@agent_bp.route('/api/agent/sessions/<session_id>/analyze', methods=['POST'])
@login_required
def analyze_agent_session(session_id: str):
    d = request.json or {}
    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "error": "会话不存在"}), 404
    if session.get("scope_corrupt"):
        return jsonify({
            "success": False,
            "status": "corrupt_session_scope",
            "error": "session scope is corrupt",
        }), 409

    problem = (d.get("problem") or session.get("problem") or "").strip()
    try:
        persisted_scope = DiagnosisScope.from_dict(session["scope"])
        request_scope = d.get("scope")
        if request_scope is not None:
            request_scope = (
                request_scope
                if isinstance(request_scope, DiagnosisScope)
                else DiagnosisScope.from_dict(request_scope)
            )
            if request_scope.stable_key() != persisted_scope.stable_key():
                return jsonify({
                    "success": False,
                    "status": "stable_scope_mismatch",
                    "error": "stable scope cannot be replaced",
                }), 409
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    scope = _agent_scope_resolver().resolve(persisted_scope, current_user.id)
    store.update_session(session_id, current_user.id, problem=problem, scope=scope)
    analysis = sanitize_model_analysis(ProblemAnalyzer().analyze(problem, scope=scope))
    store.append_event(
        session_id,
        AgentEvent("analysis", analysis, status="completed"),
        user_id=current_user.id,
    )
    return jsonify({"success": True, "analysis": analysis, "scope": scope.to_dict()})


@agent_bp.route('/api/agent/sessions/<session_id>/plan', methods=['POST'])
@login_required
def plan_agent_session(session_id: str):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "JSON object body is required"}), 400
    if set(data) - {"problem", "scope", "selected_role_key"}:
        return jsonify({"success": False, "error": "plan accepts only problem, scope and selected role"}), 400
    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "error": "session not found"}), 404
    if session.get("scope_corrupt"):
        return jsonify({"success": False, "status": "corrupt_session_scope", "error": "session scope is corrupt"}), 409
    if str(session.get("status") or "active").lower() == "closed":
        return jsonify({"success": False, "status": "session_closed", "error": "session is closed"}), 409

    try:
        persisted_scope = DiagnosisScope.from_dict(session["scope"])
        request_scope = data.get("scope")
        if request_scope is not None:
            request_scope = (
                request_scope
                if isinstance(request_scope, DiagnosisScope)
                else DiagnosisScope.from_dict(request_scope)
            )
            if request_scope.stable_key() != persisted_scope.stable_key():
                return jsonify({
                    "success": False,
                    "status": "stable_scope_mismatch",
                    "error": "stable scope cannot be replaced",
                }), 409
        problem = str(data.get("problem") or session.get("problem") or "").strip()
        if problem and problem != str(session.get("problem") or ""):
            try:
                load_current_plan(store, session_id, current_user.id)
            except ValueError as exc:
                if str(exc) != "current_plan_missing":
                    raise
            else:
                return jsonify({
                    "success": False,
                    "status": "current_plan_problem_mismatch",
                    "error": "an existing plan cannot be reused for a different problem",
                }), 409
            store.update_session(session_id, current_user.id, problem=problem)
        selected_role_key = data.get("selected_role_key") or data.get("role_key")
        if selected_role_key is not None and not isinstance(selected_role_key, str):
            return jsonify({"success": False, "error": "selected role must be text"}), 400
        planning = _agent_planning_service(store).ensure_plan(
            session_id,
            current_user.id,
            selected_role_key=selected_role_key,
        )
        runtime_scope = planning.runtime_scope
        plan = DiagnosisPlan.from_dict(_without_connection_id(planning.plan.to_dict()))
        execution_events = _task8_action_executor(store).advance_current_cpu_plan(
            session_id,
            current_user.id,
        )
        public_execution_events = [
            _without_connection_id(event.to_dict()) for event in execution_events
        ]
        pending_confirmation = None
        for event in execution_events:
            if event.event_type != "need_confirmation":
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            pending_confirmation = {
                "status": "needs_confirmation",
                "action_id": event.action_id,
                "risk_level": str(payload.get("risk_level") or "medium"),
                "reason": str(
                    payload.get("reason")
                    or "CPU sampling consumes target resources and creates an artifact"
                ),
            }
            break
        return jsonify({
            "success": True,
            "session_id": session_id,
            "scope": _without_connection_id(runtime_scope.to_dict()),
            "plan": _without_connection_id(plan.to_dict()),
            "execution_events": public_execution_events,
            "pending_confirmation": pending_confirmation,
        })
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    except Exception as exc:
        log.exception("Agent plan creation failed: %s", exc)
        return jsonify({"success": False, "error": "unable to create diagnosis plan"}), 500


@agent_bp.route('/api/agent/sessions/<session_id>/run', methods=['POST'])
@login_required
def advance_agent_diagnosis_run(session_id: str):
    try:
        data = request.get_json(silent=False) if request.get_data(cache=True) else {}
    except BadRequest:
        return jsonify({"success": False, "error": "malformed JSON body"}), 400
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "JSON object body is required"}), 400
    retry_sequence = data.get("retry_sequence")
    if "retry_sequence" in data and (
        set(data) != {"trigger", "retry_sequence"} or data.get("trigger") != "retry_failed"
        or type(retry_sequence) is not int or retry_sequence <= 0
    ):
        return jsonify(success=False, error="invalid retry sequence"), 400
    if set(data) - {"trigger", "selected_role_key", "reconciliation", "retry_sequence"}:
        return jsonify({"success": False, "error": "run accepts only trigger, selected role and reconciliation"}), 400
    trigger = data["trigger"] if "trigger" in data else "start"
    if not isinstance(trigger, str) or trigger.strip().lower() not in RUN_TRIGGERS:
        return jsonify({"success": False, "error": "unsupported diagnosis run trigger"}), 400
    trigger_name = trigger.strip().lower()
    reconciliation = data.get("reconciliation")
    if reconciliation is not None:
        if (
            trigger_name != "retry_failed"
            or not isinstance(reconciliation, dict)
            or set(reconciliation) != {"action_id", "outcome"}
            or not isinstance(reconciliation.get("action_id"), str)
            or not reconciliation["action_id"].strip()
            or reconciliation.get("outcome") != "not_started"
        ):
            return jsonify({"success": False, "error": "invalid action reconciliation acknowledgement"}), 400
    selected_role_key = data.get("selected_role_key")
    if selected_role_key is not None and not isinstance(selected_role_key, str):
        return jsonify({"success": False, "error": "selected role must be text"}), 400
    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "error": "session not found"}), 404
    if reconciliation is not None:
        try:
            _, _, _, current_plan = load_current_plan(
                store,
                session_id,
                current_user.id,
            )
            acknowledgement = store.acknowledge_action_reconciliation(
                session_id,
                current_user.id,
                current_plan.plan_id,
                reconciliation["action_id"].strip(),
            )
        except ReportContextError as exc:
            return jsonify({"success": False, "error": str(exc)}), 409
        if acknowledgement.get("status") not in {"confirmed", "existing"}:
            return jsonify({"success": False, "error": "action reconciliation is not pending"}), 409
        retry_sequence = acknowledgement["event"]["payload"]["reconciliation_sequence_no"]
    writer = ReportWriter(database=db, session_store=store)
    orchestrator = DiagnosisRunOrchestrator(
        session_store=store,
        planning_service=_agent_planning_service(store),
        action_executor=_task8_action_executor(store),
        report_writer=writer,
        memory_extractor=MemoryCandidateExtractor(report_writer=writer),
    )
    try:
        state = orchestrator.advance(
            session_id,
            current_user.id,
            trigger=trigger_name,
            selected_role_key=selected_role_key,
            **({"retry_sequence": retry_sequence} if retry_sequence is not None else {}),
        )
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    except Exception:
        log.exception("Diagnosis run advancement failed")
        try:
            store.append_event(
                session_id,
                AgentEvent(
                    "run_failed",
                    {"reason_code": "orchestration_failed"},
                    status="failed",
                ),
                user_id=current_user.id,
            )
        except Exception:
            log.exception("Unable to persist diagnosis run failure")
        return jsonify({
            "success": False,
            "run": {
                "session_id": session_id,
                "state": "failed",
                "reason_code": "orchestration_failed",
            },
            "error": "diagnosis run failed",
        }), 500
    payload = state.to_dict()
    success = state.state not in {"failed", "invalidated"}
    if not success:
        return jsonify({"success": False, "run": payload}), 409

    current_session = store.get_session(session_id, user_id=current_user.id)
    if not current_session:
        return jsonify({"success": False, "error": "session not found"}), 404
    scope = DiagnosisScope.from_dict(current_session["scope"])
    if payload.get("state") == "planning":
        return jsonify(_without_connection_id({
            "success": True,
            "run": payload,
            "plan": None,
            "execution_events": [],
            "pending_confirmation": None,
            "scope": scope.to_dict(),
        })), 200

    try:
        _, current_events, plan_event, current_plan = load_current_plan(
            store,
            session_id,
            current_user.id,
        )
    except (LookupError, ValueError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    post_plan_events = [
        event
        for event in current_events
        if int(event.get("sequence_no") or 0) > plan_sequence
    ]
    latest_action_events = {
        str(event.get("action_id") or ""): event
        for event in post_plan_events
        if event.get("action_id")
    }
    pending_confirmation = None
    if payload.get("state") == "need_confirmation":
        current_action_id = str(payload.get("current_action_id") or "")
        waiting = latest_action_events.get(current_action_id)
        if waiting and waiting.get("type") == "need_confirmation":
            waiting_payload = waiting.get("payload") if isinstance(waiting.get("payload"), dict) else {}
            pending_confirmation = {
                "status": "needs_confirmation",
                "action_id": waiting.get("action_id") or current_action_id,
                "risk_level": str(waiting_payload.get("risk_level") or "medium"),
                "reason": str(
                    waiting_payload.get("reason")
                    or "CPU sampling consumes target resources and creates an artifact"
                ),
            }
    return jsonify(_without_connection_id({
        "success": True,
        "run": payload,
        "plan": current_plan.to_dict(),
        "execution_events": [_public_event_dict(event) for event in post_plan_events],
        "pending_confirmation": pending_confirmation,
        "scope": scope.to_dict(),
    })), 200


def _task9_current_plan(store, session_id: str, user_id: int):
    try:
        return load_current_plan(store, session_id, user_id)
    except LookupError:
        raise
    except ValueError as exc:
        raise ValueError(str(exc)) from exc


def _task9_hypotheses(plan: DiagnosisPlan, events: list[dict]) -> list[dict]:
    plan_event = next((event for event in reversed(events) if event.get("type") == "plan"), None)
    if plan_event is None:
        raise ValueError("current_plan_missing")
    return load_hypotheses(plan_event, plan)


def _task9_evidence_from_events(session, events: list[dict], plan_event: dict, plan: DiagnosisPlan, session_id: str):
    from services.agent_harness.contracts import DiagnosisScope

    return load_evidence(
        events, plan_event, plan, session_id,
        scope=DiagnosisScope.from_dict(session["scope"]),
    )


def _task9_filter_evidence(evidence: list[Evidence], request_args):
    raw_ids = request_args.get("evidence_ids", "")
    if isinstance(raw_ids, (list, tuple, set)):
        evidence_ids = {str(item).strip() for item in raw_ids if str(item).strip()}
    else:
        evidence_ids = {item.strip() for item in str(raw_ids).split(",") if item.strip()}
    start = request_args.get("start") or request_args.get("from") or ""
    end = request_args.get("end") or request_args.get("to") or ""
    if bool(start) != bool(end):
        raise ValueError("evidence time filter requires start and end")
    if start and end:
        try:
            start = datetime.fromisoformat(start.replace("Z", "+00:00"))
            end = datetime.fromisoformat(end.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("invalid evidence time filter") from exc
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if start > end:
            raise ValueError("evidence time filter is inverted")
    filtered = []
    for item in evidence:
        if evidence_ids and item.evidence_id not in evidence_ids:
            continue
        if start and end:
            item_start = datetime.fromisoformat(item.time_range["start"])
            item_end = datetime.fromisoformat(item.time_range["end"])
            if item_end < start or item_start > end:
                continue
        filtered.append(item)
    return filtered


def _task9_public_evidence_context(session_id: str, store, user_id: int, request_args):
    session, events, plan_event, plan = _task9_current_plan(store, session_id, user_id)
    evidence = _task9_evidence_from_events(session, events, plan_event, plan, session_id)
    evidence = _task9_filter_evidence(evidence, request_args)
    return session, plan, evidence


def _read_only_session(store, session_id: str):
    """Resolve an owned session or a proactively shared read-only session."""
    session = store.get_session(session_id, user_id=current_user.id)
    if session:
        return session

    session = store.get_session(session_id)
    if not session or session.get("scope_corrupt"):
        return None

    from models.user import User
    from services.agent_harness.proactive_access import can_view_proactive_session

    database = getattr(store, "_db", db)
    row = database.fetch_one("SELECT * FROM users WHERE id = ?", (int(current_user.id),))
    if not row:
        return None
    user = User.from_dict(dict(row))
    return session if can_view_proactive_session(user, session, database) else None


# 已知的 Plan/Scope 终态错误：这些是会话尚未就绪或已损坏的确定性状态，
# 不应返回 409 让前端无限重试，应统一以 200 + status 返回，由前端优雅提示或停止轮询。
# 注意：current_plan_missing 对外仍映射为 plan_required（保持既有接口契约）。
_EVIDENCE_PLAN_STATUSES = {
    "plan_required",
    "current_plan_invalid",
    "current_plan_scope_mismatch",
    "corrupt_plan_payload",
    "corrupt_session_scope",
}
_EVIDENCE_PLAN_STATUS_MESSAGES = {
    "current_plan_missing": "诊断计划尚未生成",
    "current_plan_invalid": "诊断计划无效，请重新发起诊断",
    "current_plan_scope_mismatch": "诊断计划与当前范围不匹配，请重新发起诊断",
    "corrupt_plan_payload": "诊断计划数据损坏，请重新发起诊断",
    "corrupt_session_scope": "会话诊断范围损坏，请重新发起诊断",
}


@agent_bp.get('/incidents')
@login_required
def incident_workspace():
    from flask import current_app
    return current_app.send_static_file("incidents.html")


@agent_bp.get('/api/agent/incidents')
@login_required
def list_incidents():
    """Expose only authorized Alertmanager summaries, never raw notifications."""
    from services.agent_harness.proactive_access import can_view_proactive_session

    if not current_user.is_active:
        return jsonify(error="inactive_user"), 403
    query = """SELECT a.metrics_json, s.scope_json, json_extract(r.metrics_json,'$.ends_at') AS resolved_at
           FROM anomaly_events a
           JOIN agent_sessions s ON s.id=json_extract(a.metrics_json,'$.session_id')
           LEFT JOIN anomaly_events r ON r.message='Alertmanager ' ||
               json_extract(a.metrics_json,'$.episode') || ' resolved'
           WHERE s.scene='anomaly_auto' AND json_valid(s.scope_json) AND json_valid(a.metrics_json)
             AND json_extract(a.metrics_json,'$.source')='alertmanager'
             AND json_extract(a.metrics_json,'$.delivery')='submitted'
           ORDER BY a.id DESC"""
    items = []
    with db.connection() as conn:
        for row in conn.execute(query):
            data = json.loads(row["metrics_json"])
            scope = json.loads(row["scope_json"])
            if (not isinstance(scope, dict) or scope.get("cluster_name") != data["cluster"]
                    or scope.get("namespace") != data["namespace"]
                    or not can_view_proactive_session(current_user, {"scene": "anomaly_auto", "scope": scope}, db)):
                continue
            item = {key: data[key] for key in ("session_id", "cluster", "namespace", "pod", "rule",
                                              "severity", "starts_at")}
            item["resolved_at"] = row["resolved_at"]
            item["personal_id"] = _takeover_id(current_user.id, data["session_id"], data["uid"])
            items.append(item)
            if len(items) == 100:
                break
    if items:
        ids = [item["personal_id"] for item in items]
        owned = db.fetch_all(
            "SELECT id, strftime('%Y-%m-%dT%H:%M:%SZ', created_at) AS created_at "
            "FROM agent_sessions WHERE user_id=? AND id IN ("
            + ",".join("?" for _ in ids) + ")", (current_user.id, *ids))
        taken = {row["id"]: row["created_at"] for row in owned}
        for item in items:
            item["taken_at"] = taken.get(item["personal_id"])
            if not item["taken_at"]:
                item["personal_id"] = None
    return jsonify(incidents=items)


def _current_incident_pod(scope, name, uid):
    from services.agent_harness.proactive_signal_service import make_metadata_reader, matches_pod_identity

    obj = make_metadata_reader()(scope.cluster_name, "Pod", scope.namespace, name)
    return matches_pod_identity(obj, scope.namespace, name, uid)


@agent_bp.post('/api/agent/sessions/<session_id>/takeover')
@login_required
def take_over_proactive_session(session_id: str):
    """Open a personal investigation without inheriting system execution authority."""
    from services.agent_harness.proactive_access import is_proactive_system_user
    from models.user import User

    if request.get_data() and request.get_json(silent=True) != {}:
        return jsonify(success=False, error="takeover_accepts_no_overrides"), 400
    store = get_agent_session_store(database=db)
    source = _read_only_session(store, session_id)
    if (not source or source.get("scene") != "anomaly_auto" or source.get("scope_corrupt")
            or not is_proactive_system_user(User.get_by_id(source["user_id"]))):
        return jsonify(success=False, error="session_not_found"), 404
    scope = DiagnosisScope.from_dict(source["scope"])
    targets = scope.metadata.get("targets") or []
    if scope.scope_type == "pod":
        name, uid = scope.pod_name, scope.pod_uid
    elif scope.scope_type == "workload" and len(targets) == 1 and isinstance(targets[0], dict):
        name, uid = targets[0].get("pod_name"), targets[0].get("pod_uid")
    else:
        return jsonify(success=False, error="single_pod_required"), 409
    if not name or not uid:
        return jsonify(success=False, error="target_identity_missing"), 409
    if not _current_incident_pod(scope, name, uid):
        return jsonify(success=False, error="target_changed_or_unavailable"), 409

    personal = DiagnosisScope(
        scope_type="pod", cluster_name=scope.cluster_name, namespace=scope.namespace,
        pod_name=name, pod_uid=uid, container_name=scope.container_name,
        metadata={"source_session_id": session_id},
    )
    personal = _agent_scope_resolver().resolve(personal, current_user.id)
    session, created = store.get_or_create_session(
        current_user.id, "diagnosis", personal, source["problem"],
        session_id=_takeover_id(current_user.id, session_id, uid),
    )
    return jsonify(success=True, session_id=session["session_id"], created=created,
                   source_session_id=session_id, taken_at=session["created_at"].replace(" ", "T") + "Z")


@agent_bp.route('/api/agent/sessions/<session_id>/incident-review', methods=['GET', 'POST'])
@login_required
def incident_review(session_id: str):
    """Historical read-only comparison and human follow-up on a personal takeover."""
    from services import micrometer_snapshot
    from services.incident_review import MetricsUnavailable, alert_for_session, review_history, review_incident

    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session or session.get("scope_corrupt") or not current_user.is_active:
        return jsonify(error="session_not_found"), 404
    scope = DiagnosisScope.from_dict(session["scope"])
    source_id = scope.metadata.get("source_session_id")
    if not isinstance(source_id, str) or not scope.pod_uid or scope.scope_type != "pod":
        return jsonify(error="takeover_required"), 409
    source = _read_only_session(store, source_id)
    if (_takeover_id(current_user.id, source_id, scope.pod_uid) != session_id
            or not source or source.get("scene") != "anomaly_auto"):
        return jsonify(error="session_not_found"), 404
    alert = alert_for_session(db, source_id, scope)
    if not alert:
        return jsonify(error="alert_unavailable"), 409
    if request.method != "POST":
        events = review_history(db, session_id, current_user.id)
        if request.args.get("view") == "summary":
            from services.incident_review import review_summary

            response = jsonify(success=True, session_id=session_id, source_session_id=source_id,
                               review=review_summary(events))
            response.headers["Cache-Control"] = "private, no-store"
            return response
        from services.incident_review import evidence_gaps
        from services.service_review import attach_cases
        comparisons = [e["result"] for e in events if e["type"] == "incident_comparison"]
        for comparison in comparisons:
            service = comparison.get("service") or {}
            service.pop("cases", None)
            service.pop("withdrawn_cases", None)
        if comparisons:
            comparisons[0]["gaps"] = evidence_gaps(comparisons[0])
            attach_cases(db, current_user.id, session_id, comparisons[0])
        return jsonify(success=True, events=events,
                       snapshot_enabled=bool(micrometer_snapshot.configured_service(scope.cluster_name)))
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="invalid_review_request"), 400
    try:
        if body.get("action") == "check_target":
            if set(body) != {"action"}:
                return jsonify(error="invalid_review_request"), 400
            matches = _current_incident_pod(scope, scope.pod_name, scope.pod_uid)
            if not _read_only_session(store, source_id):
                return jsonify(error="session_not_found"), 404
            if not matches:
                return jsonify(error="target_changed_or_unavailable"), 409
            response = jsonify(success=True, pod_uid=scope.pod_uid, checked_at=datetime.now(timezone.utc).isoformat())
            response.headers["Cache-Control"] = "private, no-store"
            return response
        if body.get("action") in ("snapshot", "check_sources"):
            if set(body) != {"action"}:
                return jsonify(error="invalid_review_request"), 400
            from services import incident_sources
            if body["action"] == "check_sources":
                data = {"sources": incident_sources.for_scope(scope)}
            else:
                data = {"observation": micrometer_snapshot.for_scope(scope)}
            if not _read_only_session(store, source_id):
                return jsonify(error="session_not_found"), 404
            return jsonify(success=True, **data), 200, {"Cache-Control": "no-store"}
        result, status = review_incident(db, store, session_id, current_user.id, alert, body)
    except MetricsUnavailable as exc:
        return jsonify(error=str(exc)), 503
    return jsonify(result), status


@agent_bp.route('/api/agent/sessions/<session_id>/evidence', methods=['GET'])
@login_required
def list_agent_session_evidence(session_id: str):
    store = get_agent_session_store(database=db)
    session = _read_only_session(store, session_id)
    if not session:
        return jsonify({"success": False, "error": "session not found"}), 404
    try:
        session, plan, evidence = _task9_public_evidence_context(
            session_id,
            store,
            session["user_id"],
            request.args,
        )
    except LookupError:
        return jsonify({"success": False, "error": "session not found"}), 404
    except ValueError as exc:
        # Plan 缺失/失效/范围损坏等是会话尚未就绪或已处于终态的正常情况，
        # 不应返回 409 让前端无限重试；改为 200 + 明确 status 让前端优雅提示或停止轮询。
        raw = str(exc)
        status = "plan_required" if raw == "current_plan_missing" else raw
        if status in _EVIDENCE_PLAN_STATUSES:
            return jsonify({
                "success": True,
                "status": status,
                "session_id": session_id,
                "plan_id": None,
                "evidence_items": [],
                "evidence": None,
                "message": _EVIDENCE_PLAN_STATUS_MESSAGES.get(raw, _EVIDENCE_PLAN_STATUS_MESSAGES.get(status, "诊断计划尚未就绪")),
            }), 200
        return jsonify({"success": False, "status": status, "error": status}), 409
    from services.agent_harness.cpu_collection import cpu_collection_review

    items = [item.to_dict() for item in evidence]
    review = None if request.args else cpu_collection_review(plan, evidence)
    return jsonify(
        {
            "success": True,
            "session_id": session_id,
            "plan_id": plan.plan_id,
            "evidence_items": items,
            **({"collection_review": review} if review else {}),
            "evidence": items[0] if items else None,
        }
    )


@agent_bp.route('/api/agent/sessions/<session_id>/correlate', methods=['POST'])
@login_required
def correlate_agent_session(session_id: str):
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "JSON object body is required"}), 400
    allowed = {"evidence_ids", "start", "end", "from", "to"}
    if set(data) - allowed:
        return jsonify({"success": False, "error": "correlate accepts only evidence selectors"}), 400
    store = get_agent_session_store(database=db)
    try:
        session, events, plan_event, plan = _task9_current_plan(store, session_id, current_user.id)
        evidence = _task9_evidence_from_events(session, events, plan_event, plan, session_id)
        selector = {
            key: value
            for key, value in data.items()
            if key in {"evidence_ids", "start", "end", "from", "to"}
        }
        evidence = _task9_filter_evidence(evidence, selector)
        hypotheses = _task9_hypotheses(plan, events)
        result = CorrelationAnalyzer().analyze(session.get("problem") or "", hypotheses, evidence)
        result_payload = result.to_dict()
        event = AgentEvent(
            "correlation",
            {
                "plan_id": plan.plan_id,
                "scope_key": result.scope_key,
                **result_payload,
            },
            session_id=session_id,
            status=result.status,
        )
        store.append_event(session_id, event, user_id=current_user.id)
    except LookupError:
        return jsonify({"success": False, "error": "session not found"}), 404
    except ValueError as exc:
        return jsonify({"success": False, "status": str(exc), "error": str(exc)}), 409
    return jsonify(
        {
            "success": True,
            "session_id": session_id,
            "plan_id": plan.plan_id,
            "facts": result_payload["facts"],
            "inferences": result_payload["inferences"],
            "unresolved_items": result_payload["unresolved_items"],
            "correlation": result_payload,
        }
    )


def _task10_body(allowed_fields):
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("JSON object body is required")
    unknown = sorted(set(data) - set(allowed_fields))
    if unknown:
        raise ValueError("unsupported report request field")
    return data


def _task10_error_response(exc):
    if isinstance(exc, (ReportNotFoundError,)):
        return jsonify({"success": False, "error": "report not found"}), 404
    if isinstance(exc, ReportConflictError):
        return jsonify({"success": False, "error": str(exc)}), 409
    if isinstance(exc, (ReportDataCorruptError, ReportGenerationError)):
        return jsonify({"success": False, "error": "report generation failed"}), 500
    if isinstance(exc, CasePromotionError):
        return jsonify({"success": False, "error": str(exc)}), 400
    if isinstance(exc, MemoryCandidateError):
        return jsonify({"success": False, "error": str(exc)}), 400
    log.exception("Task 10 report operation failed: %s", exc)
    return jsonify({"success": False, "error": "report operation failed"}), 500


def _task10_owned_session(session_id: str):
    session = get_agent_session_store(database=db).get_session(session_id, user_id=current_user.id)
    if not session:
        return None, (jsonify({"success": False, "error": "session not found"}), 404)
    if session.get("scope_corrupt"):
        return None, (jsonify({"success": False, "status": "corrupt_session_scope", "error": "corrupt session scope"}), 409)
    return session, None


def _task10_read_only_session(session_id: str):
    session = _read_only_session(get_agent_session_store(database=db), session_id)
    if not session:
        return None, (jsonify({"success": False, "error": "session not found"}), 404)
    if session.get("scope_corrupt"):
        return None, (jsonify({"success": False, "status": "corrupt_session_scope", "error": "corrupt session scope"}), 409)
    return session, None


def _task10_writer(store):
    return ReportWriter(database=getattr(store, "_db", db), session_store=store)


def _task10_report_for_session(writer, session_id: str, user_id: int, report_id: str | None):
    report = writer.get_report(report_id, user_id) if report_id else writer.get_latest_generated(session_id, user_id)
    if not report or report.get("session_id") != session_id or report.get("status") != "generated":
        raise ReportNotFoundError("generated report not found")
    return report


@agent_bp.route("/api/agent/sessions/<session_id>/report", methods=["POST"])
@login_required
def create_agent_report(session_id: str):
    session, error = _task10_owned_session(session_id)
    if error:
        return error
    try:
        _task10_body(set())
        result = _task10_writer(get_agent_session_store(database=db)).generate(session_id, current_user.id)
        return jsonify({"success": True, "report": result}), 201
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        return _task10_error_response(exc)


@agent_bp.route("/api/agent/sessions/<session_id>/report/regenerate", methods=["POST"])
@login_required
def regenerate_agent_report(session_id: str):
    session, error = _task10_owned_session(session_id)
    if error:
        return error
    try:
        _task10_body(set())
        result = _task10_writer(get_agent_session_store(database=db)).regenerate(session_id, current_user.id)
        return jsonify({"success": True, "report": result}), 201
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        return _task10_error_response(exc)


@agent_bp.route("/api/agent/sessions/<session_id>/reports", methods=["GET"])
@login_required
def list_agent_reports(session_id: str):
    session, error = _task10_read_only_session(session_id)
    if error:
        return error
    try:
        writer = _task10_writer(get_agent_session_store(database=db))
        reports = writer.list_reports(session_id, session["user_id"])
        status_getter = getattr(writer, "get_status", None)
        status = status_getter(session_id, session["user_id"]) if callable(status_getter) else None
        return jsonify({"success": True, "session_id": session_id, "status": status, "reports": reports})
    except Exception as exc:
        return _task10_error_response(exc)


@agent_bp.route("/api/agent/sessions/<session_id>/reports/<report_id>", methods=["GET"])
@login_required
def get_agent_report(session_id: str, report_id: str):
    session, error = _task10_read_only_session(session_id)
    if error:
        return error
    try:
        report = _task10_writer(get_agent_session_store(database=db)).get_report(report_id, session["user_id"])
        if report.get("session_id") != session_id:
            raise ReportNotFoundError("report not found")
        return jsonify({"success": True, "report": report})
    except Exception as exc:
        return _task10_error_response(exc)


@agent_bp.route("/api/agent/sessions/<session_id>/promote-case", methods=["POST"])
@login_required
def promote_agent_case(session_id: str):
    session, error = _task10_owned_session(session_id)
    if error:
        return error
    try:
        data = _task10_body({"report_id"})
        writer = _task10_writer(get_agent_session_store(database=db))
        report = _task10_report_for_session(writer, session_id, current_user.id, data.get("report_id"))
        result = CasePromoter(database=db, report_writer=writer).promote(report["report_id"], current_user.id)
        return jsonify({"success": True, "case": result}), 201 if result.get("created", True) else 200
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        return _task10_error_response(exc)


@agent_bp.route("/api/agent/sessions/<session_id>/memory-candidates", methods=["POST"])
@login_required
def append_agent_memory_candidates(session_id: str):
    session, error = _task10_owned_session(session_id)
    if error:
        return error
    try:
        data = _task10_body({"report_id", "evidence_case_ids"})
        evidence_case_ids = data.get("evidence_case_ids")
        if evidence_case_ids is not None:
            if not isinstance(evidence_case_ids, list) or any(type(item) is not int or item < 1 for item in evidence_case_ids):
                raise ValueError("evidence_case_ids must be a list of positive integers")
        writer = _task10_writer(get_agent_session_store(database=db))
        report = _task10_report_for_session(writer, session_id, current_user.id, data.get("report_id"))
        result = MemoryCandidateExtractor(report_writer=writer).append(report, current_user.id, evidence_case_ids=evidence_case_ids)
        return jsonify({"success": True, "candidates": result}), 201
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        return _task10_error_response(exc)


def _agent_planning_service(store):
    return agent_runtime.build_agent_planning_service(
        store,
        database=db,
        scope_resolver=_agent_scope_resolver(),
    )


def _task8_action_executor(store):
    return agent_runtime.build_agent_action_executor(
        store,
        database=db,
        scope_resolver=_agent_scope_resolver(),
        preflight_runner=_agent_task_preflight_runner,
        execution_runner=_agent_task_execution_runner,
        capability_registry=get_default_capability_registry(),
    )


def execute_selected_capability(
    capability: dict,
    connection: dict,
    params: dict,
    user_id: int,
    *,
    confirmed: bool = False,
    connection_id: str = "",
) -> tuple[AgentEvent, str]:
    """Run one user-selected diagnosis capability through the governed Agent chain."""
    capability_id = int(capability["id"])
    connection_id = connection_id or str(connection.get("id") or "")
    scope_data = {
        "scope_type": "pod",
        "connection_id": connection_id,
        "cluster_name": capability.get("cluster_name") or connection.get("cluster_name") or "",
        "namespace": connection.get("namespace") or "",
        "pod_name": connection.get("pod_name") or "",
        "container_name": connection.get("container_name") or "",
    }
    scope = _agent_scope_resolver().resolve(
        _scope_from_request(scope_data, ""),
        user_id,
    )

    registry = get_default_capability_registry()
    role_key = str(capability.get("role_key") or "").strip()
    role = registry.get_role(role_key) if role_key else None
    if role is None:
        role = registry.get_role("diagnosis-orchestrator-role")
    if role is None:
        raise ValueError("published diagnosis role is unavailable")
    if not any(
        str(item).strip().lower() == scope.scope_type
        for item in (getattr(role, "supported_scope_types", None) or [])
    ):
        raise ValueError("published role does not support the selected diagnosis scope")

    option = registry.find_candidate("diagnosis_capability", capability_id, scope, role, user_id)
    if option is None:
        raise ValueError("selected capability is not registered for governed execution")

    validated = validate_capability_params(params, getattr(option, "parameters_schema", {}) or {})
    store = get_agent_session_store(database=db)
    session = store.create_session(
        user_id,
        "diagnosis",
        scope,
        f"即时诊断：{capability.get('name') or capability_id}",
    )
    session_id = session["session_id"]
    plan = DiagnosisPlan(
        plan_id="plan-" + secrets.token_hex(12),
        steps=[
            PlanStep(
                action_id="act-" + secrets.token_hex(12),
                plan_step_id="step-" + secrets.token_hex(12),
                hypothesis_id="hyp-selected-capability",
                role_key=str(getattr(role, "role_key", "") or role_key),
                execution_source="diagnosis_capability",
                source_id=str(capability_id),
                params=validated,
                risk_level=option.risk_level,
                requires_confirmation=option.risk_level in {"medium", "high"},
                evidence_expectation=tuple(option.evidence_expectation or []),
                display={"label": capability.get("name") or str(capability_id)},
            )
        ],
        session_id=session_id,
        scope_key=scope.stable_key(),
    )
    store.append_event(
        session_id,
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed", round_index=0),
        user_id=user_id,
    )
    event = _task8_action_executor(store).execute(
        session_id,
        plan.steps[0].action_id,
        confirmed=confirmed,
        user_id=user_id,
    )
    return event, session_id


def _agent_action_response(event: AgentEvent):
    confirmation_reason = event.payload.get("reason_code") if isinstance(event.payload, dict) else ""
    is_retryable_confirmation = event.event_type == "need_confirmation" and confirmation_reason not in {
        "confirmation_required",
        "",
    }
    evidence_items = event.payload.get("evidence_items") if isinstance(event.payload, dict) else []
    evidence_status = ""
    if isinstance(evidence_items, list) and evidence_items and isinstance(evidence_items[0], dict):
        evidence_status = str(evidence_items[0].get("status") or "").lower()
    event_status = str(getattr(event, "status", "") or "").lower()
    is_running = event.event_type == "tool_start" and event_status == "running"
    payload = {
        "success": (event.event_type in {"evidence", "need_confirmation", "need_action"} or is_running)
        and not is_retryable_confirmation
        and evidence_status not in {"failed", "cancelled", "corrupt"},
        "event": event.to_dict(),
    }
    if event.event_type == "evidence":
        payload["run_id"] = event.payload.get("run_id")
        payload["artifacts"] = event.payload.get("artifacts", [])
    if is_running:
        payload["status"] = "running"
        payload["run_id"] = event.run_id or event.payload.get("run_id")
        payload["profiler_task_id"] = event.payload.get("profiler_task_id") or ""
    if event.event_type in {"deny", "failed"}:
        payload["success"] = False
    if event_status in {"failed", "cancelled", "corrupt", "error"}:
        payload["success"] = False
    response = jsonify(payload)
    response.status_code = 200 if payload["success"] else 409
    return response


@agent_bp.route('/api/agent/sessions/<session_id>/actions/<action_id>/confirm', methods=['POST'])
@login_required
def confirm_agent_session_action(session_id: str, action_id: str):
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict) or data:
        return jsonify({"success": False, "error": "confirmation body cannot override action fields"}), 400
    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "error": "session not found"}), 404
    if session.get("scope_corrupt"):
        return jsonify({"success": False, "status": "corrupt_session_scope", "error": "session scope is corrupt"}), 409
    try:
        executor = _task8_action_executor(store)
        event = executor.execute(
            session_id,
            action_id,
            confirmed=True,
            user_id=current_user.id,
        )
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    return _agent_action_response(event)


@agent_bp.route('/api/agent/sessions/<session_id>/execute', methods=['POST'])
@login_required
def execute_agent_session_action(session_id: str):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "JSON object body is required"}), 400
    if set(data) - {"action_id", "confirmed"}:
        return jsonify({"success": False, "error": "execute accepts only persisted action_id and confirmed"}), 400
    action_id = data.get("action_id")
    if not isinstance(action_id, str) or not action_id.strip():
        return jsonify({"success": False, "error": "action_id is required"}), 400
    if "confirmed" in data and type(data["confirmed"]) is not bool:
        return jsonify({"success": False, "error": "confirmed must be a boolean"}), 400
    store = get_agent_session_store(database=db)
    session = store.get_session(session_id, user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "error": "session not found"}), 404
    try:
        event = _task8_action_executor(store).execute(
            session_id,
            action_id.strip(),
            confirmed=data.get("confirmed", False),
            user_id=current_user.id,
        )
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    return _agent_action_response(event)


def _agent_task_preflight_runner(draft: dict, user_id: int) -> dict:
    return agent_runtime.agent_task_preflight_runner(
        draft,
        user_id,
        draft_builder=_build_task_center_task_from_agent_draft,
    )


def _agent_task_execution_runner(draft: dict, user_id: int, execution_mode: str) -> dict:
    return agent_runtime.agent_task_execution_runner(
        draft,
        user_id,
        execution_mode,
        draft_builder=_build_task_center_task_from_agent_draft,
    )


def _build_task_center_task_from_agent_draft(draft: dict, user_id: int | None = None) -> dict:
    return agent_runtime.build_task_center_task_from_agent_draft(draft, user_id=user_id)


def _task_center_payload_from_agent_draft(draft: dict) -> dict:
    return agent_runtime.task_center_payload_from_agent_draft(draft)


def _parse_json_object(value):
    return agent_runtime.parse_json_object(value)


def _task_center_error_message(error_response) -> str:
    return agent_runtime.task_center_error_message(error_response)


@agent_bp.route('/api/agent/sessions/<session_id>/events', methods=['GET'])
@login_required
def stream_agent_session_events(session_id: str):
    store = get_agent_session_store(database=db)
    session = _read_only_session(store, session_id)
    if not session:
        return jsonify({"success": False, "error": "会话不存在"}), 404
    try:
        after_sequence = max(0, int(request.args.get("after_sequence", 0)))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "after_sequence must be an integer"}), 400

    def generate():
        for event in store.list_events(
            session_id,
            user_id=session["user_id"],
            after_sequence=after_sequence,
        ):
            yield event_to_sse_payload(
                AgentEvent(
                    event.get("type", "message"),
                    ActionExecutor._redact_payload(event.get("payload", {})),
                    session_id=session_id,
                    status=event.get("status", "pending"),
                    role_key=event.get("role_key", ""),
                    run_id=event.get("run_id", ""),
                    hypothesis_id=event.get("hypothesis_id", ""),
                    plan_step_id=event.get("plan_step_id", ""),
                    action_id=event.get("action_id", ""),
                    round_index=event.get("round_index", 0),
                    sequence_no=event.get("sequence_no", 0),
                    created_at=event.get("created_at") or "",
                )
            )

    return Response(stream_with_context(generate()), content_type='text/event-stream')


def _fetch_anomaly_context(connection_id: str) -> str:
    """获取异常事件上下文（供 AI 分析使用）"""
    if not connection_id:
        return ''

    try:
        from services.anomaly_detector import get_anomaly_detector
        detector = get_anomaly_detector()

        parts = connection_id.split('/')
        cluster = parts[0] if len(parts) > 0 else ''
        namespace = parts[1] if len(parts) > 1 else ''
        pod = parts[2] if len(parts) > 2 else ''

        result = detector.get_events(
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            page=1,
            page_size=10,  # 只取最近 10 条，避免上下文过长
        )

        events = result.get('events', [])
        if not events:
            return ''

        # 格式化异常事件为文本
        lines = ['[异常检测] 最近的异常事件（供分析参考）:']
        for evt in events:
            severity = evt.get('severity', 'unknown')
            rule_name = evt.get('rule_name', '未知规则')
            message = evt.get('message', '')
            created_at = evt.get('created_at', '')
            metric_value = evt.get('metric_value', '')
            threshold = evt.get('threshold', '')

            line = f"- [{severity.upper()}] {created_at} {rule_name}"
            if message:
                line += f": {message}"
            if metric_value and threshold:
                line += f" (指标值={metric_value}, 阈值={threshold})"
            lines.append(line)

        return '\n'.join(lines)

    except Exception as e:
        log.debug("获取异常上下文失败: %s", e)
        return ''


def _fetch_anomaly_events_list(connection_id: str) -> list:
    """获取异常事件列表（结构化数据，供前端渲染可点击卡片）"""
    if not connection_id:
        return []

    try:
        from services.anomaly_detector import get_anomaly_detector
        detector = get_anomaly_detector()

        parts = connection_id.split('/')
        cluster = parts[0] if len(parts) > 0 else ''
        namespace = parts[1] if len(parts) > 1 else ''
        pod = parts[2] if len(parts) > 2 else ''

        result = detector.get_events(
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            page=1,
            page_size=10,
        )

        events = result.get('events', [])
        return [
            {
                'id': evt.get('id'),
                'severity': evt.get('severity', 'unknown'),
                'rule_name': evt.get('rule_name', ''),
                'message': evt.get('message', ''),
                'created_at': evt.get('created_at', ''),
                'metric_value': evt.get('metric_value', ''),
                'threshold': evt.get('threshold', ''),
            }
            for evt in events
        ]

    except Exception as e:
        log.debug("获取异常事件列表失败: %s", e)
        return []


def _fallback_diagnosis_json(store, session_id: str, user_id: int, analysis: dict, reason: str):
    content = DeterministicDiagnosisReporter().build_content(analysis, reason)
    store.append_event(
        session_id,
        AgentEvent(
            "message",
            {"role": "assistant", "content": content},
            status="completed",
        ),
        user_id=user_id,
    )
    return jsonify({
        "success": True,
        "session_id": session_id,
        "mode": "deterministic_fallback",
        "analysis": analysis,
        "message": {
            "role": "assistant",
            "content": content,
        },
    })


def _fallback_diagnosis_response(
    store,
    session_id: str,
    user_id: int,
    analysis: dict,
    reason: str,
    anomaly_events: list = None,
):
    content = DeterministicDiagnosisReporter().build_content(analysis, reason)
    return Response(
        stream_with_context(
            _iter_fallback_diagnosis_events(
                store,
                session_id,
                user_id,
                analysis,
                content,
                anomaly_events,
            )
        ),
        content_type='text/event-stream',
        headers={'Cache-Control': 'no-cache'},
    )


def _iter_fallback_diagnosis_events(
    store,
    session_id: str,
    user_id: int,
    analysis: dict,
    content: str,
    anomaly_events: list = None,
):
    if anomaly_events:
        yield "data: " + json.dumps({
            'type': 'anomaly_events',
            'events': anomaly_events,
        }, ensure_ascii=False) + "\n\n"

    yield "data: " + json.dumps({
        'type': 'analysis',
        'payload': analysis,
    }, ensure_ascii=False) + "\n\n"

    yield "data: " + json.dumps({
        'type': 'content',
        'content': content,
        'mode': 'deterministic_fallback',
    }, ensure_ascii=False) + "\n\n"

    store.append_event(
        session_id,
        AgentEvent(
            "message",
            {"role": "assistant", "content": content},
            status="completed",
        ),
        user_id=user_id,
    )

    yield "data: " + json.dumps({
        'type': 'done',
        'session_id': session_id,
        'mode': 'deterministic_fallback',
    }, ensure_ascii=False) + "\n\n"


def _wrap_stream_response(
    resp,
    store,
    session_id: str,
    user_id: int,
    anomaly_events: list = None,
    analysis: dict = None,
):
    """包装流式响应，捕获 AI 回复并存入会话历史

    如果有异常事件，在流开始前先发送 anomaly_events SSE 事件。
    """
    original_generate = resp.response

    def wrapped_generate():
        # 先发送异常事件（供前端渲染可点击卡片）
        if anomaly_events:
            evt_data = json.dumps({
                'type': 'anomaly_events',
                'events': anomaly_events,
            }, ensure_ascii=False)
            yield f"data: {evt_data}\n\n"

        if analysis:
            evt_data = json.dumps({
                'type': 'analysis',
                'payload': analysis,
            }, ensure_ascii=False)
            yield f"data: {evt_data}\n\n"

        full_content = ''
        for chunk in original_generate:
            if isinstance(chunk, bytes):
                chunk_str = chunk.decode('utf-8', errors='replace')
            else:
                chunk_str = str(chunk)

            transformed_lines = []
            for line in chunk_str.split('\n'):
                if line.startswith('data: '):
                    data_str = line[6:].strip()
                    if not data_str:
                        transformed_lines.append(line)
                        continue
                    try:
                        data = json.loads(data_str)
                        event_type = data.get('type')
                        is_terminal = event_type in {'done', 'error'} or (
                            event_type is None and 'error' in data
                        )
                        if event_type == 'content':
                            full_content += data.get('content', '')
                        elif is_terminal:
                            data['session_id'] = session_id
                            line = "data: " + json.dumps(data, ensure_ascii=False)
                        if event_type == 'done':
                            if full_content:
                                store.append_event(
                                    session_id,
                                    AgentEvent(
                                        "message",
                                        {"role": "assistant", "content": full_content},
                                        status="completed",
                                    ),
                                    user_id=user_id,
                                )
                    except Exception:
                        pass
                transformed_lines.append(line)

            yield '\n'.join(transformed_lines)

    return Response(
        stream_with_context(wrapped_generate()),
        content_type=resp.content_type,
        headers=dict(resp.headers),
    )


@agent_bp.route('/api/agent/sessions/<session_id>', methods=['DELETE'])
@login_required
def clear_session(session_id: str):
    """清空会话历史"""
    deleted = get_agent_session_store(database=db).delete_session(session_id, current_user.id)
    return jsonify({"success": True, "deleted": deleted})


@agent_bp.route('/api/agent/sessions', methods=['GET'])
@login_required
def list_sessions():
    """列出当前用户的会话"""
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), 200))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "limit must be an integer"}), 400
    from services.agent_harness.evidence_hub import get_evidence_hub

    sessions = get_evidence_hub(database=db).list_sessions_summary(current_user.id, limit=limit)
    return jsonify({"success": True, "sessions": sessions})


@agent_bp.route('/api/agent/sessions/<session_id>/bundle', methods=['GET'])
@login_required
def get_session_evidence_bundle(session_id: str):
    """导出指定会话的脱敏证据包（供前端大模型或外部 Agent 消费）。"""
    from services.agent_harness.evidence_hub import get_evidence_hub

    try:
        bundle = get_evidence_hub(database=db).get_evidence_bundle(session_id, current_user.id)
        return jsonify({"success": True, "bundle": bundle})
    except LookupError as exc:
        return jsonify({"success": False, "error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@agent_bp.route('/api/agent/sessions/<session_id>/feedback', methods=['POST'])
@login_required
def submit_session_analysis_feedback(session_id: str):
    """接收外部或前端 Agent 回传的结构化分析结论与建议。"""
    from services.agent_harness.evidence_hub import get_evidence_hub

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "JSON object body is required"}), 400
    agent_source = str(payload.get("agent_source") or "frontend_llm").strip()
    try:
        result = get_evidence_hub(database=db).ingest_analysis_feedback(
            session_id,
            current_user.id,
            payload,
            agent_source=agent_source,
        )
        return jsonify({"success": True, **result})
    except LookupError as exc:
        return jsonify({"success": False, "error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
