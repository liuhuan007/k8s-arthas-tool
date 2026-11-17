import re
from typing import Any, Dict, Optional

from .contracts import DiagnosisIntent, DiagnosisScope, Hypothesis, ProblemStatement, Symptom
from .ontology_classifier import OntologyClassifier


class ProblemAnalyzer:
    SERVICE_PATTERN = re.compile(r"([a-zA-Z][a-zA-Z0-9_-]*-service)")
    CPU_HIGH_REQUIRED_EVIDENCE = [
        "jvm_overview",
        "top_cpu_threads",
        "thread_stacks",
        "gc_summary",
        "cpu_profile",
    ]

    def __init__(self, ontology_classifier: Optional[OntologyClassifier] = None) -> None:
        self._ontology_classifier = ontology_classifier or OntologyClassifier()

    def analyze(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        scope: Optional[DiagnosisScope] = None,
    ) -> Dict[str, Any]:
        context = context or {}
        diagnosis_scope = self._resolve_scope(message, context, scope)
        classification = self._ontology_classifier.classify(message, diagnosis_scope)
        symptom = Symptom(**classification["symptom"])
        intent = DiagnosisIntent(**classification["intent"])
        hypotheses = [Hypothesis(**item) for item in classification.get("hypotheses") or []]
        if not hypotheses:
            hypotheses = self._default_hypotheses(symptom)
        problem = ProblemStatement(raw_text=message, scope=diagnosis_scope)
        result = {
            "problem": problem.to_dict(),
            "symptom": symptom.to_dict(),
            "intent": intent.to_dict(),
            "hypotheses": [hypothesis.to_dict() for hypothesis in hypotheses],
            "missing_context": self._missing_context(diagnosis_scope),
            "constraints": list(classification.get("constraints") or []),
            "secondary_intents": list(classification.get("secondary_intents") or []),
            "capability_refs": list(classification.get("capability_refs") or []),
            "ontology": dict(classification.get("ontology") or {}),
        }
        required_evidence = list(classification.get("required_evidence") or [])
        if required_evidence:
            result["required_evidence"] = required_evidence
        return result

    def _resolve_scope(
        self,
        message: str,
        context: Dict[str, Any],
        scope: Optional[DiagnosisScope],
    ) -> DiagnosisScope:
        if isinstance(scope, DiagnosisScope):
            return DiagnosisScope.from_dict(scope.to_dict())
        context_scope = context.get("scope")
        if isinstance(context_scope, DiagnosisScope):
            return DiagnosisScope.from_dict(context_scope.to_dict())
        if isinstance(context_scope, dict):
            return DiagnosisScope.from_dict(context_scope)

        service_name = self._extract_service_name(message, context)
        runtime_target = {
            key: value
            for key, value in {
                "connection_id": context.get("connection_id", ""),
                "preferred_pod_name": context.get("preferred_pod_name", ""),
                "pod_name": context.get("pod_name", ""),
                "container_name": context.get("container_name", "") or context.get("container", ""),
                "java_pid": context.get("java_pid"),
            }.items()
            if value not in (None, "")
        }
        return DiagnosisScope(
            scope_type="service",
            service_name=service_name,
            cluster_name=context.get("cluster_name", ""),
            namespace=context.get("namespace", ""),
            runtime_target=runtime_target,
        )

    def _extract_service_name(self, message: str, context: Dict[str, Any]) -> str:
        match = self.SERVICE_PATTERN.search(message or "")
        if match:
            return match.group(1)
        return context.get("service_name", "")

    def _classify_symptom(self, message: str, scope: DiagnosisScope) -> Symptom:
        text = (message or "").lower()
        if self._contains(text, "cpu", "load average", "high load", "飙高", "高了"):
            symptom_type = "node_resource" if scope.scope_type == "node" else "cpu_high"
            return Symptom(type=symptom_type, confidence=85, signals=["cpu"])
        if self._contains(text, "slow", "latency", "response time", "响应", "耗时"):
            return Symptom(type="slow_request", confidence=80, signals=["latency"])
        if self._contains(text, "memory", "oom", "heap", "内存"):
            return Symptom(type="memory", confidence=78, signals=["memory"])
        if "gc" in text or "garbage collection" in text:
            return Symptom(type="gc", confidence=75, signals=["gc"])
        if self._contains(text, "thread", "deadlock", "线程", "死锁"):
            return Symptom(type="thread", confidence=75, signals=["thread"])
        if self._contains(text, "log", "exception", "error", "日志", "报错", "异常"):
            if scope.scope_type == "cluster" and self._contains(text, "cluster", "kubernetes", "k8s", "集群"):
                return Symptom(type="cluster_inspection", confidence=78, signals=["cluster", "error"])
            return Symptom(type="logs_error", confidence=75, signals=["logs"])
        if self._contains(
            text,
            "pod",
            "kubernetes",
            "k8s",
            "crashloopbackoff",
            "imagepullbackoff",
            "evicted",
            "容器",
        ):
            return Symptom(type="k8s_pod", confidence=80, signals=["k8s"])
        if scope.scope_type == "node" or self._contains(
            text,
            "node",
            "disk pressure",
            "system resource",
            "inode",
            "节点",
        ):
            return Symptom(type="node_resource", confidence=75, signals=["node"])
        if scope.scope_type == "cluster" or self._contains(
            text,
            "cluster",
            "inspection",
            "health check",
            "集群",
            "巡检",
        ):
            return Symptom(type="cluster_inspection", confidence=72, signals=["cluster"])
        return Symptom(type="unknown", confidence=30, signals=[])

    def _default_hypotheses(self, symptom: Symptom) -> list[Hypothesis]:
        if symptom.type == "cpu_high":
            return [
                Hypothesis(
                    "business_thread_hotspot",
                    "Business threads or methods are consuming CPU",
                    70,
                ),
                Hypothesis(
                    "lock_spin_or_contention",
                    "Lock spinning or contention is consuming CPU",
                    65,
                ),
                Hypothesis(
                    "gc_cpu_pressure",
                    "Garbage collection is creating CPU pressure",
                    60,
                ),
                Hypothesis(
                    "traffic_or_queue_growth",
                    "Traffic or queue growth is increasing CPU demand",
                    60,
                ),
            ]
        hypotheses = {
            "application_slow": ("Latency is concentrated in application or dependency calls", 65, ["trace", "watch"]),
            "memory_oom": ("Object growth or leakage is creating memory pressure", 60, ["jvm.memory", "heap.summary"]),
            "gc_pressure": ("GC frequency or pause time is abnormal", 60, ["jvm.gc", "dashboard"]),
            "thread_deadlock": ("Threads are blocked or deadlocked", 60, ["thread", "thread.deadlock"]),
            "log_error": ("Application errors identify the failing component", 60, ["pod.logs", "error.summary"]),
            "workload_unhealthy": ("Pod lifecycle or scheduling state is unhealthy", 60, ["pod.status", "pod.events"]),
            "node_resource": ("Node resource pressure is degrading workloads", 60, ["node.metrics", "node.conditions"]),
            "inspection": ("Cluster health has one or more degraded resources", 55, ["cluster.resources", "cluster.events"]),
        }
        title, confidence, evidence = hypotheses.get(
            symptom.type,
            ("Unknown symptom; collect a low-risk snapshot first", 30, ["jvm.dashboard", "pod.metrics"]),
        )
        return [Hypothesis("h1", title, confidence, evidence)]

    def _missing_context(self, scope: DiagnosisScope):
        required = {
            "service": ("cluster_name", "namespace", "service_name"),
            "workload": ("cluster_name", "namespace", "workload_kind", "workload_name"),
            "pod": ("cluster_name", "namespace", "pod_name"),
            "node": ("cluster_name", "node_name"),
            "cluster": ("cluster_name",),
            "incident": ("incident_id",),
        }[scope.scope_type]
        return [field_name for field_name in required if not getattr(scope, field_name)]

    def _contains(self, text: str, *needles: str) -> bool:
        return any(needle in text for needle in needles)
