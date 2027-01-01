"""
MCP Standard Server — 将 K8s Arthas 诊断平台能力暴露为标准 MCP Tools

支持两种传输模式：
  - stdio:  Claude Desktop / Cursor 等本地客户端
  - HTTP:   远程客户端通过 /mcp/{token} 端点连接

每个 MCP Tool 声明诊断能力；外部真实执行必须经受治理的 Task Center 路径。
只读 Pod 工具可直接读取已建立的连接，旧版 Arthas 直连工具 fail closed。
"""
import json
import logging
import asyncio
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, List
from datetime import datetime
from pathlib import Path

# `python services/mcp_server.py` 只会把 services/ 目录放进 sys.path；工具被真实调用时
# 才惰性导入 services / backend 包，缺仓库根会 ModuleNotFoundError（能列出工具却调不动）。
# 这是 Claude Desktop / Cursor / HolmesGPT 等 stdio 客户端可用的前提。
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

log = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════════
# MCP Tool 定义（与 diagnosis_capabilities 对齐）
# ═══════════════════════════════════════════════════════════════════════════════

TOOLS = [
    # ── Level 1: 快捷工具 ──
    {
        "name": "jvm_dashboard",
        "description": "获取 JVM 实时仪表板：线程列表、内存各区域、GC 统计、系统信息。问题排查第一步。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "Arthas 连接 ID (格式: cluster/namespace/pod)"},
                "refresh_count": {"type": "integer", "default": 1, "description": "刷新次数"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "thread_top",
        "description": "查看 CPU 占用最高的 N 个线程及其堆栈。用于 CPU 飙高排查。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "count": {"type": "integer", "default": 10, "description": "显示线程数"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "thread_stack",
        "description": "获取 CPU 热点线程的堆栈，用于定位高 CPU 线程正在执行的方法。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "count": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "热点线程数量"
                }
            },
            "additionalProperties": False
        }
    },
    {
        "name": "deadlock_detect",
        "description": "检测线程死锁和持锁阻塞。用于接口无响应、请求堆积场景。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "memory_info",
        "description": "查看 JVM 内存各区域使用情况（heap/nonheap/buffer），定位内存泄漏区域。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "jvm_info",
        "description": "查看 JVM 详细信息：JDK 版本、GC 算法、启动参数、classpath。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"}
            },
            "required": ["connection_id"]
        }
    },
    # ── Level 2: 诊断工具 ──
    {
        "name": "trace_method",
        "description": "追踪方法调用链路及各节点耗时，精准定位性能瓶颈在哪个子调用。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "class_name": {"type": "string", "description": "全限定类名 (如 com.example.UserService)"},
                "method": {"type": "string", "default": "*", "description": "方法名 (支持通配符)"},
                "count": {"type": "integer", "default": 5, "description": "追踪次数"},
                "min_cost_ms": {"type": "number", "default": 0, "description": "只追踪耗时超过此值的调用 (ms)"}
            },
            "required": ["connection_id", "class_name"]
        }
    },
    {
        "name": "watch_method",
        "description": "观测方法入参、返回值、异常信息。用于排查偶发异常、查看业务数据。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "class_name": {"type": "string", "description": "全限定类名"},
                "method": {"type": "string", "default": "*", "description": "方法名"},
                "express": {"type": "string", "default": "{params,returnObj,throwExp}", "description": "OGNL 表达式"},
                "count": {"type": "integer", "default": 5, "description": "观测次数"},
                "expand": {"type": "integer", "default": 2, "description": "对象展开层级"}
            },
            "required": ["connection_id", "class_name"]
        }
    },
    {
        "name": "jad_class",
        "description": "反编译查看运行时源码，确认线上代码版本。用于排查热修复是否生效。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "class_name": {"type": "string", "description": "全限定类名"},
                "method": {"type": "string", "default": "", "description": "方法名 (可选，只看指定方法)"}
            },
            "required": ["connection_id", "class_name"]
        }
    },
    {
        "name": "search_class",
        "description": "搜索已加载的类，查看来源 JAR、ClassLoader。用于排查类冲突。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "pattern": {"type": "string", "description": "类名模式 (支持通配符如 *UserService*)"},
                "detail": {"type": "boolean", "default": True, "description": "显示详细信息"}
            },
            "required": ["connection_id", "pattern"]
        }
    },
    {
        "name": "stack_trace",
        "description": "查看方法调用栈，定位某个方法被谁调用的。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "class_name": {"type": "string", "description": "全限定类名"},
                "method": {"type": "string", "default": "*", "description": "方法名"},
                "count": {"type": "integer", "default": 5, "description": "采样次数"}
            },
            "required": ["connection_id", "class_name"]
        }
    },
    {
        "name": "monitor_method",
        "description": "统计方法调用 QPS、RT、成功率。适合接口压测时监控。当前 MCP 直连已禁用，请通过受治理的 Task Center 诊断计划执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "class_name": {"type": "string", "description": "全限定类名"},
                "method": {"type": "string", "default": "*", "description": "方法名"},
                "interval": {"type": "integer", "default": 5, "description": "统计周期(秒)"},
                "count": {"type": "integer", "default": 6, "description": "统计轮次"}
            },
            "required": ["connection_id", "class_name"]
        }
    },
    # ── Level 3: 采样分析 ──
    {
        "name": "profiler_cpu",
        "description": "async-profiler CPU 采样。必须引用诊断计划中已持久化的 session_id 与 action_id；采样目标和参数不能由调用方覆盖。首次以 confirmed=false 发起确认，再以 confirmed=true 执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "持久化诊断会话 ID"},
                "action_id": {"type": "string", "description": "持久化诊断动作 ID"},
                "confirmed": {"type": "boolean", "default": False, "description": "中风险采样确认位"}
            },
            "required": ["session_id", "action_id"],
            "additionalProperties": False
        },
        "executionParametersSchema": {
            "type": "object",
            "properties": {
                "duration": {"type": "integer", "const": 30},
                "event": {"type": "string", "const": "cpu"}
            },
            "required": ["duration", "event"],
            "additionalProperties": False
        }
    },
    {
        "name": "thread_dump",
        "risk_level": "medium",
        "description": "导出线程 Dump 并分析锁等待环。必须引用已有计划，先请求确认，再以 confirmed=true 执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "持久化诊断会话 ID"},
                "action_id": {"type": "string", "description": "持久化诊断动作 ID"},
                "confirmed": {"type": "boolean", "default": False, "description": "线程采集确认位"}
            },
            "required": ["session_id", "action_id"],
            "additionalProperties": False
        },
        "executionParametersSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False
        }
    },
    # ── 只读工具 ──
    {
        "name": "pod_status",
        "description": "获取 Pod 运行状态、容器信息、重启次数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "pod_metrics",
        "description": "获取 Pod 的 CPU/内存/网络/进程指标。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"}
            },
            "required": ["connection_id"]
        }
    },
    {
        "name": "execute_arthas",
        "description": "旧版任意命令入口已禁用，MCP 直连返回 governed_execution_required。请通过受治理的 Task Center 诊断计划使用已注册能力。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string", "description": "连接 ID"},
                "command": {"type": "string", "description": "Arthas 命令 (如 'logger', 'sysprop java.version')"}
            },
            "required": ["connection_id", "command"]
        }
    },
    # ── 证据上下文与分析回传（Agent 间协同） ──
    {
        "name": "diagnosis_list_sessions",
        "description": "列出当前诊断会话摘要（含主动异常预检生成的会话），供外部 Agent 发现待分析任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20, "description": "返回数量上限"}
            }
        }
    },
    {
        "name": "diagnosis_get_evidence_bundle",
        "description": "获取指定诊断会话的脱敏证据包（结构化 *_facts、关联结论、未决项、历史记忆与待确认动作），供外部 Agent 进行根因分析。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "诊断会话 ID"}
            },
            "required": ["session_id"]
        }
    },
    {
        "name": "diagnosis_get_scope_context",
        "description": "获取指定 K8s 诊断范围（service/workload/pod/node）的历史画像、服务记忆（MEMORY.md）、Playbook 与相似故障案例。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "object", "description": "DiagnosisScope 对象（如 {scope_type:'service', cluster_name:'...', namespace:'...', service_name:'...'}）"}
            },
            "required": ["scope"]
        }
    },
    {
        "name": "diagnosis_submit_analysis",
        "description": "外部 Agent 完成分析后，将结构化根因、假设、建议与建议动作（需引用真实 evidence_id）回传给平台落库并推送前端确认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "诊断会话 ID"},
                "agent_name": {"type": "string", "default": "external_mcp", "description": "外部 Agent 标识"},
                "summary": {"type": "string", "description": "诊断结论摘要"},
                "root_cause": {"type": "string", "description": "根因归纳"},
                "supporting_evidence_ids": {"type": "array", "items": {"type": "string"}, "description": "引用的真实 evidence_id 列表"},
                "hypotheses": {"type": "array", "items": {"type": "object"}, "description": "假设列表"},
                "inferences": {"type": "array", "items": {"type": "object"}, "description": "推理列表"},
                "recommendations": {"type": "array", "items": {"type": "object"}, "description": "可执行建议列表"},
                "suggested_actions": {"type": "array", "items": {"type": "object"}, "description": "建议后续执行的受治理能力（由人确认）"},
                "requires_human_decision": {"type": "boolean", "default": True}
            },
            "required": ["session_id", "summary"]
        }
    },
]


