"""Deterministic routing for published internal roles."""

from __future__ import annotations

import inspect
import json
from typing import Any

from services.model_gateway import ModelRequest, ModelResponse

from .diagnosis_role_contracts import DiagnosisRoleDefinition
from .diagnosis_role_registry import DiagnosisRoleRegistry


_DIAGNOSIS_ROLE_KEYWORDS = {
    "diagnosis-orchestrator-role": ("broad", "unknown", "multi-domain", "综合", "全链路"),
    "jvm-diagnosis-role": ("jvm", "java", "classloader", "runtime", "虚拟机"),
    "cpu-performance-role": ("cpu", "hotspot", "火焰图", "高负载", "100%"),
    "memory-oom-role": ("memory", "oom", "oomkilled", "heap", "内存", "泄漏"),
    "gc-role": ("gc", "full gc", "garbage collection", "垃圾回收"),
    "thread-concurrency-role": ("thread", "deadlock", "blocked", "线程", "死锁"),
    "application-performance-role": ("latency", "slow", "timeout", "接口", "响应慢"),
    "log-analysis-role": ("log", "error", "exception", "日志", "报错", "异常"),
    "k8s-workload-role": ("k8s", "kubernetes", "pod", "workload", "deployment", "容器"),
    "system-resource-role": ("node", "system", "disk", "network", "load", "节点", "系统资源"),
    "inspection-role": ("inspection", "checkup", "巡检", "体检"),
    "report-correlation-role": ("report", "correlation", "evidence", "报告", "关联"),
    "knowledge-memory-role": ("knowledge", "memory candidate", "case", "知识", "记忆", "案例"),
}


