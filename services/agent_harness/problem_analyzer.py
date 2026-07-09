import re
from typing import Any, Dict

from .contracts import DiagnosisIntent, Hypothesis, ProblemStatement, ServiceKey, Symptom


class ProblemAnalyzer:
    SERVICE_PATTERN = re.compile(r"([a-zA-Z][a-zA-Z0-9_-]*-service)")

    def analyze(self, message: str, context: Dict[str, Any] = None) -> Dict[str, Any]:
        context = context or {}
        service_name = self._extract_service_name(message, context)
        service_key = ServiceKey(
            service_name=service_name,
            cluster_name=context.get("cluster_name", ""),
            namespace=context.get("namespace", ""),
        )
        symptom = self._classify_symptom(message)
        intent = DiagnosisIntent(type="root_cause_analysis")
        hypothesis = self._default_hypothesis(symptom)
        problem = ProblemStatement(
            raw_text=message,
            service_key=service_key,
            connection_id=context.get("connection_id", ""),
            preferred_pod_name=context.get("preferred_pod_name", ""),
        )
        return {
            "problem": problem.to_dict(),
            "symptom": symptom.to_dict(),
            "intent": intent.to_dict(),
            "hypotheses": [hypothesis.to_dict()],
            "missing_context": [] if service_name else ["service_name"],
        }

    def _extract_service_name(self, message: str, context: Dict[str, Any]) -> str:
        match = self.SERVICE_PATTERN.search(message or "")
        if match:
            return match.group(1)
        return context.get("service_name", "")

    def _classify_symptom(self, message: str) -> Symptom:
        text = (message or "").lower()
        if "cpu" in text or "飙高" in text or "高了" in text:
            return Symptom(type="cpu_high", confidence=85, signals=["cpu"])
        if "慢" in text or "响应" in text or "耗时" in text:
            return Symptom(type="slow_request", confidence=80, signals=["latency"])
        if "内存" in text or "oom" in text:
            return Symptom(type="memory", confidence=75, signals=["memory"])
        if "gc" in text:
            return Symptom(type="gc", confidence=75, signals=["gc"])
        if "死锁" in text or "线程" in text:
            return Symptom(type="thread", confidence=70, signals=["thread"])
        return Symptom(type="unknown", confidence=30, signals=[])

    def _default_hypothesis(self, symptom: Symptom) -> Hypothesis:
        if symptom.type == "cpu_high":
            return Hypothesis("h1", "热点线程消耗 CPU", 70, ["jvm.dashboard", "thread.top"])
        if symptom.type == "slow_request":
            return Hypothesis("h1", "慢请求可能集中在业务方法或下游依赖", 65, ["trace", "watch"])
        if symptom.type == "memory":
            return Hypothesis("h1", "对象增长或泄漏导致内存压力", 60, ["jvm.memory", "heap.summary"])
        if symptom.type == "gc":
            return Hypothesis("h1", "GC 频率或停顿异常", 60, ["jvm.gc", "dashboard"])
        if symptom.type == "thread":
            return Hypothesis("h1", "线程阻塞或死锁", 60, ["thread", "thread.deadlock"])
        return Hypothesis("h1", "未知症状，需要先采集低风险快照", 30, ["jvm.dashboard", "pod.metrics"])