# ═══════════════════════════════════════════════════════════════════════════════
# Tool 执行器
# ═══════════════════════════════════════════════════════════════════════════════


def _get_connection(connection_id: str):
    """获取 Arthas 连接对象"""
    try:
        from backend.app_context import connections, connections_lock
        with connections_lock:
            entry = connections.get(connection_id)
        if entry and entry.get('conn'):
            conn = entry['conn']
            if hasattr(conn, 'http_client') and conn.http_client:
                return conn
        return None
    except Exception as e:
        log.error("获取连接失败: %s", e)
        return None


def _format_result(result: Any) -> str:
    """格式化执行结果为文本"""
    if isinstance(result, dict):
        state = str(result.get("state", "")).upper()
        if state == "FAILED":
            log.error("Arthas command returned FAILED: %s", result.get("message", ""))
            return _tool_error("failed", "arthas_command_failed", "Arthas 命令执行失败，请查看服务端日志。")
        if state == "REQUIRE_CONFIRM":
            return json.dumps({
                "status": "needs_confirmation",
                "reason_code": "arthas_confirmation_required",
                "risk_level": result.get("risk_level", "high"),
                "message": "该 Arthas 命令需要人工确认。",
            }, ensure_ascii=False)
        body = result.get("body", "")
        if body:
            return body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=2)
        return json.dumps(result, ensure_ascii=False, indent=2)
    return str(result)


