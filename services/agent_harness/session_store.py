import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List

from .contracts import AgentEvent, ServiceKey


class AgentSessionStore:
    def __init__(self):
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._events: Dict[str, List[Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def create_session(
        self,
        user_id: int,
        service_key: ServiceKey,
        problem: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        session_id = uuid.uuid4().hex
        session = {
            "session_id": session_id,
            "user_id": user_id,
            "service_key": service_key.to_dict(),
            "problem": problem,
            "context": dict(context or {}),
            "status": "created",
            "created_at": datetime.now().isoformat(),
        }
        with self._lock:
            self._sessions[session_id] = session
            self._events[session_id] = []
        return dict(session)

    def get_session(self, session_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._sessions.get(session_id, {}))

    def append_event(self, session_id: str, event: AgentEvent) -> None:
        with self._lock:
            if session_id not in self._events:
                self._events[session_id] = []
            event.session_id = session_id
            self._events[session_id].append(event.to_dict())

    def list_events(self, session_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._events.get(session_id, []))


_default_store = AgentSessionStore()


def get_agent_session_store() -> AgentSessionStore:
    return _default_store
