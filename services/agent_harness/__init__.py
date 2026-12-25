"""Ontology-first Agent Harness primitives."""

from .contracts import (
    AgentEvent,
    CorrelationResult,
    CorrelationStatement,
    ContextBundle,
    DiagnosisScope,
    DiagnosisIntent,
    DiagnosisPlan,
    DiagnosisReport,
    DiagnosisStep,
    Evidence,
    Hypothesis,
    MemoryCandidate,
    ProblemStatement,
    ServiceKey,
    Symptom,
    PlanStep,
    event_to_sse_payload,
)
from .capability_registry import (
    CapabilityOption,
    CapabilityRegistry,
    get_default_capability_registry,
)
from .diagnostic_reporter import DeterministicDiagnosisReporter
from .problem_analyzer import ProblemAnalyzer
from .safety_gate import (
    AgentEventConfirmationStore,
    InMemoryConfirmationStore,
    SafetyDecision,
    SafetyGate,
    build_canonical_task_draft,
    get_default_confirmation_store,
    get_default_safety_gate,
)
from .scope_resolver import ScopeResolver
from .session_store import AgentSessionStore, get_agent_session_store
from .task_center_bridge import AgentTaskCenterBridge
from .evidence_collector import EvidenceCollector
from .evidence_adapter_registry import EvidenceAdapterRegistry
from .correlation_analyzer import CorrelationAnalyzer
from .report_context import ReportContext, ReportContextError, ReportContextLoader, ReportContextNotFound
from .report_writer import (
    ReportConflictError,
    ReportDataCorruptError,
    ReportError,
    ReportGenerationError,
    ReportNotFoundError,
    ReportWriter,
)
from .case_promoter import CasePromotionError, CasePromoter
from .memory_candidate_extractor import MemoryCandidateError, MemoryCandidateExtractor
from .diagnosis_run_orchestrator import DiagnosisRunOrchestrator, DiagnosisRunState

__all__ = [
    "AgentEvent",
    "ActionExecutor",
    "AgentSessionStore",
    "AgentTaskCenterBridge",
    "CorrelationAnalyzer",
    "CasePromotionError",
    "CasePromoter",
    "CorrelationResult",
    "CorrelationStatement",
    "CapabilityOption",
    "CapabilityRegistry",
    "ContextAssembler",
    "ContextBundle",
    "DiagnosisScope",
    "DiagnosisIntent",
    "DiagnosisPlan",
    "DiagnosisReport",
    "DiagnosisRunOrchestrator",
    "DiagnosisRunState",
    "DiagnosisPlanningResult",
    "DiagnosisPlanningService",
    "DiagnosisStep",
    "DiagnosisPlanner",
    "DeterministicDiagnosisReporter",
    "Evidence",
    "EvidenceCollector",
    "EvidenceAdapterRegistry",
    "AgentCoordinator",
    "DiagnosisRoleResult",
    "AgentDelegationTask",
    "AgentEventConfirmationStore",
    "Hypothesis",
    "InMemoryConfirmationStore",
    "MemoryCandidate",
    "MemoryCandidateError",
    "MemoryCandidateExtractor",
    "OntologyGraphBuilder",
    "ProblemStatement",
    "ProblemAnalyzer",
    "ReportContext",
    "ReportContextError",
    "ReportContextLoader",
    "ReportContextNotFound",
    "ReportConflictError",
    "ReportDataCorruptError",
    "ReportError",
    "ReportGenerationError",
    "ReportNotFoundError",
    "ReportWriter",
    "PlanStep",
    "ServiceKey",
    "ScopeResolver",
    "SafetyDecision",
    "SafetyGate",
    "Symptom",
    "event_to_sse_payload",
    "build_canonical_task_draft",
    "get_default_capability_registry",
    "get_default_confirmation_store",
    "get_default_safety_gate",
    "get_agent_session_store",
]


def __getattr__(name):
    if name == "ActionExecutor":
        from .action_executor import ActionExecutor
        return ActionExecutor
    if name == "ContextAssembler":
        from .context_assembler import ContextAssembler
        return ContextAssembler
    if name == "DiagnosisPlanner":
        from .diagnosis_planner import DiagnosisPlanner
        return DiagnosisPlanner
    if name == "OntologyGraphBuilder":
        from .ontology_graph import OntologyGraphBuilder
        return OntologyGraphBuilder
    if name == "AgentCoordinator":
        from .agent_coordinator import AgentCoordinator
        return AgentCoordinator
    if name in {"DiagnosisRoleResult", "AgentDelegationTask"}:
        from backend.agent.diagnosis_role_contracts import AgentDelegationTask, DiagnosisRoleResult
        return {
            "DiagnosisRoleResult": DiagnosisRoleResult,
            "AgentDelegationTask": AgentDelegationTask,
        }[name]
    if name in {"DiagnosisPlanningResult", "DiagnosisPlanningService"}:
        from .diagnosis_planning_service import DiagnosisPlanningResult, DiagnosisPlanningService
        return {
            "DiagnosisPlanningResult": DiagnosisPlanningResult,
            "DiagnosisPlanningService": DiagnosisPlanningService,
        }[name]
    raise AttributeError(name)
