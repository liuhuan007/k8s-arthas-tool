import json
import threading
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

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

    def get_or_create_session(
        self,
        user_id: int,
        scene,
        scope=None,
        problem=None,
        status: str = "active",
        session_id: Optional[str] = None,
    ) -> tuple[Dict[str, Any], bool]:
        scene, scope, problem = self._normalize_create_arguments(scene, scope, problem)
        session_id = session_id or uuid.uuid4().hex
        values = (
            session_id, user_id, scene, scope.scope_type,
            json.dumps(scope.to_dict(), ensure_ascii=False), problem, status,
        )
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM agent_sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if row:
                record = dict(row)
                if (
                    int(record.get("user_id") or 0) != user_id
                    or record.get("scene") != scene
                    or DiagnosisScope.from_dict(json.loads(record["scope_json"])).stable_key()
                    != scope.stable_key()
                ):
                    raise ValueError("session identity conflict")
                return self._session_from_row(record), False
            connection.execute(
                """INSERT INTO agent_sessions
                   (id, user_id, scene, scope_type, scope_json, problem_text, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                values,
            )
            row = connection.execute(
                "SELECT * FROM agent_sessions WHERE id = ?", (session_id,),
            ).fetchone()
        return self._session_from_row(dict(row)), True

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
        *,
        event_id: Optional[str] = None,
        before_insert: Optional[Callable] = None,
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

                # Check journal-dependent invariants under the same write transaction.
                if before_insert is not None:
                    before_insert(connection)

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = event_id or uuid.uuid4().hex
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
        event_payload = dict(event.payload or {})
        try:
            event_attempt = int(event_payload.get("attempt") or 1)
        except (TypeError, ValueError):
            raise ValueError("action attempt must be a positive integer")
        if event_attempt < 1:
            raise ValueError("action attempt must be a positive integer")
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
                current_attempt = self._current_action_attempt(
                    events,
                    action_id,
                    plan_sequence,
                )
                if event_attempt != current_attempt:
                    return {"status": "invalid_attempt", "event": None}
                for prior in reversed(events):
                    if int(prior.get("sequence_no") or 0) <= plan_sequence:
                        continue
                    if prior.get("action_id") != action_id:
                        continue
                    if self._action_event_attempt(
                        events,
                        prior,
                        action_id,
                        plan_sequence,
                    ) != event_attempt:
                        continue
                    prior_type = prior.get("type")
                    if prior_type in {
                        "tool_start",
                        "evidence",
                        "deny",
                        "need_action",
                        "failed",
                        "cancelled",
                    }:
                        return {"status": "already_claimed", "event": prior}
                    if prior_type == "need_confirmation" and event.event_type == "need_confirmation":
                        reason_code = str(event_payload.get("reason_code") or "")
                        if reason_code not in {"confirmation_expired", "confirmation_mismatch"}:
                            return {"status": "already_claimed", "event": prior}

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                payload = event_payload
                payload["attempt"] = event_attempt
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

    def acknowledge_action_reconciliation(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        action_id: str,
    ) -> Dict[str, Any]:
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
                    persisted_scope = DiagnosisScope.from_dict(json.loads(session["scope_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    return {"status": "invalid_plan", "event": None}
                if (
                    plan.status != "active"
                    or plan.plan_id != plan_id
                    or plan.session_id != session_id
                    or plan.scope_key != persisted_scope.stable_key()
                    or not any(step.action_id == action_id for step in plan.steps)
                ):
                    return {"status": "invalid_plan", "event": None}
                plan_sequence = int(plan_event.get("sequence_no") or 0)
                current_attempt = self._current_action_attempt(events, action_id, plan_sequence)
                reconciliation = next(
                    (
                        item
                        for item in reversed(events)
                        if int(item.get("sequence_no") or 0) > plan_sequence
                        and item.get("action_id") == action_id
                        and item.get("type") == "need_action"
                        and self._action_event_attempt(events, item, action_id, plan_sequence)
                        == current_attempt
                        and (item.get("payload") or {}).get("reason_code")
                        == "action_claim_reconciliation_required"
                    ),
                    None,
                )
                if reconciliation is None:
                    return {"status": "not_required", "event": None}
                existing = next(
                    (
                        item
                        for item in reversed(events)
                        if int(item.get("sequence_no") or 0)
                        > int(reconciliation.get("sequence_no") or 0)
                        and item.get("action_id") == action_id
                        and item.get("type") == "action_reconciliation_confirmed"
                        and int((item.get("payload") or {}).get("attempt") or 0)
                        == current_attempt
                    ),
                    None,
                )
                if existing is not None:
                    return {"status": "existing", "event": existing}
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                created_at = datetime.now().isoformat()
                payload = {
                    "plan_id": plan_id,
                    "action_id": action_id,
                    "attempt": current_attempt,
                    "outcome": "not_started",
                    "reconciliation_sequence_no": int(
                        reconciliation.get("sequence_no") or 0
                    ),
                }
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, status,
                        action_id, payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        0,
                        "action_reconciliation_confirmed",
                        "completed",
                        action_id,
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        return {
            "status": "confirmed",
            "event": {
                "id": event_id,
                "type": "action_reconciliation_confirmed",
                "event_type": "action_reconciliation_confirmed",
                "session_id": session_id,
                "sequence_no": sequence_no,
                "status": "completed",
                "action_id": action_id,
                "created_at": created_at,
                "payload": payload,
            },
        }

    def claim_action_retry(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        action_id: str,
        *,
        expected_sequence: Optional[int] = None,
        collection_decision: Optional[dict] = None,
    ) -> Dict[str, Any]:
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
                    persisted_scope = DiagnosisScope.from_dict(json.loads(session["scope_json"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    return {"status": "invalid_plan", "event": None}
                if (
                    plan.status != "active"
                    or plan.plan_id != plan_id
                    or plan.session_id != session_id
                    or plan.scope_key != persisted_scope.stable_key()
                    or not any(step.action_id == action_id for step in plan.steps)
                ):
                    return {"status": "invalid_plan", "event": None}
                plan_sequence = int(plan_event.get("sequence_no") or 0)
                current_attempt = self._current_action_attempt(events, action_id, plan_sequence)
                latest_retry = next(
                    (
                        item
                        for item in reversed(events)
                        if int(item.get("sequence_no") or 0) > plan_sequence
                        and item.get("action_id") == action_id
                        and item.get("type") == "action_retry"
                        and int((item.get("payload") or {}).get("attempt") or 0) == current_attempt
                    ),
                    None,
                )
                latest_action = next(
                    (
                        item
                        for item in reversed(events)
                        if int(item.get("sequence_no") or 0) > plan_sequence
                        and item.get("action_id") == action_id
                        and item.get("type") not in {
                            "confirmation",
                            "action_retry",
                            "action_reconciliation_confirmed",
                        }
                        and self._action_event_attempt(
                            events,
                            item,
                            action_id,
                            plan_sequence,
                        ) == current_attempt
                    ),
                    None,
                )
                if expected_sequence is not None and (
                    not latest_action or latest_action.get("sequence_no") != expected_sequence
                ):
                    return {"status": "superseded", "event": None}
                if latest_retry is not None and (
                    latest_action is None
                    or int(latest_action.get("sequence_no") or 0)
                    < int(latest_retry.get("sequence_no") or 0)
                ):
                    return {"status": "already_claimed", "event": latest_retry}
                if latest_action is None or not self._is_retryable_action_failure(latest_action):
                    return {"status": "not_retryable", "event": latest_action}
                latest_payload = latest_action.get("payload") if isinstance(latest_action.get("payload"), dict) else {}
                if (
                    latest_action.get("type") == "need_action"
                    and latest_payload.get("reason_code")
                    == "action_claim_reconciliation_required"
                ):
                    reconciliation_confirmation = next(
                        (
                            item
                            for item in reversed(events)
                            if int(item.get("sequence_no") or 0)
                            > int(latest_action.get("sequence_no") or 0)
                            and item.get("action_id") == action_id
                            and item.get("type") == "action_reconciliation_confirmed"
                            and int((item.get("payload") or {}).get("attempt") or 0)
                            == current_attempt
                            and (item.get("payload") or {}).get("outcome") == "not_started"
                        ),
                        None,
                    )
                    if reconciliation_confirmation is None:
                        return {
                            "status": "reconciliation_required",
                            "event": latest_action,
                        }

                next_attempt = current_attempt + 1
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                payload = {
                    "plan_id": plan_id,
                    "action_id": action_id,
                    "attempt": next_attempt,
                    "retry_of_sequence_no": int(latest_action.get("sequence_no") or 0),
                    "retry_of_run_id": str(latest_action.get("run_id") or ""),
                    "reason_code": "explicit_retry_requested",
                    **({"collection_decision": collection_decision} if collection_decision else {}),
                }
                created_at = datetime.now().isoformat()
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
                        0,
                        "action_retry",
                        latest_action.get("role_key") or None,
                        "pending",
                        None,
                        latest_action.get("hypothesis_id") or None,
                        latest_action.get("plan_step_id") or None,
                        action_id,
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        return {
            "status": "claimed",
            "event": {
                "id": event_id,
                "type": "action_retry",
                "event_type": "action_retry",
                "session_id": session_id,
                "sequence_no": sequence_no,
                "round_index": 0,
                "status": "pending",
                "role_key": latest_action.get("role_key") or "",
                "run_id": "",
                "hypothesis_id": latest_action.get("hypothesis_id") or "",
                "plan_step_id": latest_action.get("plan_step_id") or "",
                "action_id": action_id,
                "created_at": created_at,
                "payload": payload,
            },
        }

    def mark_action_reconciliation_required(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        action_id: str,
        claim_sequence_no: int,
        attempt: int,
        stale_after_seconds: int = 120,
    ) -> Dict[str, Any]:
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id, status FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session or str(session["status"] or "active").lower() == "closed":
                    return {"status": "invalid", "event": None}
                rows = connection.execute(
                    "SELECT * FROM agent_events WHERE session_id = ? ORDER BY sequence_no ASC",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                plan_event = next((item for item in reversed(events) if item.get("type") == "plan"), None)
                if plan_event is None:
                    return {"status": "invalid_plan", "event": None}
                plan_payload = plan_event.get("payload") if isinstance(plan_event.get("payload"), dict) else {}
                plan_payload = plan_payload.get("plan") if isinstance(plan_payload.get("plan"), dict) else plan_payload
                try:
                    plan = DiagnosisPlan.from_dict(plan_payload)
                except (TypeError, ValueError):
                    return {"status": "invalid_plan", "event": None}
                if plan.plan_id != plan_id or plan.status != "active":
                    return {"status": "invalid_plan", "event": None}
                plan_sequence = int(plan_event.get("sequence_no") or 0)
                latest = next(
                    (
                        item
                        for item in reversed(events)
                        if int(item.get("sequence_no") or 0) > plan_sequence
                        and item.get("action_id") == action_id
                        and item.get("type") != "confirmation"
                        and self._action_event_attempt(events, item, action_id, plan_sequence) == int(attempt)
                    ),
                    None,
                )
                if latest is not None and latest.get("type") == "need_action":
                    payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
                    if payload.get("reason_code") == "action_claim_reconciliation_required":
                        return {"status": "existing", "event": latest}
                if (
                    latest is None
                    or latest.get("type") != "tool_start"
                    or int(latest.get("sequence_no") or 0) != int(claim_sequence_no)
                    or str(latest.get("run_id") or "")
                ):
                    return {"status": "not_stale_claim", "event": latest}
                try:
                    created = datetime.fromisoformat(str(latest.get("created_at") or ""))
                    now = datetime.now(created.tzinfo) if created.tzinfo else datetime.now()
                    stale = (now - created).total_seconds() >= max(1, int(stale_after_seconds))
                except (TypeError, ValueError):
                    stale = False
                if not stale:
                    return {"status": "in_progress", "event": latest}

                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                created_at = datetime.now().isoformat()
                payload = {
                    "plan_id": plan_id,
                    "action_id": action_id,
                    "attempt": int(attempt),
                    "claim_sequence_no": int(claim_sequence_no),
                    "reason_code": "action_claim_reconciliation_required",
                    "reason": "Task Center submission may have occurred before run_id binding; reconcile manually before retrying",
                    "action_required": {"type": "reconcile_task_center_run"},
                }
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
                        0,
                        "need_action",
                        latest.get("role_key") or None,
                        "completed",
                        None,
                        latest.get("hypothesis_id") or None,
                        latest.get("plan_step_id") or None,
                        action_id,
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        stored = AgentEvent(
            "need_action",
            payload,
            session_id=session_id,
            status="completed",
            role_key=latest.get("role_key") or "",
            hypothesis_id=latest.get("hypothesis_id") or "",
            plan_step_id=latest.get("plan_step_id") or "",
            action_id=action_id,
            sequence_no=sequence_no,
            created_at=created_at,
        ).to_dict()
        stored["id"] = event_id
        return {"status": "marked", "event": stored}

    def claim_plan_generation(
        self,
        session_id: str,
        user_id: int,
        event: AgentEvent,
        stale_after_seconds: int = 120,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent) or event.event_type != "plan_start":
            raise ValueError("plan_start event is required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id, status FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session or str(session["status"] or "active").lower() == "closed":
                    return {"status": "invalid", "event": None}
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type IN ('plan', 'plan_start', 'plan_failed')
                       ORDER BY sequence_no ASC""",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                existing_plan = next(
                    (item for item in reversed(events) if item.get("type") == "plan"),
                    None,
                )
                replan_key = str((event.payload or {}).get("replan_key") or "")
                if existing_plan is not None:
                    payload = existing_plan.get("payload") or {}
                    plan_data = payload.get("plan") if isinstance(payload, dict) else None
                    metadata = plan_data.get("metadata") if isinstance(plan_data, dict) else None
                    if (
                        replan_key
                        and isinstance(metadata, dict)
                        and metadata.get("replan_key") == replan_key
                    ):
                        return {"status": "existing_plan", "event": existing_plan}
                    if not replan_key:
                        return {"status": "existing_plan", "event": existing_plan}
                latest_start = next(
                    (item for item in reversed(events) if item.get("type") == "plan_start"),
                    None,
                )
                latest_failed = next(
                    (item for item in reversed(events) if item.get("type") == "plan_failed"),
                    None,
                )
                stale_start = None
                if latest_start is not None and (
                    latest_failed is None
                    or int(latest_failed.get("sequence_no") or 0)
                    < int(latest_start.get("sequence_no") or 0)
                ):
                    try:
                        created = datetime.fromisoformat(str(latest_start.get("created_at") or ""))
                        stale = (datetime.now() - created).total_seconds() >= max(1, int(stale_after_seconds))
                    except (TypeError, ValueError):
                        stale = False
                    if not stale:
                        return {"status": "in_progress", "event": latest_start}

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
                        None,
                        event.status,
                        None,
                        None,
                        None,
                        None,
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
        return {"status": "claimed", "event": stored}

    def bind_recovery_verification(
        self,
        session_id: str,
        user_id: int,
        *,
        remediation_action_id: str,
        verification_action_id: str,
        remediation_run_id: str,
        verification_run_id: str,
    ) -> Dict[str, Any]:
        """Atomically and idempotently cross-link authoritative recovery runs."""
        if not remediation_run_id or not verification_run_id:
            raise ValueError("recovery run ids are required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                owner = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not owner:
                    raise PermissionError("session not found or not owned by user")
                rows = connection.execute(
                    "SELECT * FROM agent_events WHERE session_id = ? ORDER BY sequence_no ASC",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                remediation = next(
                    (item for item in reversed(events)
                     if item.get("action_id") == remediation_action_id
                     and item.get("type") == "evidence"
                     and str(item.get("run_id") or "") == remediation_run_id),
                    None,
                )
                verification = next(
                    (item for item in reversed(events)
                     if item.get("action_id") == verification_action_id
                     and item.get("type") == "evidence"
                     and str(item.get("run_id") or "") == verification_run_id),
                    None,
                )
                if remediation is None or verification is None:
                    raise ValueError("recovery evidence events are missing")
                remediation_payload = remediation.get("payload") or {}
                verification_payload = verification.get("payload") or {}
                if not remediation_payload.get("plan_id") or (
                    remediation_payload.get("plan_id") != verification_payload.get("plan_id")
                ):
                    raise ValueError("recovery actions do not share a plan")
                updates = (
                    (remediation, "verification_run_id", verification_run_id),
                    (verification, "remediation_run_id", remediation_run_id),
                )
                changed_at = datetime.now().isoformat()
                for event, key, value in updates:
                    event_id = str(event.get("id") or "")
                    payload = dict(event.get("payload") or {})
                    previous = str(payload.get(key) or "")
                    if previous and previous != value:
                        raise ValueError("recovery run link conflicts with persisted history")
                    if previous == value:
                        continue
                    payload[key] = value
                    connection.execute(
                        "UPDATE agent_events SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, ensure_ascii=False), event_id),
                    )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (changed_at, session_id),
                )
        return {
            "remediation_run_id": remediation_run_id,
            "verification_run_id": verification_run_id,
        }

    def claim_report_generation(
        self,
        session_id: str,
        user_id: int,
        stale_after_seconds: int = 300,
    ) -> Dict[str, Any]:
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id, status FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session or str(session["status"] or "active").lower() == "closed":
                    return {"status": "invalid", "event": None}
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type IN
                           ('report_generation_start', 'report_generation_failed')
                       ORDER BY sequence_no ASC""",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                latest_start = next(
                    (item for item in reversed(events) if item.get("type") == "report_generation_start"),
                    None,
                )
                latest_failure = next(
                    (item for item in reversed(events) if item.get("type") == "report_generation_failed"),
                    None,
                )
                stale_start = None
                if latest_start is not None and (
                    latest_failure is None
                    or int(latest_failure.get("sequence_no") or 0)
                    < int(latest_start.get("sequence_no") or 0)
                ):
                    try:
                        created = datetime.fromisoformat(str(latest_start.get("created_at") or ""))
                        stale = (datetime.now() - created).total_seconds() >= max(
                            1,
                            int(stale_after_seconds),
                        )
                    except (TypeError, ValueError):
                        stale = False
                    if not stale:
                        return {"status": "in_progress", "event": latest_start}
                    stale_start = latest_start
                attempt = 1 + sum(
                    1 for item in events if item.get("type") == "report_generation_start"
                )
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                if stale_start is not None:
                    failure_id = uuid.uuid4().hex
                    failure_created_at = datetime.now().isoformat()
                    failure_payload = {
                        "start_sequence_no": int(stale_start.get("sequence_no") or 0),
                        "reason_code": "report_generation_claim_stale",
                    }
                    connection.execute(
                        """INSERT INTO agent_events
                           (id, session_id, sequence_no, round_index, event_type, status,
                            payload_json, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            failure_id,
                            session_id,
                            sequence_no,
                            0,
                            "report_generation_failed",
                            "failed",
                            json.dumps(failure_payload, ensure_ascii=False),
                            failure_created_at,
                        ),
                    )
                    sequence_no += 1
                event_id = uuid.uuid4().hex
                created_at = datetime.now().isoformat()
                payload = {"attempt": attempt}
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, status,
                        payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        0,
                        "report_generation_start",
                        "running",
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        return {
            "status": "claimed",
            "event": {
                "id": event_id,
                "type": "report_generation_start",
                "event_type": "report_generation_start",
                "session_id": session_id,
                "sequence_no": sequence_no,
                "status": "running",
                "created_at": created_at,
                "payload": payload,
            },
        }

    def append_report_generation_failure_once(
        self,
        session_id: str,
        user_id: int,
        start_sequence_no: int,
        reason_code: str,
    ) -> Dict[str, Any]:
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type IN
                           ('report_generation_start', 'report_generation_failed')
                       ORDER BY sequence_no ASC""",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                start = next(
                    (
                        item
                        for item in events
                        if item.get("type") == "report_generation_start"
                        and int(item.get("sequence_no") or 0) == int(start_sequence_no)
                    ),
                    None,
                )
                if start is None:
                    raise ValueError("report generation start event is unavailable")
                existing = next(
                    (
                        item
                        for item in reversed(events)
                        if item.get("type") == "report_generation_failed"
                        and int((item.get("payload") or {}).get("start_sequence_no") or 0)
                        == int(start_sequence_no)
                    ),
                    None,
                )
                if existing is not None:
                    return existing
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                created_at = datetime.now().isoformat()
                payload = {
                    "start_sequence_no": int(start_sequence_no),
                    "reason_code": str(reason_code or "report_generation_failed"),
                }
                connection.execute(
                    """INSERT INTO agent_events
                       (id, session_id, sequence_no, round_index, event_type, status,
                        payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        session_id,
                        sequence_no,
                        0,
                        "report_generation_failed",
                        "failed",
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        return {
            "id": event_id,
            "type": "report_generation_failed",
            "event_type": "report_generation_failed",
            "session_id": session_id,
            "sequence_no": sequence_no,
            "status": "failed",
            "created_at": created_at,
            "payload": payload,
        }

    def claim_memory_candidate(
        self,
        session_id: str,
        user_id: int,
        report_id: str,
        stale_after_seconds: int = 120,
    ) -> Dict[str, Any]:
        report_key = str(report_id or "")
        if not report_key:
            raise ValueError("report_id is required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id, status FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session or str(session["status"] or "active").lower() == "closed":
                    return {"status": "invalid", "event": None}
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type IN
                           ('memory_candidate', 'memory_candidate_start', 'memory_candidate_failed')
                       ORDER BY sequence_no ASC""",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]

                def belongs(item):
                    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                    return str(payload.get("report_id") or "") == report_key

                existing = next(
                    (item for item in reversed(events) if item.get("type") == "memory_candidate" and belongs(item)),
                    None,
                )
                if existing is not None:
                    return {"status": "existing", "event": existing}
                latest_start = next(
                    (item for item in reversed(events) if item.get("type") == "memory_candidate_start" and belongs(item)),
                    None,
                )
                latest_failed = next(
                    (item for item in reversed(events) if item.get("type") == "memory_candidate_failed" and belongs(item)),
                    None,
                )
                if latest_start is not None and (
                    latest_failed is None
                    or int(latest_failed.get("sequence_no") or 0)
                    < int(latest_start.get("sequence_no") or 0)
                ):
                    try:
                        created = datetime.fromisoformat(str(latest_start.get("created_at") or ""))
                        stale = (datetime.now() - created).total_seconds() >= max(1, int(stale_after_seconds))
                    except (TypeError, ValueError):
                        stale = False
                    if not stale:
                        return {"status": "in_progress", "event": latest_start}
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                attempt = 1 + max(
                    (
                        int((item.get("payload") or {}).get("attempt") or 0)
                        for item in events
                        if item.get("type") == "memory_candidate_start" and belongs(item)
                    ),
                    default=0,
                )
                event = AgentEvent(
                    "memory_candidate_start",
                    {"report_id": report_key, "attempt": attempt},
                    status="running",
                )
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
                        0,
                        event.event_type,
                        None,
                        event.status,
                        None,
                        None,
                        None,
                        None,
                        json.dumps(event.payload, ensure_ascii=False),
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
        return {"status": "claimed", "event": stored}

    def append_memory_candidate_failure_once(
        self,
        session_id: str,
        user_id: int,
        report_id: str,
        start_sequence_no: int,
        reason_code: str,
    ) -> Dict[str, Any]:
        report_key = str(report_id or "")
        if not report_key or int(start_sequence_no) < 1:
            raise ValueError("report_id and start_sequence_no are required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type IN
                           ('memory_candidate_start', 'memory_candidate_failed')
                       ORDER BY sequence_no ASC""",
                    (session_id,),
                ).fetchall()
                events = [self._event_from_row(dict(row)) for row in rows]
                start = next(
                    (
                        item
                        for item in events
                        if item.get("type") == "memory_candidate_start"
                        and int(item.get("sequence_no") or 0) == int(start_sequence_no)
                        and str((item.get("payload") or {}).get("report_id") or "") == report_key
                    ),
                    None,
                )
                if start is None:
                    raise ValueError("memory candidate start event is unavailable")
                existing = next(
                    (
                        item
                        for item in reversed(events)
                        if item.get("type") == "memory_candidate_failed"
                        and str((item.get("payload") or {}).get("report_id") or "") == report_key
                        and int((item.get("payload") or {}).get("start_sequence_no") or 0)
                        == int(start_sequence_no)
                    ),
                    None,
                )
                if existing is not None:
                    return existing
                sequence_no = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                event_id = uuid.uuid4().hex
                created_at = datetime.now().isoformat()
                start_payload = start.get("payload") if isinstance(start.get("payload"), dict) else {}
                payload = {
                    "report_id": report_key,
                    "attempt": int(start_payload.get("attempt") or 1),
                    "start_sequence_no": int(start_sequence_no),
                    "reason_code": str(reason_code or "memory_candidate_failed"),
                }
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
                        0,
                        "memory_candidate_failed",
                        None,
                        "failed",
                        None,
                        None,
                        None,
                        None,
                        json.dumps(payload, ensure_ascii=False),
                        created_at,
                    ),
                )
                connection.execute(
                    "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                    (created_at, session_id),
                )
        stored = AgentEvent(
            "memory_candidate_failed",
            payload,
            session_id=session_id,
            status="failed",
            sequence_no=sequence_no,
            created_at=created_at,
        ).to_dict()
        stored["id"] = event_id
        return stored

    def append_memory_candidate_event_once(
        self,
        session_id: str,
        user_id: int,
        report_id: str,
        event: AgentEvent,
    ) -> Dict[str, Any]:
        if not isinstance(event, AgentEvent) or event.event_type != "memory_candidate":
            raise ValueError("memory_candidate event is required")
        report_key = str(report_id or "")
        if not report_key:
            raise ValueError("report_id is required")
        with self._sequence_lock:
            with self._db.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                session = connection.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
                if not session:
                    raise ValueError("session not found or not owned by user")
                rows = connection.execute(
                    """SELECT * FROM agent_events
                       WHERE session_id = ? AND event_type = 'memory_candidate'
                       ORDER BY sequence_no DESC""",
                    (session_id,),
                ).fetchall()
                for row in rows:
                    stored = self._event_from_row(dict(row))
                    payload = stored.get("payload") if isinstance(stored.get("payload"), dict) else {}
                    if str(payload.get("report_id") or "") == report_key:
                        return stored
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
                        None,
                        event.status,
                        None,
                        None,
                        None,
                        None,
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
        return stored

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

    def list_current_plan_events(
        self,
        session_id: str,
        user_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        sql = """SELECT e.* FROM agent_events e
                 JOIN agent_sessions s ON s.id = e.session_id
                 WHERE e.session_id = ?
                   AND e.sequence_no >= COALESCE(
                       (SELECT MAX(p.sequence_no) FROM agent_events p
                        WHERE p.session_id = e.session_id AND p.event_type = 'plan'),
                       9223372036854775807
                   )"""
        params: tuple = (session_id,)
        if user_id is not None:
            sql += " AND s.user_id = ?"
            params += (user_id,)
        sql += " ORDER BY e.sequence_no ASC"
        return [self._event_from_row(row) for row in self._db.fetch_all(sql, params)]

    def get_last_event_sequence(
        self,
        session_id: str,
        user_id: Optional[int] = None,
    ) -> int:
        sql = """SELECT COALESCE(MAX(e.sequence_no), 0) AS sequence_no
                 FROM agent_events e
                 JOIN agent_sessions s ON s.id = e.session_id
                 WHERE e.session_id = ?"""
        params: tuple = (session_id,)
        if user_id is not None:
            sql += " AND s.user_id = ?"
            params += (user_id,)
        row = self._db.fetch_one(sql, params)
        return int((row or {}).get("sequence_no") or 0)

    @staticmethod
    def _current_action_attempt(
        events: List[Dict[str, Any]],
        action_id: str,
        plan_sequence: int,
    ) -> int:
        attempt = 1
        for item in events:
            if int(item.get("sequence_no") or 0) <= int(plan_sequence):
                continue
            if item.get("action_id") != action_id or item.get("type") != "action_retry":
                continue
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            try:
                attempt = max(attempt, int(payload.get("attempt") or 1))
            except (TypeError, ValueError):
                continue
        return attempt

    @classmethod
    def _action_event_attempt(
        cls,
        events: List[Dict[str, Any]],
        event: Dict[str, Any],
        action_id: str,
        plan_sequence: int,
    ) -> int:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        try:
            explicit = int(payload.get("attempt") or 0)
        except (TypeError, ValueError):
            explicit = 0
        if explicit > 0:
            return explicit
        attempt = 1
        event_sequence = int(event.get("sequence_no") or 0)
        for item in events:
            sequence_no = int(item.get("sequence_no") or 0)
            if sequence_no <= int(plan_sequence) or sequence_no > event_sequence:
                continue
            if item.get("action_id") != action_id or item.get("type") != "action_retry":
                continue
            retry_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            try:
                attempt = max(attempt, int(retry_payload.get("attempt") or 1))
            except (TypeError, ValueError):
                continue
        return attempt

    @staticmethod
    def _is_retryable_action_failure(event: Dict[str, Any]) -> bool:
        if event.get("type") == "failed":
            return True
        if event.get("type") == "need_action":
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            return payload.get("reason_code") == "action_claim_reconciliation_required"
        if event.get("type") != "evidence":
            return False
        failed = {"failed", "cancelled", "corrupt", "error"}
        if str(event.get("status") or "").lower() in failed:
            return True
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if str(payload.get("status") or "").lower() in failed:
            return True
        items = payload.get("evidence_items")
        return isinstance(items, list) and any(
            isinstance(item, dict) and str(item.get("status") or "").lower() in failed
            for item in items
        )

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
