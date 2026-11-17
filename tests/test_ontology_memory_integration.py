import json
from copy import deepcopy
from datetime import datetime

import pytest

from services.agent_harness.context_assembler import ContextAssembler
from services.agent_harness.contracts import ContextBundle, DiagnosisScope
from services.agent_harness.ontology_classifier import OntologyClassifier
from services.agent_harness.problem_analyzer import ProblemAnalyzer


CPU_REQUIRED_EVIDENCE = [
    "jvm_overview",
    "top_cpu_threads",
    "thread_stacks",
    "gc_summary",
    "cpu_profile",
]


def _service_scope(service_name="order-service"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service_name,
        runtime_target={"status": "unresolved"},
    )


class _ScopeResolver:
    def __init__(self, runtime_target=None):
        self.runtime_target = runtime_target or {
            "status": "resolved",
            "pod_name": "order-service-7f8d9",
        }

    def resolve(self, scope, user_id):
        resolved = DiagnosisScope.from_dict(scope.to_dict())
        resolved.runtime_target = deepcopy(self.runtime_target)
        return resolved


class _SessionStore:
    def __init__(self, session, events):
        self.session = deepcopy(session)
        self.events = deepcopy(events)

    def get_session(self, session_id, user_id=None):
        if session_id != self.session["id"] or user_id != self.session["user_id"]:
            return {}
        return deepcopy(self.session)

    def list_recent_events(self, session_id, user_id=None, limit=20, event_type=None):
        if session_id != self.session["id"] or user_id != self.session["user_id"]:
            return []
        events = self.events[-limit:]
        if event_type:
            events = [event for event in events if event.get("type") == event_type]
        return deepcopy(events)


class _CaseDatabase:
    def __init__(self, rows, user_id, scope_key):
        self.rows = deepcopy(rows)
        self.user_id = user_id
        self.scope_key = scope_key

    def fetch_all(self, sql, params=()):
        normalized_sql = " ".join(str(sql).lower().split())
        if "diagnosis_cases" not in normalized_sql:
            return []

        rows = deepcopy(self.rows)
        if "created_by" in normalized_sql and self.user_id in params:
            rows = [row for row in rows if row.get("created_by") == self.user_id]
        if "scope_key" in normalized_sql and self.scope_key in params:
            rows = [
                row
                for row in rows
                if row.get("scope_key") == self.scope_key
                or (
                    "or applicability" in normalized_sql
                    and row.get("applicability") == "generalized"
                )
            ]
        if "status" in normalized_sql and (
            "published" in params or "'published'" in normalized_sql
        ):
            rows = [row for row in rows if row.get("status") == "published"]
        return rows


def _write_service_memory(memory_root, *, profile, memory, candidates):
    service_dir = memory_root / "services" / "prod" / "orders" / "order-service"
    service_dir.mkdir(parents=True)
    (service_dir / "PROFILE.md").write_text(profile, encoding="utf-8")
    (service_dir / "MEMORY.md").write_text(memory, encoding="utf-8")
    (service_dir / "CANDIDATES.md").write_text(candidates, encoding="utf-8")


def _public_payload(context):
    payload = context.to_dict()
    assert isinstance(payload, dict)
    return json.dumps(payload, ensure_ascii=False).lower()


def test_cpu_root_cause_analysis_returns_ontology_and_existing_evidence_contract():
    result = ProblemAnalyzer().analyze(
        "帮我看 order-service CPU 为什么高",
        {"cluster_name": "prod", "namespace": "orders"},
    )

    assert result["symptom"]["type"] == "cpu_high"
    assert result["intent"]["type"] == "root_cause_analysis"
    ontology = result.get("ontology")
    assert isinstance(ontology, dict)
    assert ontology.get("matched_concepts") or all(
        ontology.get(field) for field in ("domain", "entity", "relation")
    )
    assert result["required_evidence"] == CPU_REQUIRED_EVIDENCE
    assert {
        item["reference_id"] for item in result["capability_refs"]
    } >= {"jvm_dashboard", "thread_top", "thread_stack", "jvm_info", "profiler_cpu"}


@pytest.mark.parametrize(
    ("message", "expected_intent"),
    [
        ("收集证据", "evidence_collection"),
        ("看一下当前状态", "status_query"),
        ("生成报告", "report_generation"),
        ("给优化建议", "remediation_advice"),
    ],
)
def test_natural_language_intent_is_classified(message, expected_intent):
    result = ProblemAnalyzer().analyze(message, scope=_service_scope())

    assert result["intent"]["type"] == expected_intent