def execute_tool_with_connection(conn: Any, tool_name: str, arguments: Dict[str, Any]) -> str:
    """Execute Task Center-approved MCP tools with a trusted connection object."""
    if conn is None:
        raise ValueError("trusted Arthas connection is required")
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")

    from backend.core.arthas_executor import ArthasCommandExecutor

    if tool_name == "jvm_dashboard":
        command = f"dashboard -n {arguments.get('refresh_count', 1)}"
    elif tool_name in {"thread_top", "thread_stack"}:
        command = f"thread -n {arguments.get('count', 10)}"
    elif tool_name == "deadlock_detect":
        command = "thread -b"
    elif tool_name == "memory_info":
        command = "memory"
    elif tool_name == "jvm_info":
        command = "jvm"
    else:
        raise ValueError(f"Task Center MCP tool is not executable in this phase: {tool_name}")

    return _format_result(ArthasCommandExecutor.execute(conn, command))


_EVIDENCE_HUB_TOOLS = frozenset({
    "diagnosis_list_sessions",
    "diagnosis_get_evidence_bundle",
    "diagnosis_get_scope_context",
    "diagnosis_submit_analysis",
})

_GOVERNED_ARTIFACT_TOOLS = frozenset({"profiler_cpu", "thread_dump"})
_DIRECT_EXECUTION_TOOLS = frozenset({
    "jvm_dashboard",
    "thread_top",
    "thread_stack",
    "deadlock_detect",
    "memory_info",
    "jvm_info",
    "trace_method",
    "watch_method",
    "jad_class",
    "search_class",
    "stack_trace",
    "monitor_method",
    "execute_arthas",
})
_TRUSTED_MCP_IDENTITY = ContextVar("trusted_mcp_identity", default=None)


