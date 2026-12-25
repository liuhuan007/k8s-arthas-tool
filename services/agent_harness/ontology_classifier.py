from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

from .contracts import DiagnosisScope, sanitize_problem_text


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ONTOLOGY_PATH = PROJECT_ROOT / "data" / "config" / "agents" / "diagnosis" / "ontology.json"


class OntologyClassifier:
    def __init__(self, ontology_path: str | Path | None = None) -> None:
        self._path = Path(ontology_path or DEFAULT_ONTOLOGY_PATH)
        self._config = self._load_config()

    def classify(self, message: str, scope: DiagnosisScope) -> dict[str, Any]:
        text = sanitize_problem_text(message)
        folded = text.casefold()
        symptom = self._match_symptom(folded, scope)
        intent, secondary_intents = self._match_intent(folded, symptom["type"])
        constraints = self._extract_constraints(folded)
        capability_refs = self._capability_refs(symptom.get("capability_refs"))
        matched_concepts = [
            f"scope:{scope.scope_type}",
            f"symptom:{symptom['type']}",
            f"intent:{intent['type']}",
            f"domain:{symptom['domain']}",
        ]
        return {
            "symptom": {
                "type": symptom["type"],
                "confidence": symptom["confidence"],
                "signals": list(symptom.get("signals") or []),
            },
            "intent": {
                "type": intent["type"],
                "confidence": intent["confidence"],
            },
            "constraints": constraints,
            "secondary_intents": secondary_intents,
            "required_evidence": list(symptom.get("required_evidence") or []),
            "hypotheses": deepcopy(symptom.get("hypotheses") or self._fallback_hypotheses()),
            "capability_refs": capability_refs,
            "ontology": {
                "schema_version": str(self._config.get("schema_version") or "1.0"),
                "domain": symptom["domain"],
                "entity": scope.stable_key(),
                "relation": "observed_on",
                "intent_relation": "requests",
                "matched_concepts": matched_concepts,
                "operation": intent.get("operation", "diagnose"),
                "requires_execution": bool(intent.get("requires_execution")),
                "secondary_intents": secondary_intents,
                "capability_refs": capability_refs,
            },
        }

    def _load_config(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("ontology must be an object")
            if not isinstance(payload.get("symptoms"), list) or not isinstance(payload.get("intents"), list):
                raise ValueError("ontology collections are invalid")
            if not self._config_is_valid(payload):
                raise ValueError("ontology definitions are invalid")
            return payload
        except (OSError, ValueError, json.JSONDecodeError):
            return self._fallback_config()

    def _match_symptom(self, text: str, scope: DiagnosisScope) -> dict[str, Any]:
        for definition in self._config.get("symptoms") or []:
            if not isinstance(definition, Mapping):
                continue
            keywords = [str(item).casefold() for item in definition.get("keywords") or []]
            if keywords and any(keyword in text for keyword in keywords):
                result = deepcopy(dict(definition))
                if result.get("type") == "cpu_high" and scope.scope_type == "node":
                    return self._definition("node_resource") or result
                if result.get("type") == "log_error" and scope.scope_type == "cluster":
                    return self._definition("inspection") or result
                return result
        if scope.scope_type == "node":
            return self._definition("node_resource") or self._fallback_symptom()
        if scope.scope_type == "cluster":
            return self._definition("inspection") or self._fallback_symptom()
        return self._fallback_symptom()

    def _match_intent(self, text: str, symptom_type: str) -> tuple[dict[str, Any], list[str]]:
        matches = []
        for definition in self._config.get("intents") or []:
            if not isinstance(definition, Mapping):
                continue
            keywords = [str(item).casefold() for item in definition.get("keywords") or []]
            if keywords and any(keyword in text for keyword in keywords):
                matches.append(deepcopy(dict(definition)))
        if not matches:
            return self._fallback_intent(), []
        diagnostic = next((item for item in matches if item.get("type") == "root_cause_analysis"), None)
        if diagnostic is not None and symptom_type != "unknown":
            primary = diagnostic
        else:
            primary = matches[0]
        secondary = [str(item.get("type")) for item in matches if item is not primary and item.get("type")]
        return primary, list(dict.fromkeys(secondary))

    @staticmethod
    def _extract_constraints(text: str) -> list[dict[str, Any]]:
        constraints = []
        if any(marker in text for marker in ("只读", "不要执行", "不执行", "read only", "readonly")):
            constraints.append({"type": "execution_posture", "value": "read_only"})
        if any(marker in text for marker in ("不要重启", "不能重启", "no restart", "without restart")):
            constraints.append({"type": "restart_policy", "value": "forbidden"})
        time_match = re.search(r"(?:最近|近)\s*(\d{1,4})\s*(分钟|小时|天)", text)
        if time_match:
            constraints.append({"type": "time_range", "value": f"last_{time_match.group(1)}_{time_match.group(2)}"})
        return constraints

    def _definition(self, symptom_type: str) -> dict[str, Any] | None:
        for definition in self._config.get("symptoms") or []:
            if isinstance(definition, Mapping) and definition.get("type") == symptom_type:
                return deepcopy(dict(definition))
        return None

    def _fallback_symptom(self) -> dict[str, Any]:
        value = (self._config.get("fallback") or {}).get("symptom")
        return deepcopy(dict(value)) if isinstance(value, Mapping) else {
            "type": "unknown",
            "domain": "general_diagnosis",
            "confidence": 30,
            "signals": [],
        }

    def _fallback_intent(self) -> dict[str, Any]:
        value = (self._config.get("fallback") or {}).get("intent")
        return deepcopy(dict(value)) if isinstance(value, Mapping) else {
            "type": "root_cause_analysis",
            "operation": "diagnose",
            "requires_execution": True,
            "confidence": 70,
        }

    @staticmethod
    def _capability_refs(value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list):
            return []
        allowed_sources = {"mcp_tool", "diagnosis_capability", "platform_tool"}
        refs = []
        seen = set()
        for item in value[:20]:
            if not isinstance(item, Mapping):
                continue
            source = str(item.get("source") or "").strip().lower()
            reference_id = str(item.get("reference_id") or "").strip()
            if source not in allowed_sources or not reference_id:
                continue
            key = (source, reference_id)
            if key in seen:
                continue
            seen.add(key)
            ref = {"source": source, "reference_id": reference_id}
            evidence = str(item.get("evidence_expectation") or "").strip()
            risk = str(item.get("risk_level") or "low").strip().lower()
            if evidence:
                ref["evidence_expectation"] = evidence[:120]
            if risk in {"low", "medium", "high"}:
                ref["risk_level"] = risk
            refs.append(ref)
        return refs

    def _fallback_hypotheses(self) -> list[dict[str, Any]]:
        value = (self._config.get("fallback") or {}).get("hypotheses")
        return deepcopy(value) if isinstance(value, list) else []

    @staticmethod
    def _fallback_config() -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "symptoms": [],
            "intents": [],
            "fallback": {
                "symptom": {"type": "unknown", "domain": "general_diagnosis", "confidence": 30, "signals": []},
                "intent": {"type": "root_cause_analysis", "operation": "diagnose", "requires_execution": True, "confidence": 70},
                "hypotheses": [{"hypothesis_id": "h1", "title": "Unknown symptom; collect a low-risk snapshot first", "confidence": 30, "required_evidence": ["jvm.dashboard", "pod.metrics"]}],
            },
        }

    @staticmethod
    def _config_is_valid(payload: Mapping[str, Any]) -> bool:
        for field_name in ("entity_types", "relation_types"):
            values = payload.get(field_name)
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(item, str) or not item.strip() for item in values)
                or len(set(values)) != len(values)
            ):
                return False
        for definition in payload.get("symptoms") or []:
            if not isinstance(definition, Mapping):
                return False
            if not isinstance(definition.get("type"), str) or not isinstance(definition.get("domain"), str):
                return False
            if type(definition.get("confidence")) is not int:
                return False
            for field_name in ("keywords", "signals", "required_evidence"):
                values = definition.get(field_name, [])
                if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                    return False
            capability_refs = definition.get("capability_refs", [])
            if not isinstance(capability_refs, list):
                return False
            for capability_ref in capability_refs:
                if not isinstance(capability_ref, Mapping):
                    return False
                source = capability_ref.get("source")
                reference_id = capability_ref.get("reference_id")
                if source not in {"mcp_tool", "diagnosis_capability", "platform_tool"}:
                    return False
                if not isinstance(reference_id, str) or not reference_id.strip():
                    return False
                if "evidence_expectation" in capability_ref and not isinstance(
                    capability_ref["evidence_expectation"], str
                ):
                    return False
                if "risk_level" in capability_ref and capability_ref["risk_level"] not in {
                    "low",
                    "medium",
                    "high",
                }:
                    return False
            hypotheses = definition.get("hypotheses", [])
            if not isinstance(hypotheses, list):
                return False
            for hypothesis in hypotheses:
                if not isinstance(hypothesis, Mapping):
                    return False
                if not isinstance(hypothesis.get("hypothesis_id"), str) or not isinstance(hypothesis.get("title"), str):
                    return False
                if type(hypothesis.get("confidence")) is not int:
                    return False
                evidence = hypothesis.get("required_evidence", [])
                if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence):
                    return False
        for definition in payload.get("intents") or []:
            if not isinstance(definition, Mapping):
                return False
            if not isinstance(definition.get("type"), str) or not isinstance(definition.get("operation"), str):
                return False
            if type(definition.get("confidence")) is not int or type(definition.get("requires_execution")) is not bool:
                return False
            keywords = definition.get("keywords", [])
            if not isinstance(keywords, list) or any(not isinstance(item, str) for item in keywords):
                return False
        fallback = payload.get("fallback")
        if not isinstance(fallback, Mapping):
            return False
        fallback_symptom = fallback.get("symptom")
        if not isinstance(fallback_symptom, Mapping):
            return False
        if not isinstance(fallback_symptom.get("type"), str) or not isinstance(fallback_symptom.get("domain"), str):
            return False
        if type(fallback_symptom.get("confidence")) is not int:
            return False
        fallback_signals = fallback_symptom.get("signals", [])
        if not isinstance(fallback_signals, list) or any(not isinstance(item, str) for item in fallback_signals):
            return False
        fallback_intent = fallback.get("intent")
        if not isinstance(fallback_intent, Mapping):
            return False
        if not isinstance(fallback_intent.get("type"), str) or not isinstance(fallback_intent.get("operation"), str):
            return False
        if type(fallback_intent.get("confidence")) is not int or type(fallback_intent.get("requires_execution")) is not bool:
            return False
        fallback_hypotheses = fallback.get("hypotheses")
        if not isinstance(fallback_hypotheses, list):
            return False
        for hypothesis in fallback_hypotheses:
            if not isinstance(hypothesis, Mapping):
                return False
            if not isinstance(hypothesis.get("hypothesis_id"), str) or not isinstance(hypothesis.get("title"), str):
                return False
            if type(hypothesis.get("confidence")) is not int:
                return False
            evidence = hypothesis.get("required_evidence", [])
            if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence):
                return False
        return True
