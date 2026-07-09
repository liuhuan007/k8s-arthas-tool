import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List


@dataclass(frozen=True)
class ServiceKey:
    service_name: str
    cluster_name: str = ""
    namespace: str = ""

    @property
    def stable_id(self) -> str:
        return f"{self.cluster_name}/{self.namespace}/{self.service_name}".strip("/")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ProblemStatement:
    raw_text: str
    service_key: ServiceKey
    connection_id: str = ""
    preferred_pod_name: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["service_key"] = self.service_key.to_dict()
        return data


@dataclass
class Symptom:
    type: str
    confidence: int
    signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisIntent:
    type: str
    confidence: int = 80

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Hypothesis:
    hypothesis_id: str
    title: str
    confidence: int
    required_evidence: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisStep:
    step_id: str
    hypothesis_id: str
    capability_type: str
    capability_name: str
    risk_level: str
    requires_confirmation: bool
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisPlan:
    plan_id: str
    steps: List[DiagnosisStep]

    def to_dict(self) -> Dict[str, Any]:
        return {"plan_id": self.plan_id, "steps": [step.to_dict() for step in self.steps]}


@dataclass
class Evidence:
    source: str
    content: str
    run_id: str = ""
    step_id: str = ""
    hypothesis_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisReport:
    summary: str
    root_cause: str = ""
    confidence: int = 0
    evidence: List[Evidence] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["evidence"] = [item.to_dict() for item in self.evidence]
        return data


@dataclass
class MemoryCandidate:
    memory_type: str
    title: str
    content: str
    confidence: int
    evidence_run_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentEvent:
    event_type: str
    payload: Dict[str, Any]
    session_id: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.event_type,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "payload": self.payload,
        }


def event_to_sse_payload(event: AgentEvent) -> str:
    return "data: " + json.dumps(event.to_dict(), ensure_ascii=False) + "\n\n"
