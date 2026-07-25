import json
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from models.db import db

from .contracts import (
    AgentEvent,
    DiagnosisPlan,
    DiagnosisScope,
    ServiceKey,
    sanitize_model_analysis,
)


class AgentSessionStore:
    _sequence_lock = threading.Lock()

    def __init__(self, database=None):
        self._db = database or db

    def create_session(
        self,
        user_id: int,
        scene,
        scope=None,
        problem=None,
        status: str = "active",
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        scene, scope, problem = self._normalize_create_arguments(scene, scope, problem)
        session_id = session_id or uuid.uuid4().hex
        self._db.execute(
            """INSERT INTO agent_sessions
               (id, user_id, scene, scope_type, scope_json, problem_text, status)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                user_id,
                scene,
                scope.scope_type,
                json.dumps(scope.to_dict(), ensure_ascii=False),
                problem,
                status,
            ),
        )
        return self.get_session(session_id, user_id=user_id)

    def get_session(self, session_id: str, user_id: Optional[int] = None) -> Dict[str, Any]:
        sql = "SELECT * FROM agent_sessions WHERE id = ?"
        params: tuple = (session_id,)
        if user_id is not None:
            sql += " AND user_id = ?"
            params += (user_id,)
        row = self._db.fetch_one(sql, params)
        return self._session_from_row(row) if row else {}

    def list_sessions(self, user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self._db.fetch_all(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM agent_events e
                       WHERE e.session_id = s.id AND e.event_type = 'message') AS message_count
               FROM agent_sessions s
               WHERE s.user_id = ?
               ORDER BY s.updated_at DESC, s.created_at DESC
               LIMIT ?""",
            (user_id, max(1, int(limit))),
        )
        return [self._session_from_row(row) for row in rows]

    def update_session(
        self,
        session_id: str,
        user_id: int,
        **allowed_fields,
    ) -> Dict[str, Any]:
        field_map = {
            "scene": "scene",
            "problem": "problem_text",
            "problem_text": "problem_text",
            "status": "status",
            "current_stage": "current_stage",
            "latest_report_id": "latest_report_id",
            "closed_at": "closed_at",
        }
        updates = {
            field_map[key]: value
            for key, value in allowed_fields.items()
            if key in field_map
        }
        scope = allowed_fields.get("scope")
        if scope is not None:
            scope = self._coerce_scope(scope)
            existing = self.get_session(session_id, user_id=user_id)
            if not existing:
                return {}
            if existing.get("scope_corrupt"):
                raise ValueError("session scope is corrupt")
            existing_scope = DiagnosisScope.from_dict(existing["scope"])
            if existing_scope.stable_key() != scope.stable_key():
                raise ValueError("stable scope cannot be replaced")
            updates["scope_type"] = scope.scope_type
            updates["scope_json"] = json.dumps(scope.to_dict(), ensure_ascii=False)
        if not updates:
            return self.get_session(session_id, user_id=user_id)
        if updates.get("status") == "closed" and "closed_at" not in updates:
            updates["closed_at"] = datetime.now().isoformat()
        updates["updated_at"] = datetime.now().isoformat()

        set_clause = ", ".join(f"{column} = ?" for column in updates)
        params = tuple(updates.values()) + (session_id, user_id)
        cursor = self._db.execute(
            f"UPDATE agent_sessions SET {set_clause} WHERE id = ? AND user_id = ?",
            params,
        )
        if cursor.rowcount == 0:
            return {}
        return self.get_session(session_id, user_id=user_id)

    def delete_session(self, session_id: str, user_id: int) -> bool:
        cursor = self._db.execute(
            "DELETE FROM agent_sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        )
        return cursor.rowcount > 0

    def append_event(
        self,
        session_id: str,
        event: AgentEvent,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent):
            raise ValueError("event must be an AgentEvent")

        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                ownership_sql = "SELECT user_id FROM agent_sessions WHERE id = ?"
                ownership_params: tuple = (session_id,)
                if user_id is not None:
                    ownership_sql += " AND user_id = ?"
                    ownership_params += (user_id,)
                session = connection.execute(ownership_sql, ownership_params).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                payload = dict(event.payload or {})
                if event.event_type in {"analysis", "role_result"}:
                    safe_payload = sanitize_model_analysis(payload)
                    payload = safe_payload if isinstance(safe_payload, dict) else {}
                    event.payload = payload
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, role_key,
                        status, run_id, hypothesis_id, plan_step_id, action_id,
                        payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        event.round_index,
                        event.event_type,
                        event.role_key or None,
                        event.status,
                        event.run_id or payload.get("run_id") or None,
                        event.hypothesis_id or payload.get("hypothesis_id") or None,
                        event.plan_step_id or payload.get("plan_step_id") or None,
                        event.action_id or payload.get("action_id") or None,
                        json.dumps(payload, ensure_ascii=False),
                        event.created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), session_id),
                )

        event.session_id = session_id
        event.sequence_no = sequence_no
        stored = event.to_dict()
        stored["id"] = event_id
        stored["run_id"] = event.run_id or payload.get("run_id") or ""
        stored["hypothesis_id"] = event.hypothesis_id or payload.get("hypothesis_id") or ""
        stored["plan_step_id"] = event.plan_step_id or payload.get("plan_step_id") or ""
        stored["action_id"] = event.action_id or payload.get("action_id") or ""
        return stored

    def claim_action(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        action_id: str,
        event: AgentEvent,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent):
            raise ValueError("event must be an AgentEvent")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id, status, scope_json FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session or str(session["status"] or "active").lower() == "closed":
                    return {"status": "invalid", "event": None}

                rows = connection.execute(
                    "SELECT * FROM agent_events WHERE session_id = ? ORDER BY sequence_no ASC",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                plan_event = next(
                    (item for item in reversed(events) if item.get("type") == "plan"),
                    None,
                )
                if plan_event is None or plan_event.get("status") == "corrupt":
                    return {"status": "invalid_plan", "event": None}
                plan_payload = plan_event.get("payload") if isinstance(plan_event.get("payload"), dict) else {}
                plan_payload = plan_payload.get("plan") if isinstance(plan_payload.get("plan"), dict) else plan_payload
                try:
                    plan = DiagnosisPlan.from_dict(plan_payload)
                except (TypeError, ValueError):
                    return {"status": "invalid_plan", "event": None}
                try:
                    persisted_scope = DiagnosisScope.from_dict(json.loads(session["scope_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    return {"status": "invalid_plan", "event": None}
                if (
                    plan.status != "active"
                    or plan.plan_id != plan_id
                    or plan.session_id != session_id
                    or not plan.scope_key
                    or plan.scope_key != persisted_scope.stable_key()
                    or not any(step.action_id == action_id for step in plan.steps)
                ):
                    return {"status": "invalid_plan", "event": None}

                plan_sequence = int(plan_event.get("sequence_no") or 0)
                for prior in reversed(events):
                    if int(prior.get("sequence_no") or 0) <= plan_sequence:
                        continue
                    if prior.get("action_id") != action_id:
                        continue
                    if prior.get("type") in {
                        "tool_start",
                        "evidence",
                        "deny",
                        "need_action",
                        "failed",
                        "cancelled",
                    }:
                        return {"status": "already_claimed", "event": prior}

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                payload = dict(event.payload or {})
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, role_key,
                        status, run_id, hypothesis_id, plan_step_id, action_id,
                        payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        event.round_index,
                        event.event_type,
                        event.role_key or None,
                        event.status,
                        event.run_id or payload.get("run_id") or None,
                        event.hypothesis_id or payload.get("hypothesis_id") or None,
                        event.plan_step_id or payload.get("plan_step_id") or None,
                        event.action_id or payload.get("action_id") or None,
                        json.dumps(payload, ensure_ascii=False),
                        event.created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), session_id),
                )

        event.session_id = session_id
        event.sequence_no = sequence_no
        stored = event.to_dict()
        stored["id"] = event_id
        stored["run_id"] = event.run_id or payload.get("run_id") or ""
        stored["hypothesis_id"] = event.hypothesis_id or payload.get("hypothesis_id") or ""
        stored["plan_step_id"] = event.plan_step_id or payload.get("plan_step_id") or ""
        stored["action_id"] = event.action_id or payload.get("action_id") or ""
        return {"status": "claimed", "event": stored}

    def bind_action_run(
        self,
        session_id: str,
        user_id: int,
        action_id: str,
        event: AgentEvent,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent) or event.event_type != "tool_start":
            raise ValueError("running tool_start event is required")
        run_id = str(event.run_id or (event.payload or {}).get("run_id") or "")
        if not run_id:
            raise ValueError("run_id is required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")
                row = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND action_id = ? AND event_type = 'tool_start'
                       ORDER BY sequence_no DESC LIMIT 1""",
                    (session_id, action_id),
                ).fetchone()
                if not row:
                    raise ValueError("claimed tool_start event is unavailable")
                current = dict(row)
                current_run_id = str(current.get("run_id") or "")
                if current_run_id and current_run_id != run_id:
                    raise ValueError("action is already bound to another run")
                payload, corrupt = self._parse_json_object(
                    current.get("payload_json"),
                    "payload_json",
                )
                if corrupt:
                    raise ValueError("claimed tool_start payload is corrupt")
                payload.update(dict(event.payload or {}))
                payload["run_id"] = run_id
                connection.execute(
                    """UPDATE agent_events
                       SET run_id = ?, status = 'running', payload_json = ?
                       WHERE id = ?""",
                    (run_id, json.dumps(payload, ensure_ascii=False), current["id"]),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), session_id),
                )
                updated = connection.execute(
                    "SELECT * FROM agent_events WHERE id = ?",
                    (current["id"],),
                ).fetchone()
        return self._event_from_row(dict(updated))

    def append_completion_event_once(
        self,
        session_id: str,
        event: AgentEvent,
        user_id: int,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent) or event.event_type not in {"evidence", "failed"}:
            raise ValueError("terminal evidence or failed event is required")
        run_id = str(event.run_id or (event.payload or {}).get("run_id") or "")
        action_id = str(event.action_id or (event.payload or {}).get("action_id") or "")
        if not run_id or not action_id:
            raise ValueError("run_id and action_id are required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")
                existing = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND run_id = ? AND action_id = ?
                         AND event_type IN ('evidence', 'failed')
                       ORDER BY sequence_no DESC LIMIT 1""",
                    (session_id, run_id, action_id),
                ).fetchone()
                if existing:
                    return self._event_from_row(dict(existing))

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                payload = dict(event.payload or {})
                payload["run_id"] = run_id
                payload["action_id"] = action_id
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, role_key,
                        status, run_id, hypothesis_id, plan_step_id, action_id,
                        payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        event.round_index,
                        event.event_type,
                        event.role_key or None,
                        event.status,
                        run_id,
                        event.hypothesis_id or payload.get("hypothesis_id") or None,
                        event.plan_step_id or payload.get("plan_step_id") or None,
                        action_id,
                        json.dumps(payload, ensure_ascii=False),
                        event.created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), session_id),
                )
        event.session_id = session_id
        event.sequence_no = sequence_no
        stored = event.to_dict()
        stored["id"] = event_id
        stored["run_id"] = run_id
        stored["action_id"] = action_id
        return stored

    def list_events(
        self,
        session_id: str,
        user_id: Optional[int] = None,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        sql = """SELECT e.* FROM agent_events e
                 JOIN agent_sessions s ON s.id = e.session_id
                 WHERE e.session_id = ? AND e.sequence_no > ?"""
        params: tuple = (session_id, max(0, int(after_sequence)))
        if user_id is not None:
            sql += " AND s.user_id = ?"
            params += (user_id,)
        sql += " ORDER BY e.sequence_no ASC LIMIT ?"
        params += (max(1, int(limit)),)
        rows = self._db.fetch_all(
            sql,
            params,
        )
        return [self._event_from_row(row) for row in rows]

    def list_recent_events(
        self,
        session_id: str,
        user_id: Optional[int] = None,
        limit: int = 20,
        event_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        sql = """SELECT e.* FROM agent_events e
                 JOIN agent_sessions s ON s.id = e.session_id
                 WHERE e.session_id = ?"""
        params: tuple = (session_id,)
        if user_id is not None:
            sql += " AND s.user_id = ?"
            params += (user_id,)
        if event_type:
            sql += " AND e.event_type = ?"
            params += (event_type,)
        sql += " ORDER BY e.sequence_no DESC LIMIT ?"
        params += (max(1, int(limit)),)
        rows = self._db.fetch_all(sql, params)
        return [self._event_from_row(row) for row in reversed(rows)]

    def _normalize_create_arguments(self, scene, scope, problem):
        if isinstance(scene, (DiagnosisScope, ServiceKey)):
            legacy_scope = scene
            legacy_problem = scope
            legacy_context = problem if isinstance(problem, dict) else {}
            scene = "diagnosis"
            scope = self._coerce_scope(legacy_scope, legacy_context)
            problem = str(legacy_problem or "")
        else:
            scope = self._coerce_scope(scope)
            problem = str(problem or "")
        if not str(scene or "").strip():
            raise ValueError("scene is required")
        return str(scene).strip(), scope, problem

    def _coerce_scope(
        self,
        scope,
        runtime_target: Optional[Dict[str, Any]] = None,
    ) -> DiagnosisScope:
        if isinstance(scope, ServiceKey):
            return scope.to_scope(runtime_target=runtime_target)
        if isinstance(scope, DiagnosisScope):
            if runtime_target:
                data = scope.to_dict()
                data["runtime_target"] = dict(runtime_target)
                return DiagnosisScope.from_dict(data)
            return scope
        if isinstance(scope, dict):
            return DiagnosisScope.from_dict(scope)
        raise ValueError("scope must be a DiagnosisScope")

    def _session_from_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        session = dict(row)
        raw_scope_json = session.pop("scope_json", None)
        scope, scope_corrupt = self._parse_json_object(raw_scope_json, "scope_json")
        session["id"] = session.get("id", "")
        session["session_id"] = session["id"]
        session["scope"] = scope
        session["problem"] = session.get("problem_text") or ""
        session["context"] = self._compatibility_context(scope)
        if scope.get("scope_type") == "service":
            session["service_key"] = {
                "service_name": scope.get("service_name", ""),
                "cluster_name": scope.get("cluster_name", ""),
                "namespace": scope.get("namespace", ""),
            }
        if scope_corrupt:
            session["scope_corrupt"] = True
            session["corruption"] = {"field": "scope", "status": "corrupt"}
        return session

    def _event_from_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        event = dict(row)
        raw_payload_json = event.pop("payload_json", None)
        payload, payload_corrupt = self._parse_json_object(
            raw_payload_json,
            "payload_json",
        )
        if payload_corrupt:
            payload = {"corrupt": True, "status": "corrupt_payload"}
            event["payload_corrupt"] = True
            event["corruption"] = {"field": "payload", "status": "corrupt"}
            event["status"] = "corrupt"
        event["type"] = event.get("event_type", "")
        event["payload"] = payload
        for key in (
            "role_key",
            "run_id",
            "hypothesis_id",
            "plan_step_id",
            "action_id",
        ):
            event[key] = event.get(key) or ""
        return event

    def _parse_json_object(self, raw_value: Any, field_name: str):
        try:
            if not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError(f"{field_name} is empty")
            parsed = json.loads(raw_value)
            if not isinstance(parsed, dict):
                raise ValueError(f"{field_name} must contain a JSON object")
            if field_name == "scope_json":
                DiagnosisScope.from_dict(parsed)
            return parsed, False
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}, True

    def _compatibility_context(self, scope: Dict[str, Any]) -> Dict[str, Any]:
        context = dict(scope.get("runtime_target") or {})
        for key in (
            "scope_type",
            "cluster_name",
            "namespace",
            "service_name",
            "workload_kind",
            "workload_name",
            "pod_name",
            "pod_uid",
            "container_name",
            "node_name",
            "incident_id",
        ):
            value = scope.get(key)
            if value not in (None, ""):
                context.setdefault(key, value)
        return context


_default_store = None
_default_store_lock = threading.Lock()


def get_agent_session_store(database=None) -> AgentSessionStore:
    if database is not None:
        return AgentSessionStore(database=database)
    global _default_store
    if _default_store is None:
        with _default_store_lock:
            if _default_store is None:
                _default_store = AgentSessionStore(database=db)
    return _default_store