def test_context_assembler_loads_confirmed_service_memory_and_session_events(tmp_path):
    scope = _service_scope()
    _write_service_memory(
        tmp_path,
        profile="# Service profile\nprofile-marker: tier-one-order-api",
        memory="# Confirmed memory\nconfirmed-memory-marker: cpu-baseline-65",
        candidates="# Pending review\ncandidate-memory-marker: unreviewed-guess",
    )
    store = _SessionStore(
        {"id": "session-1", "user_id": 7, "scope": scope.to_dict(), "status": "active"},
        [
            {
                "type": "message",
                "sequence_no": 1,
                "status": "completed",
                "payload": {"role": "user", "content": "short-term-event-marker: traffic-spike"},
            }
        ],
    )

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(),
        session_store=store,
        memory_root=tmp_path,
        database=_CaseDatabase([], user_id=7, scope_key=scope.stable_key()),
    ).assemble(scope, "帮我看 CPU 为什么高", user_id=7, session_id="session-1")

    serialized = _public_payload(context)
    assert "profile-marker: tier-one-order-api" in serialized
    assert "confirmed-memory-marker: cpu-baseline-65" in serialized
    assert "candidate-memory-marker: unreviewed-guess" not in serialized
    assert "short-term-event-marker: traffic-spike" in serialized


def test_context_assembler_loads_only_published_owner_and_scope_cases(tmp_path):
    scope = _service_scope()
    rows = [
        {
            "id": 1,
            "title": "published-episodic-marker",
            "description": "Reviewed CPU diagnosis",
            "symptoms": '["cpu_high"]',
            "root_cause": "Hot business loop",
            "solution": "Bound the loop",
            "status": "published",
            "created_by": 7,
            "scope_key": scope.stable_key(),
        },
        {
            "id": 2,
            "title": "draft-case-marker",
            "symptoms": '["cpu_high"]',
            "status": "draft",
            "created_by": 7,
            "scope_key": scope.stable_key(),
        },
        {
            "id": 3,
            "title": "other-user-case-marker",
            "symptoms": '["cpu_high"]',
            "status": "published",
            "created_by": 8,
            "scope_key": scope.stable_key(),
        },
        {
            "id": 4,
            "title": "other-scope-case-marker",
            "symptoms": '["cpu_high"]',
            "status": "published",
            "created_by": 7,
            "scope_key": _service_scope("payment-service").stable_key(),
        },
    ]

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(),
        memory_root=tmp_path,
        database=_CaseDatabase(rows, user_id=7, scope_key=scope.stable_key()),
    ).assemble(scope, "帮我看 order-service CPU 为什么高", user_id=7)

    serialized = _public_payload(context)
    assert "published-episodic-marker" in serialized
    assert "draft-case-marker" not in serialized
    assert "other-user-case-marker" not in serialized
    assert "other-scope-case-marker" not in serialized


def test_context_assembler_filters_episodic_cases_by_detected_symptom(tmp_path):
    scope = _service_scope()
    rows = [
        {
            "id": 11,
            "title": "matching-cpu-case",
            "symptoms": '["cpu_high"]',
            "root_cause": "Hot loop",
            "status": "published",
            "created_by": 7,
            "scope_key": scope.stable_key(),
        },
        {
            "id": 12,
            "title": "unrelated-memory-case",
            "symptoms": '["memory_oom"]',
            "root_cause": "Heap growth",
            "status": "published",
            "created_by": 7,
            "scope_key": scope.stable_key(),
        },
    ]

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(),
        memory_root=tmp_path,
        database=_CaseDatabase(rows, user_id=7, scope_key=scope.stable_key()),
    ).assemble(scope, "帮我看 order-service CPU 为什么高", user_id=7)

    serialized = _public_payload(context)
    assert "matching-cpu-case" in serialized
    assert "unrelated-memory-case" not in serialized


def test_context_memory_never_exposes_runtime_commands_or_tokens(tmp_path):
    scope = _service_scope()
    _write_service_memory(
        tmp_path,
        profile=(
            "# Service profile\nprofile-safe-marker: order-api\n"
            "connection_id: runtime-connection-secret"
        ),
        memory=(
            "# Confirmed memory\nmemory-safe-marker: cpu-baseline\n"
            "token=long-term-token-secret\n"
            "kubectl exec -n orders order-service-1 -- sh -c 'rm -rf /'"
        ),
        candidates="# Pending review\ncandidate-token=unreviewed-token-secret",
    )
    store = _SessionStore(
        {"id": "session-1", "user_id": 7, "scope": scope.to_dict(), "status": "active"},
        [
            {
                "type": "message",
                "sequence_no": 1,
                "status": "completed",
                "payload": {
                    "role": "user",
                    "content": "short-safe-marker token=session-token-secret",
                },
            },
            {
                "type": "tool_start",
                "sequence_no": 2,
                "status": "completed",
                "payload": {
                    "command": "arthas trace demo.OrderService placeOrder",
                    "token": "tool-token-secret",
                },
            },
        ],
    )
    cases = [
        {
            "id": 1,
            "title": "case-safe-marker",
            "description": "Reviewed CPU diagnosis",
            "symptoms": '["cpu_high"]',
            "root_cause": "Hot business loop",
            "solution": "command=kubectl delete pod; token=case-token-secret",
            "status": "published",
            "created_by": 7,
            "scope_key": scope.stable_key(),
        }
    ]

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(
            {
                "status": "resolved",
                "pod_name": "order-service-7f8d9",
                "connection_id": "runtime-connection-secret",
            }
        ),
        session_store=store,
        memory_root=tmp_path,
        database=_CaseDatabase(cases, user_id=7, scope_key=scope.stable_key()),
    ).assemble(scope, "帮我看 CPU 为什么高", user_id=7, session_id="session-1")

    serialized = _public_payload(context)
    assert "profile-safe-marker" in serialized
    assert "memory-safe-marker" in serialized
    assert "short-safe-marker" in serialized
    assert "case-safe-marker" in serialized
    for forbidden in (
        "connection_id",
        "runtime-connection-secret",
        "command",
        "kubectl exec",
        "kubectl delete",
        "arthas trace",
        "token",
        "long-term-token-secret",
        "session-token-secret",
        "tool-token-secret",
        "case-token-secret",
        "unreviewed-token-secret",
    ):
        assert forbidden not in serialized