@contextmanager
def trusted_mcp_identity(user_id: int, registration_id: int):
    if type(user_id) is not int or user_id <= 0 or type(registration_id) is not int or registration_id <= 0:
        raise ValueError("trusted MCP identity is invalid")
    token = _TRUSTED_MCP_IDENTITY.set({
        "user_id": user_id,
        "registration_id": registration_id,
    })
    try:
        yield
    finally:
        _TRUSTED_MCP_IDENTITY.reset(token)


def get_trusted_mcp_identity():
    identity = _TRUSTED_MCP_IDENTITY.get()
    return dict(identity) if identity is not None else None


def _tool_error(status: str, reason_code: str, message: str) -> str:
    return json.dumps({
        "status": status,
        "reason_code": reason_code,
        "message": message,
    }, ensure_ascii=False)


def _execute_evidence_hub_tool(tool_name: str, arguments: Dict[str, Any]) -> str:
    from services.agent_harness.evidence_hub import get_evidence_hub

    identity = get_trusted_mcp_identity()
    if identity is None:
        return _tool_error(
            "failed",
            "trusted_identity_required",
            "诊断证据工具只能由已认证的 MCP 传输层调用。",
        )
    hub = get_evidence_hub()
    user_id = identity["user_id"]
    if tool_name == "diagnosis_list_sessions":
        data = hub.list_sessions_summary(user_id, limit=int(arguments.get("limit") or 20))
    elif tool_name == "diagnosis_get_evidence_bundle":
        data = hub.get_evidence_bundle(str(arguments.get("session_id") or ""), user_id)
    elif tool_name == "diagnosis_get_scope_context":
        data = hub.get_scope_context(arguments.get("scope") or {}, user_id)
    elif tool_name == "diagnosis_submit_analysis":
        data = hub.ingest_analysis_feedback(
            str(arguments.get("session_id") or ""),
            user_id,
            arguments,
            agent_source="external_mcp",
        )
    else:
        return f"未知工具: {tool_name}"
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _governed_event_result(event):
    payload = event.payload if isinstance(event.payload, dict) else {}
    status = event.status
    if event.event_type == "need_confirmation":
        status = "needs_confirmation"
    result = {
        "status": "failed" if event.event_type in {"deny", "failed"} else status,
        "reason_code": payload.get("reason_code") or "",
        "message": payload.get("message") or payload.get("reason") or "",
        "event_type": event.event_type,
        "session_id": event.session_id,
        "action_id": event.action_id,
        "risk_level": payload.get("risk_level") or "",
        "run_id": event.run_id or payload.get("run_id") or "",
    }
    if event.event_type == "evidence":
        result["artifacts"] = payload.get("artifacts") or []
    if status == "running":
        result["profiler_task_id"] = payload.get("profiler_task_id") or ""
    return json.dumps(result, ensure_ascii=False)