class DiagnosisRoleRouter:
    def __init__(self, registry: DiagnosisRoleRegistry, classifier=None):
        self.registry = registry
        self.classifier = classifier

    def route(
        self,
        problem,
        scope,
        symptom="",
        scene="",
        capabilities=None,
    ) -> list[DiagnosisRoleDefinition]:
        scope_type = self._scope_type(scope)
        candidates = [
            role
            for role in self.registry.list_published()
            if role.supports_scope(scope_type)
        ]
        if not candidates:
            return []

        problem_text = self._problem_text(problem).lower()
        symptom_type = self._symptom_type(symptom).lower()
        scene_key = str(scene or "").strip().lower()
        capability_refs = self._capability_refs(capabilities or [])

        base_scores = {}
        specialized_match = False
        for role in candidates:
            scene_match = int(bool(scene_key) and scene_key in role.scenes)
            symptom_match = int(
                bool(symptom_type)
                and symptom_type not in {"unknown", "broad"}
                and symptom_type in role.symptom_types
            )
            keyword_match = self._keyword_score(role, problem_text)
            capability_match = len(
                capability_refs & self._role_capability_refs(role)
            )
            base_scores[role.role_key] = (
                scene_match,
                symptom_match,
                keyword_match,
                capability_match,
            )
            if role.role_key != "diagnosis-orchestrator-role" and any(
                (scene_match, symptom_match, keyword_match)
            ):
                specialized_match = True

        unknown_case = not specialized_match or symptom_type in {"", "unknown", "broad"}
        if unknown_case and "diagnosis-orchestrator-role" in base_scores:
            current = base_scores["diagnosis-orchestrator-role"]
            base_scores["diagnosis-orchestrator-role"] = (
                current[0],
                current[1],
                max(current[2], 1),
                current[3],
            )

        ordered = sorted(
            candidates,
            key=lambda role: (
                -base_scores[role.role_key][0],
                -base_scores[role.role_key][1],
                -base_scores[role.role_key][2],
                -base_scores[role.role_key][3],
                -role.routing_priority,
                role.role_key,
            ),
        )
        if self.classifier is None:
            return ordered

        top_score = base_scores[ordered[0].role_key]
        tied_keys = [
            role.role_key
            for role in ordered
            if base_scores[role.role_key] == top_score
        ]
        classifier_keys = [role.role_key for role in ordered] if unknown_case else tied_keys
        if not unknown_case and len(classifier_keys) < 2:
            return ordered

        selected_keys = self._classify(problem_text, scope_type, classifier_keys)
        if not selected_keys:
            return ordered
        selected_set = set(selected_keys)
        selected = [self.registry.get_published(key) for key in selected_keys]
        return [role for role in selected if role is not None] + [
            role for role in ordered if role.role_key not in selected_set
        ]

    def _classify(
        self,
        problem_text: str,
        scope_type: str,
        candidate_keys: list[str],
    ) -> list[str]:
        request = ModelRequest(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Select or reorder only the supplied published role keys. "
                        "Return JSON with role_keys. Do not request or execute tools."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "problem": problem_text,
                            "scope_type": scope_type,
                            "candidate_role_keys": candidate_keys,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            response_schema={
                "type": "object",
                "properties": {
                    "role_keys": {"type": "array"},
                },
                "required": ["role_keys"],
                "additionalProperties": False,
            },
            metadata={"purpose": "role-routing-classification"},
        )
        try:
            classify = getattr(self.classifier, "classify", None)
            if classify is not None:
                result = classify(request, list(candidate_keys))
            else:
                result = self.classifier(request, list(candidate_keys))
            if inspect.isawaitable(result):
                return []
            parsed = self._parse_classifier_result(result)
        except Exception:
            return []
        if not parsed or any(key not in candidate_keys for key in parsed):
            return []
        return list(dict.fromkeys(parsed))

    @staticmethod
    def _parse_classifier_result(result: Any) -> list[str]:
        if isinstance(result, ModelResponse):
            structured = (result.raw_metadata or {}).get("structured")
            if isinstance(structured, dict):
                result = structured
            else:
                result = result.content
        if isinstance(result, str):
            text = result.strip()
            try:
                result = json.loads(text)
            except ValueError:
                return [text] if text else []
        if isinstance(result, dict):
            result = result.get("role_keys")
        if isinstance(result, str):
            return [result]
        if not isinstance(result, list) or any(not isinstance(item, str) for item in result):
            return []
        return result

    @staticmethod
    def _scope_type(scope) -> str:
        if isinstance(scope, dict):
            value = scope.get("scope_type")
        else:
            value = getattr(scope, "scope_type", "")
        return str(value or "").strip().lower()

    @staticmethod
    def _problem_text(problem) -> str:
        if isinstance(problem, str):
            return problem
        if isinstance(problem, dict):
            return str(problem.get("raw_text") or problem.get("problem") or problem.get("message") or "")
        return str(getattr(problem, "raw_text", problem) or "")

    @staticmethod
    def _symptom_type(symptom) -> str:
        if isinstance(symptom, str):
            return symptom.strip()
        if isinstance(symptom, dict):
            return str(symptom.get("type") or "").strip()
        return str(getattr(symptom, "type", "") or "").strip()

    @staticmethod
    def _capability_refs(capabilities) -> set[tuple[str, str]]:
        references = set()
        for capability in capabilities:
            if isinstance(capability, dict):
                source = capability.get("source")
                source_id = capability.get("source_id")
            else:
                source = getattr(capability, "source", None)
                source_id = getattr(capability, "source_id", None)
            if isinstance(source, str) and isinstance(source_id, str):
                source = source.strip()
                source_id = source_id.strip()
                if source and source_id:
                    references.add((source, source_id))
        return references

    @staticmethod
    def _role_capability_refs(role: DiagnosisRoleDefinition) -> set[tuple[str, str]]:
        return {
            (source, source_id)
            for source, source_ids in role.capability_refs.items()
            for source_id in source_ids
        }

    @staticmethod
    def _keyword_score(role: DiagnosisRoleDefinition, problem_text: str) -> int:
        keywords = set(_DIAGNOSIS_ROLE_KEYWORDS.get(role.role_key, ()))
        keywords.add(role.domain)
        keywords.update(role.tags)
        return sum(1 for keyword in keywords if keyword and keyword in problem_text)