def test_malformed_ontology_entries_fail_closed_without_runtime_exception(tmp_path):
    ontology_path = tmp_path / "ontology.json"
    ontology_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "symptoms": [{"type": ["invalid"], "keywords": "cpu"}],
                "intents": [{"type": None, "keywords": [1, None]}],
                "fallback": {},
            }
        ),
        encoding="utf-8",
    )

    result = OntologyClassifier(ontology_path).classify("CPU is high", _service_scope())

    assert result["symptom"]["type"] == "unknown"
    assert result["intent"]["type"] == "root_cause_analysis"

    ontology_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "symptoms": [],
                "intents": [],
                "fallback": {
                    "symptom": {"type": None, "confidence": "high"},
                    "intent": {"type": ["invalid"]},
                    "hypotheses": "invalid",
                },
            }
        ),
        encoding="utf-8",
    )

    fallback_result = OntologyClassifier(ontology_path).classify("unknown", _service_scope())

    assert fallback_result["symptom"]["type"] == "unknown"
    assert fallback_result["intent"]["type"] == "root_cause_analysis"


def test_ontology_capability_schema_errors_fail_closed(tmp_path):
    from services.agent_harness.ontology_classifier import DEFAULT_ONTOLOGY_PATH

    payload = json.loads(DEFAULT_ONTOLOGY_PATH.read_text(encoding="utf-8"))
    payload["symptoms"][0]["capability_refs"] = [
        {"source": "arbitrary_executor", "reference_id": "unsafe"}
    ]
    ontology_path = tmp_path / "invalid-capability-ontology.json"
    ontology_path.write_text(json.dumps(payload), encoding="utf-8")

    result = OntologyClassifier(ontology_path).classify("CPU is high", _service_scope())

    assert result["symptom"]["type"] == "unknown"
    assert result["capability_refs"] == []


def test_context_bundle_keeps_legacy_positional_optional_field_order():
    created_at = datetime.now().isoformat()
    metadata = {"legacy_marker": "metadata-position"}
    context = ContextBundle(
        "session-1",
        7,
        _service_scope().to_dict(),
        {},
        _service_scope().stable_key(),
        "CPU is high",
        "diagnosis",
        {},
        (),
        (),
        (),
        created_at,
        metadata,
    )

    assert context.created_at == created_at
    assert context.metadata["legacy_marker"] == "metadata-position"
    assert context.retrieved_context == {}


def test_context_assembler_loads_published_generalized_case_for_same_owner(tmp_path):
    scope = _service_scope()
    rows = [
        {
            "id": 8,
            "title": "generalized-case-marker",
            "symptoms": '["cpu_high"]',
            "status": "published",
            "created_by": 7,
            "scope_key": _service_scope("payment-service").stable_key(),
            "applicability": "generalized",
        }
    ]

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(),
        memory_root=tmp_path,
        database=_CaseDatabase(rows, user_id=7, scope_key=scope.stable_key()),
    ).assemble(scope, "帮我看 order-service CPU 为什么高", user_id=7)

    assert "generalized-case-marker" in _public_payload(context)


def test_context_assembler_rejects_parent_symlink_escape(tmp_path, monkeypatch):
    memory_root = tmp_path / "memory"
    service_dir = memory_root / "services" / "prod" / "orders" / "order-service"
    service_dir.mkdir(parents=True)
    (service_dir / "MEMORY.md").write_text(
        "outside-memory-marker: must-not-load",
        encoding="utf-8",
    )
    services_path = memory_root / "services"
    original_is_symlink = type(services_path).is_symlink

    def _is_symlink(path):
        if path == services_path:
            return True
        return original_is_symlink(path)

    monkeypatch.setattr(type(services_path), "is_symlink", _is_symlink)

    context = ContextAssembler(
        scope_resolver=_ScopeResolver(),
        memory_root=memory_root,
        database=_CaseDatabase([], user_id=7, scope_key=_service_scope().stable_key()),
    ).assemble(_service_scope(), "帮我看 CPU 为什么高", user_id=7)

    assert "outside-memory-marker" not in _public_payload(context)
