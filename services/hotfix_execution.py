"""Manual-only hotfix capability. The general Agent registry never offers it."""
import hashlib
import json
import time
import uuid

from services import hotfix_changes
from services.agent_harness import agent_runtime
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, PlanStep

SOURCE = "platform_tool"
SOURCE_ID = "hotfix_redefine"
STEP_ID = "hotfix.redefine"
ROLE = "jvm-diagnosis-role"
SCHEMA = {
    "type": "object",
    "properties": {
        "backup_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        "class_file_path": {"type": "string", "minLength": 1},
        "artifact_id": {"type": "string", "minLength": 1},
        "artifact_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    },
    "required": ["backup_id", "class_file_path", "artifact_id", "artifact_sha256"],
    "additionalProperties": False,
}


def is_managed_step(step):
    return getattr(step, "execution_source", None) == SOURCE and getattr(step, "source_id", None) == SOURCE_ID


class ApprovedHotfix:
    """A request-local registry and adapter for one independently approved change.

    This capability cannot be discovered by a model, scheduled task, general
    Agent action endpoint or MCP. Only the reviewed hotfix route constructs it.
    """

    def __init__(self, store, record, service, connection, connection_check, role_registry, scope_resolver):
        self.store = store
        self.record = record
        self.service = service
        self.connection = connection
        self.connection_check = connection_check
        self.role_registry = role_registry
        self.scope_resolver = scope_resolver
        self.receipt = record["receipt"]
        self.key = self.receipt["connection_id"]
        self.actor = record["owner"]
        self.rollback = record["status"] == "rollback_approved"
        self.scope = DiagnosisScope(scope_type="pod", cluster_name=connection.target.cluster_name,
                                    namespace=connection.target.namespace, pod_name=connection.target.pod_name,
                                    container_name=self.receipt["identity"]["container"])
        if "/".join((self.scope.cluster_name, self.scope.namespace, self.scope.pod_name)) != self.key:
            raise ValueError("变更单与连接不匹配")

    def get_role(self, role_key):
        return self.role_registry.get_role(role_key) if role_key == ROLE else None

    def find_candidate(self, source, source_id, scope, role, user_id):
        if (source != SOURCE or source_id != SOURCE_ID or user_id != self.actor
                or getattr(role, "role_key", None) != ROLE
                or scope.stable_key() != self.scope.stable_key()
                or not self.connection_check()):
            return None
        return CapabilityOption(
            source=SOURCE, source_id=SOURCE_ID, reference_id=SOURCE_ID, role_key=ROLE,
            name=SOURCE_ID, description="执行已独立审核并人工确认的单类热更新",
            category="hotfix", runtime="arthas", risk_level="high", parameters_schema=SCHEMA,
            evidence_expectation=("task_run",),
            source_snapshot={"source": SOURCE, "source_id": SOURCE_ID, "name": SOURCE_ID},
            source_revision_digest=hashlib.sha256(b"reviewed-hotfix-v1").hexdigest(),
        )

    def executor(self):
        return agent_runtime.build_agent_action_executor(
            self.store, capability_registry=self, scope_resolver=self.scope_resolver,
            preflight_runner=self.preflight, execution_runner=self.execute,
        )

    def checked_artifact(self):
        if not self.connection_check():
            raise PermissionError("连接或授权已变化")
        checked = hotfix_changes.recheck(self.record, self.service, self.connection)
        if not self.connection_check():
            raise PermissionError("连接或授权已变化")
        path = checked["original"]["class_file_path"] if self.rollback else checked["class_file_path"]
        digest = self.receipt["original"]["artifact_sha256"] if self.rollback else self.receipt["candidate_sha256"]
        artifact, _ = self.service.prepare_class_artifact(path, self.key, artifact_sha256=digest)
        if artifact is None:
            raise ValueError("已审核文件已变化")
        return artifact, path

    def params(self, artifact, path):
        return dict(backup_id=self.record["backup_id"], class_file_path=path,
                    artifact_id=artifact.artifact_id, artifact_sha256=artifact.sha256)

    def prepare(self):
        artifact, path = self.checked_artifact()
        scope = self.scope_resolver.resolve(self.scope, self.actor)
        if scope.stable_key() != self.scope.stable_key():
            raise ValueError("诊断目标已变化")
        session = self.store.create_session(self.actor, "diagnosis", scope,
                                            "已审核热修复：" + self.receipt["name"])
        session_id = session["session_id"]
        action_id = "act-" + uuid.uuid4().hex
        plan = DiagnosisPlan(plan_id="plan-" + uuid.uuid4().hex, session_id=session_id,
                             scope_key=scope.stable_key(), steps=[PlanStep(
                                 action_id=action_id, plan_step_id=STEP_ID, hypothesis_id="reviewed-hotfix",
                                 role_key=ROLE, execution_source=SOURCE, source_id=SOURCE_ID,
                                 params=self.params(artifact, path), risk_level="high", requires_confirmation=True,
                                 evidence_expectation=("task_run",), timeout_seconds=60,
                                 display={"name": SOURCE_ID, "description": "人工确认已审核字节码"},
                             )])
        self.store.append_event(session_id, AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
                                user_id=self.actor)
        event = self.executor().execute(session_id, action_id, confirmed=False, user_id=self.actor)
        if event.event_type != "need_confirmation" or event.payload.get("reason_code") != "confirmation_required":
            raise ValueError("无法生成待确认动作，请核对权限和目标")
        return dict(session_id=session_id, action_id=action_id, class_file_path=path,
                    sha256=artifact.sha256, rollback=self.rollback, backup_id=self.record["backup_id"])

    def validate_draft(self, draft, user_id):
        if user_id != self.actor or draft.get("execution_source") != SOURCE:
            raise PermissionError("无权执行热更新")
        params = json.loads(draft["params_json"])
        target = json.loads(draft["target_json"])
        context = params.get("agent_context") or {}
        if (params.get("source_snapshot", {}).get("source_id") != SOURCE_ID
                or context.get("plan_step_id") != STEP_ID
                or any(target.get(k) != getattr(self.scope, k)
                       for k in ("cluster_name", "namespace", "pod_name", "container_name"))):
            raise ValueError("动作与审核目标不一致")
        artifact, path = self.checked_artifact()
        if params.get("tool_params") != self.params(artifact, path):
            raise ValueError("动作与审核工件不一致")
        return artifact, path

    def preflight(self, draft, user_id):
        try:
            self.validate_draft(draft, user_id)
        except (PermissionError, ValueError) as exc:
            return {"can_run": False, "status": "invalid", "message": str(exc)}
        return {"can_run": True, "status": "ready"}

    def execute(self, draft, user_id, execution_mode):
        """Dispatch only from the governed ActionExecutor, recording its real run."""
        from api import task_center
        from services.audit_service import AuditService

        if execution_mode != "agent":
            raise PermissionError("必须经过持久化动作确认")
        artifact, path = self.validate_draft(draft, user_id)
        # The route binds the exact approved bytes before ActionExecutor consumes
        # its one-shot token. The service refuses an unbound/mismatched artifact.
        started = time.monotonic()
        # The SafetyGate has consumed the confirmation and the action has been
        # durably claimed. Only now advance the review journal (CAS). Expired
        # confirmations must not leave a change falsely marked as executing.
        context = json.loads(draft["params_json"])["agent_context"]
        target = json.loads(draft["target_json"])
        dispatch = {k: context[k] for k in ("session_id", "action_id", "plan_id", "plan_step_id")}
        dispatch.update(artifact_id=artifact.artifact_id, artifact_sha256=artifact.sha256,
                        target={k: target[k] for k in ("cluster_name", "namespace", "pod_name", "container_name")})
        hotfix_changes.append_decision(self.store._db, self.record, user_id, "_dispatch",
                                       dispatch, AuditService._get_client_info())
        with task_center.governed_agent_execution():
            run_id = task_center._create_run_record(draft, user_id, execution_mode)
            try:
                result = self.service.execute_redefine(
                    self.connection, path, self.key, user_id,
                    identity=self.receipt["identity"], loader=self.receipt["loader"],
                    class_name=self.receipt["name"], authorization_check=self.connection_check,
                )
                ok = result.get("ok") is True and result.get("sha256") == artifact.sha256
                message = result.get("output") if ok else result.get("error") or "热更新结果无法核实"
            except Exception:
                ok, message = False, "热更新执行中断，请核对 JVM 实际状态，勿重复执行"
            finished = task_center._finish_run_record(run_id, {
                "status": "success" if ok else "failed", "exit_code": 0 if ok else 1,
                "stdout": json.dumps({"message": message, "class_name": self.receipt["name"],
                                      "artifact_sha256": artifact.sha256, "identity": self.receipt["identity"],
                                      "loader": self.receipt["loader"]}, ensure_ascii=False),
                "error_message": "" if ok else message, "message": message,
                "duration_ms": int((time.monotonic() - started) * 1000),
            })
            task_center._audit_task_run(finished, draft, user_id, execution_mode)
            return finished
