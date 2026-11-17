from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

from .contracts import DiagnosisScope, sanitize_problem_text


ENTITY_TYPES = (
    "scope",
    "runtime_target",
    "problem_statement",
    "symptom",
    "intent",
    "constraint",
    "hypothesis",
    "evidence",
    "evidence_type",
    "capability",
    "skill_asset",
    "mcp_tool",
    "platform_tool",
    "diagnosis_case",
    "semantic_memory",
    "service_profile",
    "diagnosis_report",
    "memory_candidate",
    "short_term_memory",
)
RELATION_TYPES = (
    "observed_on",
    "resolved_to",
    "requests",
    "indicates",
    "requires_evidence",
    "can_use",
    "provided_by",
    "applies_to",
    "supports",
    "contradicts",
    "derived_from",
    "promoted_to",
    "similar_to",
)
_MAX_NODES = 200
_MAX_EDGES = 500


class OntologyGraphBuilder:
    def build(
        self,
        *,
        problem: str,
        scope: DiagnosisScope,
        problem_analysis: Mapping[str, Any],
        retrieved_context: Mapping[str, Any],
        event_summaries: Any = (),
        previous_hypotheses: Any = (),
        previous_plan_summaries: Any = (),
    ) -> dict[str, Any]:
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("scope must be a DiagnosisScope")
        analysis = problem_analysis if isinstance(problem_analysis, Mapping) else {}
        retrieved = retrieved_context if isinstance(retrieved_context, Mapping) else {}
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, str]] = []
        node_ids: set[str] = set()
        edge_keys: set[tuple[str, str, str]] = set()

        def add_node(node_id: str, node_type: str, attributes: Mapping[str, Any] | None = None) -> str:
            if node_id in node_ids or len(nodes) >= _MAX_NODES:
                return node_id
            if node_type not in ENTITY_TYPES:
                return node_id
            node_ids.add(node_id)
            nodes.append({"id": node_id, "type": node_type, "attributes": self._attributes(attributes or {})})
            return node_id

        def add_edge(source: str, relation: str, target: str) -> None:
            key = (source, relation, target)
            if relation not in RELATION_TYPES or key in edge_keys or len(edges) >= _MAX_EDGES:
                return
            if source not in node_ids or target not in node_ids:
                return
            edge_keys.add(key)
            edges.append({
                "id": "edge:" + self._digest("|".join(key))[:20],
                "source": source,
                "relation": relation,
                "target": target,
            })

        scope_id = add_node(
            "scope:" + self._digest(scope.stable_key())[:24],
            "scope",
            {
                "scope_key": scope.stable_key(),
                "scope_type": scope.scope_type,
                "cluster_name": scope.cluster_name,
                "namespace": scope.namespace,
                "service_name": scope.service_name,
                "workload_kind": scope.workload_kind,
                "workload_name": scope.workload_name,
                "container_name": scope.container_name,
            },
        )
        clean_problem = sanitize_problem_text(problem)
        problem_id = add_node(
            "problem:" + self._digest(clean_problem)[:24],
            "problem_statement",
            {"content_digest": self._digest(clean_problem)},
        )

        symptom = analysis.get("symptom") if isinstance(analysis.get("symptom"), Mapping) else {}
        symptom_type = self._identifier(symptom.get("type"), "unknown")
        symptom_id = add_node(
            f"symptom:{symptom_type}",
            "symptom",
            {"symptom_type": symptom_type, "confidence": symptom.get("confidence", 0)},
        )
        add_edge(symptom_id, "observed_on", scope_id)

        intent = analysis.get("intent") if isinstance(analysis.get("intent"), Mapping) else {}
        intent_type = self._identifier(intent.get("type"), "root_cause_analysis")
        intent_id = add_node(
            f"intent:{intent_type}",
            "intent",
            {"intent_type": intent_type, "confidence": intent.get("confidence", 0)},
        )
        add_edge(problem_id, "requests", intent_id)

        hypotheses = analysis.get("hypotheses")
        if not isinstance(hypotheses, (list, tuple)):
            hypotheses = ()
        hypothesis_ids = []
        for index, hypothesis in enumerate(hypotheses[:50], 1):
            if not isinstance(hypothesis, Mapping):
                continue
            hypothesis_key = self._identifier(hypothesis.get("hypothesis_id"), f"h{index}")
            hypothesis_id = add_node(
                f"hypothesis:{hypothesis_key}",
                "hypothesis",
                {
                    "hypothesis_id": hypothesis_key,
                    "title": self._text(hypothesis.get("title"), 240),
                    "confidence": hypothesis.get("confidence", 0),
                },
            )
            hypothesis_ids.append(hypothesis_id)
            add_edge(symptom_id, "indicates", hypothesis_id)
            evidence_types = hypothesis.get("required_evidence")
            if not isinstance(evidence_types, (list, tuple)):
                evidence_types = ()
            for evidence_type in evidence_types[:20]:
                evidence_key = self._identifier(evidence_type)
                if not evidence_key:
                    continue
                evidence_id = add_node(
                    f"evidence_type:{evidence_key}",
                    "evidence_type",
                    {"evidence_type": evidence_key},
                )
                add_edge(hypothesis_id, "requires_evidence", evidence_id)

        required_evidence = analysis.get("required_evidence")
        if not isinstance(required_evidence, (list, tuple)):
            required_evidence = ()
        for evidence_type in required_evidence[:50]:
            evidence_key = self._identifier(evidence_type)
            if not evidence_key:
                continue
            evidence_id = add_node(
                f"evidence_type:{evidence_key}",
                "evidence_type",
                {"evidence_type": evidence_key},
            )
            for hypothesis_id in hypothesis_ids:
                add_edge(hypothesis_id, "requires_evidence", evidence_id)

        capability_refs = analysis.get("capability_refs")
        if not isinstance(capability_refs, (list, tuple)):
            capability_refs = ()
        for capability_ref in capability_refs[:50]:
            if not isinstance(capability_ref, Mapping):
                continue
            source = self._identifier(capability_ref.get("source"))
            reference_id = self._identifier(capability_ref.get("reference_id"))
            if not source or not reference_id:
                continue
            capability_id = add_node(
                f"capability:{source}:{reference_id}",
                "capability",
                {
                    "source": source,
                    "reference_id": reference_id,
                    "risk_level": self._identifier(capability_ref.get("risk_level"), "low"),
                    "evidence_expectation": self._text(capability_ref.get("evidence_expectation"), 120),
                },
            )
            for hypothesis_id in hypothesis_ids:
                add_edge(hypothesis_id, "can_use", capability_id)
            provider_type = {
                "mcp_tool": "mcp_tool",
                "platform_tool": "platform_tool",
            }.get(source, "skill_asset")
            provider_id = add_node(
                f"{provider_type}:{reference_id}",
                provider_type,
                {"reference_id": reference_id},
            )
            add_edge(capability_id, "provided_by", provider_id)

        skill_refs = retrieved.get("skill_refs")
        if not isinstance(skill_refs, (list, tuple)):
            skill_refs = ()
        for skill_ref in skill_refs[:100]:
            skill_name = self._identifier(skill_ref)
            if not skill_name:
                continue
            skill_id = add_node(f"skill_asset:{skill_name}", "skill_asset", {"name": skill_name})
            add_edge(skill_id, "applies_to", scope_id)
            capability_id = add_node(
                f"capability:diagnosis_capability:{skill_name}",
                "capability",
                {"source": "diagnosis_capability", "reference_id": skill_name},
            )
            add_edge(capability_id, "provided_by", skill_id)
            for hypothesis_id in hypothesis_ids:
                add_edge(hypothesis_id, "can_use", capability_id)

        semantic_memory = retrieved.get("semantic_memory")
        if isinstance(semantic_memory, str) and semantic_memory.strip():
            memory_id = add_node(
                "semantic_memory:" + self._digest(semantic_memory)[:24],
                "semantic_memory",
                {
                    "content_digest": self._digest(semantic_memory),
                    "sources": self._string_list(retrieved.get("sources")),
                },
            )
            add_edge(memory_id, "applies_to", scope_id)

        profile = retrieved.get("profile")
        if isinstance(profile, str) and profile.strip():
            profile_id = add_node(
                "service_profile:" + self._digest(profile)[:24],
                "service_profile",
                {"content_digest": self._digest(profile)},
            )
            add_edge(profile_id, "applies_to", scope_id)

        short_term_items = event_summaries if isinstance(event_summaries, (list, tuple)) else ()
        previous_items = previous_hypotheses if isinstance(previous_hypotheses, (list, tuple)) else ()
        previous_plans = previous_plan_summaries if isinstance(previous_plan_summaries, (list, tuple)) else ()
        if short_term_items or previous_items or previous_plans:
            short_term_payload = {
                "events": list(short_term_items)[:50],
                "hypotheses": list(previous_items)[:20],
                "plans": list(previous_plans)[:10],
            }
            short_term_id = add_node(
                "short_term_memory:" + self._digest(short_term_payload)[:24],
                "short_term_memory",
                {
                    "event_count": len(short_term_items),
                    "hypothesis_count": len(previous_items),
                    "plan_count": len(previous_plans),
                    "content_digest": self._digest(short_term_payload),
                },
            )
            add_edge(short_term_id, "applies_to", scope_id)

        episodic_cases = retrieved.get("episodic_cases")
        if not isinstance(episodic_cases, (list, tuple)):
            episodic_cases = ()
        for item in episodic_cases[:50]:
            if not isinstance(item, Mapping):
                continue
            case_key = self._identifier(item.get("case_id"))
            if not case_key:
                continue
            case_id = add_node(
                f"diagnosis_case:{case_key}",
                "diagnosis_case",
                {"case_id": case_key, "title": self._text(item.get("title"), 240)},
            )
            add_edge(case_id, "applies_to", scope_id)
            add_edge(problem_id, "similar_to", case_id)

        nodes.sort(key=lambda item: item["id"])
        edges.sort(key=lambda item: (item["source"], item["relation"], item["target"]))
        return {
            "schema_version": "1.0",
            "entity_types": list(ENTITY_TYPES),
            "relation_types": list(RELATION_TYPES),
            "nodes": nodes,
            "edges": edges,
        }

    @classmethod
    def _attributes(cls, value: Mapping[str, Any]) -> dict[str, Any]:
        result = {}
        for key, item in value.items():
            if item in (None, "", [], (), {}):
                continue
            if isinstance(item, str):
                result[str(key)] = cls._text(item, 500)
            elif type(item) in {int, float, bool}:
                result[str(key)] = item
            elif isinstance(item, (list, tuple)):
                result[str(key)] = cls._string_list(item)
        return result

    @staticmethod
    def _identifier(value: Any, fallback: str = "") -> str:
        text = str(value or fallback).strip().lower()
        text = re.sub(r"[^a-z0-9._:-]+", "-", text).strip("-._: ")
        return text[:160]

    @staticmethod
    def _text(value: Any, limit: int) -> str:
        return sanitize_problem_text(str(value or ""))[:limit]

    @classmethod
    def _string_list(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        return [text for item in value[:50] if (text := cls._text(item, 300))]

    @staticmethod
    def _digest(value: Any) -> str:
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(value.encode("utf-8")).hexdigest()