def _execute_governed_artifact_tool(tool_name: str, arguments: Dict[str, Any]) -> str:
    if not isinstance(arguments, dict):
        return _tool_error("failed", "tool_arguments_invalid", "采样工具参数必须是对象。")
    if not (
        isinstance(arguments.get("session_id"), str) and arguments["session_id"].strip()
        and isinstance(arguments.get("action_id"), str) and arguments["action_id"].strip()
    ):
        return _tool_error(
            "failed",
            "diagnosis_context_required",
            "采样工具必须引用诊断计划中已持久化的 session_id 与 action_id。",
        )
    identity = get_trusted_mcp_identity()
    if identity is None:
        return _tool_error(
            "failed",
            "trusted_identity_required",
            "采样工具只能由已认证的 MCP 传输层调用。",
        )
    allowed = {"session_id", "action_id"}
    if tool_name in _GOVERNED_ARTIFACT_TOOLS:
        allowed.add("confirmed")
    if set(arguments) - allowed:
        return _tool_error(
            "failed",
            "tool_arguments_invalid",
            "采样工具只接受持久化诊断上下文与确认位，不接受目标或采样参数覆盖。",
        )
    if "confirmed" in arguments and type(arguments["confirmed"]) is not bool:
        return _tool_error("failed", "tool_arguments_invalid", "confirmed 必须是布尔值。")
    if tool_name not in _GOVERNED_ARTIFACT_TOOLS:
        return _tool_error(
            "failed",
            "execution_adapter_missing",
            "采样工具尚未接入受治理的 Task Center 执行适配器。",
        )

    try:
        from api.agent import _task8_action_executor
        from services.agent_harness.session_store import get_agent_session_store

        store = get_agent_session_store()
        event = _task8_action_executor(store).execute(
            arguments["session_id"],
            arguments["action_id"],
            confirmed=arguments.get("confirmed", False),
            user_id=identity["user_id"],
            expected_source_id=f"{identity['registration_id']}:{tool_name}",
        )
        return _governed_event_result(event)
    except PermissionError:
        return _tool_error(
            "failed",
            "diagnosis_access_denied",
            "诊断会话不存在或不属于当前用户。",
        )
    except ValueError:
        return _tool_error(
            "failed",
            "diagnosis_context_invalid",
            "诊断会话或持久化动作无效。",
        )
    except Exception:
        log.error("MCP governed artifact tool '%s' 执行失败", tool_name, exc_info=True)
        return _tool_error("failed", "tool_execution_failed", "工具执行失败，请查看服务端日志。")


async def execute_tool(tool_name: str, arguments: Dict[str, Any]) -> str:
    """执行 MCP Tool，返回文本结果"""
    if tool_name in _EVIDENCE_HUB_TOOLS:
        try:
            return _execute_evidence_hub_tool(tool_name, arguments)
        except Exception as e:
            log.error("MCP evidence hub tool '%s' 执行失败: %s", tool_name, e, exc_info=True)
            return _tool_error("failed", "evidence_hub_failed", "诊断证据服务暂不可用，请查看服务端日志。")

    if tool_name in _GOVERNED_ARTIFACT_TOOLS:
        return _execute_governed_artifact_tool(tool_name, arguments)

    if tool_name in _DIRECT_EXECUTION_TOOLS:
        return _tool_error(
            "need_action",
            "governed_execution_required",
            "该工具只能通过受治理的 Task Center 诊断计划执行，不能从 MCP 直连 Arthas。",
        )
    if tool_name not in {"pod_status", "pod_metrics"}:
        return _tool_error("failed", "tool_not_found", "未知工具。")

    conn_id = arguments.get("connection_id", "")
    try:
        conn = _get_connection(conn_id)
        if not conn:
            return _tool_error(
                "need_action",
                "connection_unavailable",
                "Arthas 连接不可用，请先在 Web 界面建立连接。",
            )

        if tool_name == "pod_status":
            target = conn.target
            info = {
                "cluster": target.cluster_name,
                "namespace": target.namespace,
                "pod": target.pod_name,
                "container": target.container,
                "alive": conn.is_alive() if hasattr(conn, 'is_alive') else 'unknown',
                "java_pid": getattr(conn, 'java_pid', None),
                "arthas_version": getattr(conn, 'arthas_version', None),
            }
            return json.dumps(info, ensure_ascii=False, indent=2)

        from backend.pod_monitor import collect_pod_snapshot, KubectlRunner
        target = conn.target
        runner = conn.executor
        snapshot = collect_pod_snapshot(runner, target.namespace, target.pod_name, target.container)
        cm = snapshot.get("container_metrics", {})
        top = snapshot.get("top_metrics", {})
        procs = snapshot.get("processes")
        processes_observed = (isinstance(procs, list) and not snapshot.get("processes_error")
                              and not cm.get("processes_error") and not snapshot.get("error"))
        memory_limit = cm.get("cgroup_mem_limit_bytes")
        summary = {
            "cpu": top.get("cpu_millicores", "N/A"),
            "memory": top.get("memory_bytes", "N/A"),
            "memory_limit": memory_limit if memory_limit is not None else "N/A",
            "memory_limit_state": ("bounded" if memory_limit is not None
                                   else "unbounded_at_cgroup" if cm.get("cgroup_mem_limit_unbounded") is True
                                   else "unknown"),
            "cpu_throttled_time_ns": cm.get("cpu_throttled_time"),
            "cpu_nr_throttled": cm.get("cpu_nr_throttled"),
            "pid1_open_fds": cm.get("open_fds"),
            "process_count": len(procs) if processes_observed else None,
            "process_status": "observed" if processes_observed else "unknown",
            "top_processes": [
                {"pid": p.get("pid"), "cpu": p.get("cpu"), "mem": p.get("mem"),
                 **({"cpu_ticks": p["cpu_ticks"]} if "cpu_ticks" in p else {})}
                for p in (procs[:5] if processes_observed else [])
            ],
        }
        return json.dumps(summary, ensure_ascii=False, indent=2)

    except Exception as e:
        log.error("MCP tool '%s' 执行失败: %s", tool_name, e, exc_info=True)
        return _tool_error("failed", "tool_execution_failed", "工具执行失败，请查看服务端日志。")


# ═══════════════════════════════════════════════════════════════════════════════
# MCP Server (基于 mcp SDK)
# ═══════════════════════════════════════════════════════════════════════════════

def create_mcp_server():
    """创建 MCP Server 实例；stdio 身份只能由显式环境配置注入。"""
    import os
    from contextlib import nullcontext
    try:
        from mcp.server import Server
        from mcp.types import Tool, TextContent
    except ImportError:
        log.error("mcp SDK 未安装。请运行: pip install mcp")
        raise

    server = Server("arthas-diagnosis")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name=t["name"],
                description=t["description"],
                inputSchema=t["inputSchema"],
            )
            for t in TOOLS
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        try:
            try:
                user_id = int(os.environ.get("MCP_STDIO_USER_ID", ""))
                registration_id = int(os.environ.get("MCP_STDIO_REGISTRATION_ID", ""))
                identity_context = trusted_mcp_identity(user_id, registration_id)
            except (TypeError, ValueError):
                identity_context = nullcontext()
            with identity_context:
                result = await execute_tool(name, arguments)
            try:
                structured = json.loads(result)
            except (TypeError, json.JSONDecodeError):
                structured = None
            if not isinstance(structured, dict):
                structured = {"format": "text", "result": result}
            return [TextContent(type="text", text=result)], structured
        except Exception:
            log.error("MCP stdio tool '%s' 执行失败", name, exc_info=True)
            result = _tool_error("failed", "tool_execution_failed", "工具执行失败，请查看服务端日志。")
            return [TextContent(type="text", text=result)], json.loads(result)

    return server


# ═══════════════════════════════════════════════════════════════════════════════
# 入口：stdio 模式
# ═══════════════════════════════════════════════════════════════════════════════

async def run_stdio():
    """以 stdio 模式运行 MCP Server（供 Claude Desktop / Cursor 调用）"""
    try:
        from mcp.server.stdio import stdio_server
    except ImportError:
        log.error("mcp SDK 未安装。请运行: pip install mcp")
        return

    server = create_mcp_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_stdio())
