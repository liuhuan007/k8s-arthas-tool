from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult

from .capability_registry import CAPABILITY_SOURCES, SOURCE_PRIORITY, CapabilityOption
from .contracts import ContextBundle, DiagnosisPlan, PlanStep, normalize_security_key


_RISK_PRIORITY = {"low": 0, "medium": 1, "high": 2, "forbidden": 3}

# Role definitions declare capabilities in their own vocabulary (skill /
# mcp_tool / tool), while the registry offers them under gateway sources whose
# source_ids are namespaced by registration id and therefore unknowable to a
# role file. This maps a role source onto the gateway sources that may satisfy
# it; resolution then matches on reference_id, the bare human-readable name,
# which is the same key the cpu_high deterministic path already uses.
_ROLE_SOURCE_TO_REGISTRY = {
    "skill": ("diagnosis_capability",),
    "mcp_tool": ("mcp_tool",),
    "tool": ("platform_tool", "tool_package", "script_template"),
}
_FREE_KEYS = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "inline_script",
        "launch_command",
        "rendered_command",
        "script",
        "script_body",
        "shell",
        "sql",
        "executor",
        "task_definition_draft",
        "tool_result",
    }
)


class DiagnosisPlanner:
    def __init__(self, max_steps: int = 20, min_timeout: int = 1, max_timeout: int = 900):
        self._max_steps = max(1, min(int(max_steps), 100))
        self._min_timeout = max(1, int(min_timeout))
        self._max_timeout = max(self._min_timeout, min(int(max_timeout), 900))

    def build_plan(
        self,
        context: ContextBundle,
        role_results: list[DiagnosisRoleResult],
        capabilities: list[CapabilityOption],
    ) -> DiagnosisPlan:
        if not isinstance(context, ContextBundle):
            raise ValueError("context must be a ContextBundle")
        hypotheses = self._hypotheses(context, role_results)
        all_options = self._options(capabilities)
        options = self._available_options(all_options)
        if self._is_cpu_high(context):
            return self._build_jvm_plan(context, hypotheses, all_options, "cpu_high", "cpu-performance-role")
        symptom = context.problem_analysis.get("symptom")
        kind = symptom.get("type") if isinstance(symptom, Mapping) else None
        if kind in ("memory_oom", "gc_pressure") and context.scope.get("scope_type") == "pod":
            roles = ("memory-oom-role", "jvm-diagnosis-role") if kind == "memory_oom" else ("jvm-diagnosis-role",)
            for role in roles:
                offered = {o.reference_id for o in all_options.values()
                           if o.role_key == role and o.source == "mcp_tool"}
                if {"jvm_dashboard", "jvm_info"} <= offered:
                    return self._build_jvm_plan(context, hypotheses, all_options, kind, role)
        candidates = []
        unbound_requests: list[dict[str, str]] = []
        for result in role_results or []:
            if not isinstance(result, DiagnosisRoleResult) or result.status != "completed":
                continue
            result_hypotheses = [
                key for key in hypotheses if key.startswith(f"{result.role_key}:")
            ]
            default_hypothesis = result_hypotheses[0] if result_hypotheses else next(iter(hypotheses), "")
            for index, request in enumerate(result.capability_requests or []):
                if not isinstance(request, Mapping):
                    continue
                params = request.get("params")
                self._reject_unsafe(params)
                source = str(request.get("source") or "").strip().lower()
                source_id = str(request.get("source_id") or "").strip()
                if not source_id:
                    unbound_requests.append(
                        self._unbound(result.role_key, source, source_id, "missing_source_id")
                    )
                    continue
                option = self._resolve_option(options, source, source_id, result.role_key)
                if option is None:
                    # A role request that cannot bind must be visible. Silently
                    # dropping it produced empty plans with no explanation, which
                    # is why diagnosis sessions stalled at the analysis stage.
                    unbound_requests.append(
                        self._unbound(
                            result.role_key,
                            source,
                            source_id,
                            self._binding_failure_reason(all_options, source, source_id, result.role_key),
                        )
                    )
                    continue
                hypothesis_id = str(request.get("hypothesis_id") or default_hypothesis)
                if hypothesis_id not in hypotheses:
                    continue
                normalized_params = self._validate_params(params, option.parameters_schema)
                action_seed = {
                    "session_id": context.session_id,
                    "scope_key": context.scope_key,
                    "hypothesis_id": hypothesis_id,
                    "role_key": result.role_key,
                    "source": option.source,
                    "source_id": option.source_id,
                    "params": normalized_params,
                }
                action_id = "act-" + hashlib.sha256(
                    json.dumps(action_seed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).hexdigest()[:24]
                plan_step_id = "step-" + action_id[4:]
                timeout = self._authoritative_timeout(option)
                candidates.append(
                    {
                        "hypothesis_id": hypothesis_id,
                        "hypothesis_priority": self._hypothesis_priority(hypotheses[hypothesis_id]),
                        "risk_priority": _RISK_PRIORITY.get(option.risk_level, 99),
                        "source_priority": SOURCE_PRIORITY[option.source],
                        "source_id": option.source_id,
                        "step": PlanStep(
                            action_id=action_id,
                            plan_step_id=plan_step_id,
                            hypothesis_id=hypothesis_id,
                            role_key=result.role_key,
                            execution_source=option.source,
                            source_id=option.source_id,
                            params=normalized_params,
                            risk_level=option.risk_level,
                            requires_confirmation=option.risk_level in {"medium", "high"} or str(option.category).strip().lower() == "remediation",
                            evidence_expectation=self._expectation(option.evidence_expectation),
                            timeout_seconds=timeout,
                            display={
                                "name": option.name,
                                "description": option.description,
                                "category": option.category,
                                "version": option.version,
                                **(
                                    {"intent": str(option.category).strip().lower()}
                                    if str(option.category).strip().lower() in {
                                        "remediation", "recovery_verification",
                                    } else {}
                                ),
                            },
                        ),
                    }
                )

        selection_sources = []
        if not candidates:
            hint_candidates, selection_sources = self._build_context_hint_candidates(
                context,
                hypotheses,
                options,
            )
            candidates.extend(hint_candidates)

        ordered = sorted(
            candidates,
            key=lambda item: (
                -item["hypothesis_priority"],
                item.get("selection_priority", 99),
                item["risk_priority"],
                item["source_priority"],
                item["source_id"],
                item["step"].action_id,
            ),
        )
        unique = []
        seen = set()
        for item in ordered:
            key = item["step"].action_id
            if key in seen:
                continue
            seen.add(key)
            unique.append(item["step"])
            if len(unique) >= self._max_steps:
                break

        plan_seed = {
            "session_id": context.session_id,
            "scope_key": context.scope_key,
            "steps": [step.to_dict() for step in unique],
        }
        plan_id = "plan-" + hashlib.sha256(
            json.dumps(plan_seed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]
        matched_knowledge = self._matched_knowledge_hints(context)
        return DiagnosisPlan(
            plan_id=plan_id,
            session_id=context.session_id,
            scope_key=context.scope_key,
            version=1,
            status="active",
            created_at=datetime.now(timezone.utc).isoformat(),
            steps=unique,
            metadata={
                "step_count": len(unique),
                **({"selection_sources": selection_sources} if selection_sources else {}),
                **({"matched_knowledge": matched_knowledge} if matched_knowledge else {}),
                **(
                    {"unbound_capability_requests": unbound_requests}
                    if unbound_requests
                    else {}
                ),
            },
        )

    @staticmethod
    def _matched_knowledge_hints(context: ContextBundle) -> dict[str, Any]:
        retrieved = context.retrieved_context if isinstance(context.retrieved_context, Mapping) else {}
        playbooks = str(retrieved.get("playbooks") or "").strip()
        cases = retrieved.get("episodic_cases") if isinstance(retrieved.get("episodic_cases"), list) else []
        matched: dict[str, Any] = {}
        if playbooks:
            matched["has_playbooks"] = True
            matched["playbook_preview"] = playbooks[:240]
        if cases:
            matched["episodic_case_count"] = len(cases)
            matched["top_case_titles"] = [
                str(c.get("title") or c.get("case_id") or "")[:120]
                for c in cases[:3]
                if isinstance(c, Mapping)
            ]
        return matched

    @staticmethod
    def _registry_sources(source: str) -> tuple[str, ...]:
        if source in CAPABILITY_SOURCES:
            return (source,)
        return _ROLE_SOURCE_TO_REGISTRY.get(source, ())

    @classmethod
    def _matching_candidates(
        cls,
        options: Mapping[tuple, CapabilityOption],
        source: str,
        source_id: str,
        role_key: str,
    ) -> list[CapabilityOption]:
        registry_sources = cls._registry_sources(source)
        matches = []
        for candidate in options.values():
            if candidate.role_key != role_key or candidate.source not in registry_sources:
                continue
            if source not in CAPABILITY_SOURCES and candidate.reference_type != source:
                continue
            identifiers = {candidate.reference_id, f"{candidate.source}:{candidate.source_id}"}
            if source in CAPABILITY_SOURCES:
                identifiers.add(candidate.source_id)
            if source_id in identifiers:
                matches.append(candidate)
        return sorted(matches, key=lambda candidate: candidate.source_id)

    @staticmethod
    def _is_usable(option: CapabilityOption) -> bool:
        return option.available and option.scope_allowed and option.risk_level != "forbidden"

    @classmethod
    def _resolve_option(
        cls,
        options: Mapping[tuple, CapabilityOption],
        source: str,
        source_id: str,
        role_key: str,
    ) -> CapabilityOption | None:
        matches = [
            candidate
            for candidate in cls._matching_candidates(options, source, source_id, role_key)
            if cls._is_usable(candidate)
        ]
        return matches[0] if len(matches) == 1 else None

    @classmethod
    def _candidate_failure_reason(cls, candidates: list[CapabilityOption]) -> str:
        usable = [candidate for candidate in candidates if cls._is_usable(candidate)]
        if len(usable) > 1:
            return "ambiguous_capability_reference"
        if len(usable) == 1:
            return ""
        if len(candidates) > 1:
            return "ambiguous_capability_reference"
        if not candidates:
            return ""
        candidate = candidates[0]
        if not candidate.available:
            reason_code = candidate.unavailable_reason.get("code")
            return str(reason_code) if reason_code else "capability_unavailable"
        if not candidate.scope_allowed:
            return "scope_not_supported"
        if candidate.risk_level == "forbidden":
            return "capability_forbidden"
        return ""

    @staticmethod
    def _unbound(role_key: str, source: str, source_id: str, reason: str) -> dict[str, str]:
        return {
            "role_key": role_key,
            "source": source,
            "source_id": source_id,
            "reason": reason,
        }

    @classmethod
    def _binding_failure_reason(
        cls,
        options: Mapping[tuple, CapabilityOption],
        source: str,
        source_id: str,
        role_key: str,
    ) -> str:
        if not cls._registry_sources(source):
            return "unknown_source_namespace"
        candidates = cls._matching_candidates(options, source, source_id, role_key)
        candidate_reason = cls._candidate_failure_reason(candidates)
        if candidate_reason:
            return candidate_reason
        if candidates:
            return ""
        same_reference = [
            candidate
            for candidate in options.values()
            if candidate.reference_id == source_id and candidate.role_key == role_key
        ]
        if not same_reference:
            return "capability_not_offered_to_role"
        return "source_namespace_mismatch:" + ",".join(
            sorted({candidate.source for candidate in same_reference})
        )

    def _build_context_hint_candidates(
        self,
        context: ContextBundle,
        hypotheses: Mapping[str, Mapping[str, Any]],
        available_options: Mapping[tuple[str, str, str], CapabilityOption],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        analysis = context.problem_analysis if isinstance(context.problem_analysis, Mapping) else {}
        ontology_hints = analysis.get("capability_refs")
        if not isinstance(ontology_hints, (list, tuple)):
            ontology_hints = []
        retrieved = context.retrieved_context if isinstance(context.retrieved_context, Mapping) else {}
        ontology_source = "ontology"
        if not ontology_hints:
            ontology_hints = self._graph_capability_hints(retrieved.get("ontology_graph"))
            ontology_source = "ontology_graph"
        memory_refs = retrieved.get("skill_refs")
        if not isinstance(memory_refs, (list, tuple)):
            memory_refs = []
        memory_refs = [str(item).strip() for item in memory_refs if str(item).strip()]
        hypothesis_id = next(iter(hypotheses), "h1")
        candidates = []
        selection_sources = []
        seen = set()

        def add_option(option: CapabilityOption, source: str, hint: Mapping[str, Any] | None = None):
            if option.source_id in seen:
                return
            params = hint.get("params", {}) if isinstance(hint, Mapping) else {}
            try:
                normalized_params = self._validate_params(params, option.parameters_schema)
            except ValueError:
                return
            role_key = option.role_key or "diagnosis-orchestrator-role"
            action_seed = {
                "session_id": context.session_id,
                "scope_key": context.scope_key,
                "hypothesis_id": hypothesis_id,
                "role_key": role_key,
                "source": option.source,
                "source_id": option.source_id,
                "params": normalized_params,
            }
            action_id = "act-" + hashlib.sha256(
                json.dumps(action_seed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
            step = PlanStep(
                action_id=action_id,
                plan_step_id="step-" + action_id[4:],
                hypothesis_id=hypothesis_id,
                role_key=role_key,
                execution_source=option.source,
                source_id=option.source_id,
                params=normalized_params,
                risk_level=option.risk_level,
                requires_confirmation=option.risk_level in {"medium", "high"} or str(option.category).strip().lower() == "remediation",
                evidence_expectation=self._expectation(
                    (hint or {}).get("evidence_expectation") or option.evidence_expectation
                ),
                timeout_seconds=self._authoritative_timeout(option),
                display={
                    "name": option.name,
                    "description": option.description,
                    "category": option.category,
                    "version": option.version,
                },
            )
            seen.add(option.source_id)
            candidates.append(
                {
                    "hypothesis_id": hypothesis_id,
                    "hypothesis_priority": self._hypothesis_priority(hypotheses[hypothesis_id]),
                    "selection_priority": 0 if source in {"ontology", "ontology_graph"} else 1,
                    "risk_priority": _RISK_PRIORITY.get(option.risk_level, 99),
                    "source_priority": SOURCE_PRIORITY[option.source],
                    "source_id": option.source_id,
                    "step": step,
                }
            )
            selection_sources.append(source)

        options = sorted(
            available_options.values(),
            key=lambda option: (SOURCE_PRIORITY.get(option.source, 99), option.source_id),
        )
        for hint in ontology_hints:
            if not isinstance(hint, Mapping):
                continue
            source = str(hint.get("source") or "").strip().lower()
            reference_id = str(hint.get("reference_id") or "").strip()
            if not source or not reference_id:
                continue
            for option in options:
                if option.source != source:
                    continue
                if option.reference_id != reference_id and option.source_id != reference_id:
                    continue
                add_option(option, ontology_source, hint)
                break

        for reference_id in memory_refs:
            for option in options:
                if option.reference_type != "skill":
                    continue
                if option.reference_id != reference_id and option.name != reference_id:
                    continue
                add_option(option, "service_memory")
                break
        return candidates, selection_sources

    @staticmethod
    def _graph_capability_hints(graph: Any) -> list[dict[str, Any]]:
        if not isinstance(graph, Mapping):
            return []
        nodes = {
            str(node.get("id")): node
            for node in graph.get("nodes", [])
            if isinstance(node, Mapping) and node.get("id")
        }
        hints = []
        seen = set()
        edges = graph.get("edges", ())
        if not isinstance(edges, (list, tuple)):
            edges = ()
        for edge in edges:
            if not isinstance(edge, Mapping) or edge.get("relation") != "can_use":
                continue
            target_id = str(edge.get("target") or "")
            node = nodes.get(target_id)
            attributes = node.get("attributes") if isinstance(node, Mapping) else {}
            if not isinstance(attributes, Mapping):
                continue
            source = str(attributes.get("source") or "").strip().lower()
            reference_id = str(attributes.get("reference_id") or "").strip()
            if not source or not reference_id or (source, reference_id) in seen:
                continue
            seen.add((source, reference_id))
            hint = {
                "source": source,
                "reference_id": reference_id,
            }
            for key in ("evidence_expectation", "risk_level"):
                if attributes.get(key):
                    hint[key] = attributes[key]
            hints.append(hint)
        return hints[:50]

    def _build_jvm_plan(
        self,
        context: ContextBundle,
        hypotheses: Mapping[str, Mapping[str, Any]],
        available_options: Mapping[tuple[str, str, str], CapabilityOption],
        kind: str,
        role: str,
    ) -> DiagnosisPlan:
        contracts = (
            ("cpu.jvm_overview", "jvm_dashboard", "low", False, "jvm_overview", {"refresh_count": 1}),
            ("cpu.thread_top", "thread_top", "low", False, "top_cpu_threads", {"count": 10}),
            ("cpu.thread_stack", "thread_stack", "low", False, "thread_stacks", {"count": 10}),
            ("cpu.jvm_info", "jvm_info", "low", False, "gc_summary", {}),
            ("cpu.profiler", "profiler_cpu", "medium", True, "cpu_profile", {"duration": 30, "event": "cpu"}),
        )
        hypothesis_id = next(iter(hypotheses), kind)
        if kind == "cpu_high":
            if "business_thread_hotspot" in hypotheses:
                hypothesis_id = "business_thread_hotspot"
        else:
            prefix = "memory" if kind == "memory_oom" else "gc"
            order = (0, 3) if kind == "memory_oom" else (3, 0)
            contracts = tuple((contracts[i][0].replace("cpu.", prefix + "."), *contracts[i][1:])
                              for i in order)[:self._max_steps]
        steps = []
        need_actions = []
        for plan_step_id, reference_id, expected_risk, requires_confirmation, evidence, params in contracts:
            matching = sorted(
                (
                    option
                    for option in available_options.values()
                    if option.source == "mcp_tool"
                    and option.role_key == role
                    and option.reference_id == reference_id
                ),
                key=lambda option: option.source_id,
            )
            usable = [option for option in matching if self._is_usable(option)]
            option = usable[0] if len(usable) == 1 else None
            if option is None:
                reason_code = self._candidate_failure_reason(matching) or "capability_unavailable"
                need_actions.append(
                    {"capability_id": reference_id, "reason_code": reason_code}
                )
                source_id = matching[0].source_id if len(matching) == 1 else reference_id
                normalized_params = dict(params)
                timeout = 60
                display = {
                    "name": reference_id,
                    "description": "required JVM diagnostic capability is unavailable",
                    "category": "cpu_diagnosis" if kind == "cpu_high" else "jvm_diagnosis",
                    "version": "",
                }
                execution_state = "blocked"
                blocking_reason_code = reason_code
            elif option.risk_level != expected_risk:
                reason_code = "risk_policy_conflict"
                need_actions.append(
                    {"capability_id": reference_id, "reason_code": reason_code}
                )
                source_id = option.source_id
                normalized_params = dict(params)
                timeout = self._authoritative_timeout(option)
                display = {
                    "name": option.name,
                    "description": option.description,
                    "category": option.category,
                    "version": option.version,
                }
                execution_state = "blocked"
                blocking_reason_code = reason_code
            else:
                source_id = option.source_id
                normalized_params = self._validate_params(params, option.parameters_schema)
                timeout = self._authoritative_timeout(option)
                display = {
                    "name": option.name,
                    "description": option.description,
                    "category": option.category,
                    "version": option.version,
                }
                execution_state = "ready"
                blocking_reason_code = ""
            action_seed = {
                "session_id": context.session_id,
                "scope_key": context.scope_key,
                "hypothesis_id": hypothesis_id,
                "role_key": role,
                "source": "mcp_tool",
                "source_id": source_id,
                "params": normalized_params,
            }
            action_id = "act-" + hashlib.sha256(
                json.dumps(action_seed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
            steps.append(
                PlanStep(
                    action_id=action_id,
                    plan_step_id=plan_step_id,
                    hypothesis_id=hypothesis_id,
                    role_key=role,
                    execution_source="mcp_tool",
                    source_id=source_id,
                    params=normalized_params,
                    risk_level=expected_risk,
                    requires_confirmation=requires_confirmation,
                    evidence_expectation=(evidence,),
                    timeout_seconds=timeout,
                    execution_state=execution_state,
                    blocking_reason_code=blocking_reason_code,
                    display=display,
                )
            )
        plan_seed = {
            "session_id": context.session_id,
            "scope_key": context.scope_key,
            "steps": [step.to_dict() for step in steps],
        }
        plan_id = "plan-" + hashlib.sha256(
            json.dumps(plan_seed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]
        return DiagnosisPlan(
            plan_id=plan_id,
            session_id=context.session_id,
            scope_key=context.scope_key,
            version=1,
            status="active",
            created_at=datetime.now(timezone.utc).isoformat(),
            steps=steps,
            metadata={"step_count": len(steps), "need_actions": need_actions},
        )

    @staticmethod
    def _is_cpu_high(context: ContextBundle) -> bool:
        analysis = context.problem_analysis
        if not isinstance(analysis, Mapping):
            return False
        symptom = analysis.get("symptom")
        return isinstance(symptom, Mapping) and str(symptom.get("type") or "").strip().lower() == "cpu_high"

    def _options(self, capabilities: list[CapabilityOption]) -> dict[tuple[str, str, str], CapabilityOption]:
        options = {}
        for option in capabilities or []:
            if not isinstance(option, CapabilityOption):
                continue
            if option.source not in CAPABILITY_SOURCES:
                continue
            key = (option.source, option.source_id, option.role_key)
            options.setdefault(key, option)
        return options

    @classmethod
    def _available_options(
        cls,
        options: Mapping[tuple, CapabilityOption],
    ) -> dict[tuple, CapabilityOption]:
        return {key: option for key, option in options.items() if cls._is_usable(option)}

    def _hypotheses(self, context: ContextBundle, results: list[DiagnosisRoleResult]) -> dict[str, dict[str, Any]]:
        raw = context.problem_analysis.get("hypotheses")
        hypotheses = {}
        if isinstance(raw, (list, tuple)):
            for index, item in enumerate(raw, 1):
                if not isinstance(item, Mapping):
                    continue
                hypothesis_id = str(item.get("hypothesis_id") or f"h{index}")
                hypotheses[hypothesis_id] = {
                    "hypothesis_id": hypothesis_id,
                    "title": str(item.get("title") or "")[:240],
                    "confidence": self._number(item.get("confidence"), 0),
                }
        if hypotheses:
            return hypotheses
        for result in results or []:
            if not isinstance(result, DiagnosisRoleResult):
                continue
            for index, item in enumerate(result.hypotheses or [], 1):
                if not isinstance(item, Mapping):
                    continue
                hypothesis_id = f"{result.role_key}:h{index}"
                hypotheses[hypothesis_id] = {
                    "hypothesis_id": hypothesis_id,
                    "title": str(item.get("title") or "")[:240],
                    "confidence": self._number(item.get("confidence"), 0),
                }
        return hypotheses

    def _validate_params(self, params: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(params, Mapping):
            raise ValueError("capability params must be an object")
        params = dict(params)
        self._validate_value(params, schema or {"type": "object", "additionalProperties": False}, "params")
        return json.loads(json.dumps(params, ensure_ascii=False, sort_keys=True))

    def _validate_value(self, value: Any, schema: Mapping[str, Any], path: str) -> None:
        if not isinstance(schema, Mapping):
            raise ValueError(f"{path} has an invalid capability schema")
        self._validate_combinators(value, schema, path)
        expected = schema.get("type")
        if expected is not None:
            expected_types = self._schema_types(expected, path)
            if not any(self._matches_type(value, type_name) for type_name in expected_types):
                expected_label = ", ".join(expected_types)
                raise ValueError(f"{path} must be of type {expected_label}")
        elif not self._is_json_value(value):
            raise ValueError(f"{path} contains an unsupported value")

        if "enum" in schema:
            enum = schema["enum"]
            if not isinstance(enum, (list, tuple)) or not enum:
                raise ValueError(f"{path}.enum is invalid")
            if not any(self._json_equal(value, candidate) for candidate in enum):
                raise ValueError(f"{path} is not an allowed value from enum")
        if "const" in schema and not self._json_equal(value, schema["const"]):
            raise ValueError(f"{path} does not match const")

        if self._matches_type(value, "object"):
            if not isinstance(value, dict):
                raise ValueError(f"{path} must be an object")
            properties = schema.get("properties", {})
            if not isinstance(properties, Mapping):
                raise ValueError(f"{path}.properties is invalid")
            for property_name, property_schema in properties.items():
                if not isinstance(property_name, str) or not isinstance(property_schema, Mapping):
                    raise ValueError(f"{path}.properties contains an invalid schema")
            required = schema.get("required", [])
            if not isinstance(required, (list, tuple)) or any(
                not isinstance(key, str) or not key for key in required
            ) or len(set(required)) != len(required):
                raise ValueError(f"{path}.required is invalid")
            for key in required:
                if key not in value:
                    raise ValueError(f"{path}.{key} is required")
            additional = schema.get("additionalProperties", False)
            if not isinstance(additional, (bool, Mapping)):
                raise ValueError(f"{path}.additionalProperties is invalid")
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError(f"{path} contains an invalid parameter name")
                if key not in properties and additional is False:
                    raise ValueError(f"{path}.{key} is not allowed")
                if key in properties:
                    self._validate_value(child, properties[key], f"{path}.{key}")
                elif isinstance(additional, Mapping):
                    self._validate_value(child, additional, f"{path}.{key}")
            return
        if self._matches_type(value, "array"):
            if not isinstance(value, list):
                raise ValueError(f"{path} must be an array")
            self._validate_integer_constraint(schema, "minItems", path, minimum=0)
            self._validate_integer_constraint(schema, "maxItems", path, minimum=0)
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise ValueError(f"{path} violates minItems")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise ValueError(f"{path} violates maxItems")
            if schema.get("uniqueItems") is not None and not isinstance(schema.get("uniqueItems"), bool):
                raise ValueError(f"{path}.uniqueItems is invalid")
            if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value}) != len(value):
                raise ValueError(f"{path} violates uniqueItems")
            items = schema.get("items")
            if isinstance(items, Mapping):
                for index, item in enumerate(value):
                    self._validate_value(item, items, f"{path}[{index}]")
            elif items is not None:
                raise ValueError(f"{path}.items is invalid")
            return
        if self._matches_type(value, "string"):
            self._validate_integer_constraint(schema, "minLength", path, minimum=0)
            self._validate_integer_constraint(schema, "maxLength", path, minimum=0)
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise ValueError(f"{path} violates minLength")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise ValueError(f"{path} violates maxLength")
            if "pattern" in schema:
                pattern = schema["pattern"]
                if not isinstance(pattern, str):
                    raise ValueError(f"{path}.pattern is invalid")
                try:
                    matched = re.search(pattern, value)
                except re.error as exc:
                    raise ValueError(f"{path}.pattern is invalid") from exc
                if matched is None:
                    raise ValueError(f"{path} violates pattern")
            return
        if self._matches_type(value, "number") or self._matches_type(value, "integer"):
            self._validate_numeric_constraints(value, schema, path)

    def _validate_combinators(self, value: Any, schema: Mapping[str, Any], path: str) -> None:
        for keyword in ("allOf", "anyOf", "oneOf"):
            if keyword not in schema:
                continue
            variants = schema[keyword]
            if not isinstance(variants, (list, tuple)) or not variants:
                raise ValueError(f"{path}.{keyword} is invalid")
            matches = 0
            errors = []
            for variant in variants:
                if not isinstance(variant, Mapping):
                    raise ValueError(f"{path}.{keyword} contains an invalid schema")
                try:
                    self._validate_value(value, variant, path)
                    matches += 1
                except ValueError as exc:
                    errors.append(exc)
            if keyword == "allOf" and matches != len(variants):
                raise ValueError(f"{path} does not match allOf") from errors[0] if errors else None
            if keyword == "anyOf" and matches == 0:
                raise ValueError(f"{path} does not match anyOf") from errors[0] if errors else None
            if keyword == "oneOf" and matches != 1:
                raise ValueError(f"{path} does not match oneOf")
        if "not" in schema:
            nested = schema["not"]
            if not isinstance(nested, Mapping):
                raise ValueError(f"{path}.not is invalid")
            try:
                self._validate_value(value, nested, path)
            except ValueError:
                pass
            else:
                raise ValueError(f"{path} matches forbidden schema")

    @staticmethod
    def _schema_types(expected: Any, path: str) -> tuple[str, ...]:
        valid_types = {"object", "array", "string", "number", "integer", "boolean", "null"}
        if isinstance(expected, str):
            expected_types = (expected,)
        elif isinstance(expected, (list, tuple)) and expected:
            expected_types = tuple(expected)
        else:
            raise ValueError(f"{path}.type is invalid")
        if any(type(item) is not str or item not in valid_types for item in expected_types):
            raise ValueError(f"{path}.type is invalid")
        if len(set(expected_types)) != len(expected_types):
            raise ValueError(f"{path}.type contains duplicates")
        return expected_types

    @staticmethod
    def _matches_type(value: Any, expected: str) -> bool:
        if expected == "object":
            return type(value) is dict
        if expected == "array":
            return type(value) is list
        if expected == "string":
            return isinstance(value, str)
        if expected == "integer":
            return type(value) is int
        if expected == "number":
            return type(value) in {int, float} and math.isfinite(value)
        if expected == "boolean":
            return type(value) is bool
        if expected == "null":
            return value is None
        return False

    @classmethod
    def _is_json_value(cls, value: Any) -> bool:
        if value is None or isinstance(value, (str, bool, int)):
            return True
        if isinstance(value, float):
            return math.isfinite(value)
        if type(value) is list:
            return all(cls._is_json_value(item) for item in value)
        if type(value) is dict:
            return all(isinstance(key, str) and cls._is_json_value(item) for key, item in value.items())
        return False

    @staticmethod
    def _json_equal(left: Any, right: Any) -> bool:
        if type(left) in {int, float} and type(right) in {int, float}:
            return not isinstance(left, bool) and not isinstance(right, bool) and left == right
        return type(left) is type(right) and left == right

    @staticmethod
    def _validate_integer_constraint(
        schema: Mapping[str, Any],
        keyword: str,
        path: str,
        minimum: int,
    ) -> None:
        if keyword not in schema:
            return
        value = schema[keyword]
        if type(value) is not int or value < minimum:
            raise ValueError(f"{path}.{keyword} is invalid")

    def _validate_numeric_constraints(self, value: Any, schema: Mapping[str, Any], path: str) -> None:
        for keyword in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"):
            if keyword not in schema:
                continue
            constraint = schema[keyword]
            if keyword.startswith("exclusive") and isinstance(constraint, bool):
                if constraint and keyword[9:].lower() not in schema:
                    raise ValueError(f"{path}.{keyword} is invalid")
                continue
            if isinstance(constraint, bool) or not isinstance(constraint, (int, float)) or not math.isfinite(constraint):
                raise ValueError(f"{path}.{keyword} is invalid")
            if keyword == "minimum" and value < constraint:
                raise ValueError(f"{path} violates minimum")
            if keyword == "maximum" and value > constraint:
                raise ValueError(f"{path} violates maximum")
            if keyword == "exclusiveMinimum" and value <= constraint:
                raise ValueError(f"{path} violates exclusiveMinimum")
            if keyword == "exclusiveMaximum" and value >= constraint:
                raise ValueError(f"{path} violates exclusiveMaximum")
            if keyword == "multipleOf":
                try:
                    divisor = Decimal(str(constraint))
                    remainder = Decimal(str(value)) % divisor
                except (InvalidOperation, ZeroDivisionError) as exc:
                    raise ValueError(f"{path}.multipleOf is invalid") from exc
                if divisor <= 0 or remainder != 0:
                    raise ValueError(f"{path} violates multipleOf")
        if schema.get("exclusiveMinimum") is True and value <= schema["minimum"]:
            raise ValueError(f"{path} violates exclusiveMinimum")
        if schema.get("exclusiveMaximum") is True and value >= schema["maximum"]:
            raise ValueError(f"{path} violates exclusiveMaximum")

    def _reject_unsafe(self, value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = normalize_security_key(key)
                if normalized in _FREE_KEYS or set(normalized.split("_")) & {
                    "command",
                    "script",
                    "shell",
                    "sql",
                    "executor",
                    "token",
                    "secret",
                    "password",
                    "credential",
                    "authorization",
                    "cookie",
                    "result",
                    "results",
                    "stdout",
                    "stderr",
                    "draft",
                    "live",
                }:
                    raise ValueError(f"unsafe capability parameter key: {key}")
                self._reject_unsafe(child)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._reject_unsafe(item)

    def _authoritative_timeout(self, option: CapabilityOption) -> int:
        raw = getattr(option, "timeout_seconds", None)
        if raw in (None, ""):
            snapshot = getattr(option, "source_snapshot", {})
            if isinstance(snapshot, Mapping):
                raw = snapshot.get("timeout_seconds") or snapshot.get("timeout")
        if raw in (None, ""):
            raw = 60
        try:
            timeout = int(raw)
        except (TypeError, ValueError):
            timeout = 60
        return max(self._min_timeout, min(timeout, self._max_timeout))

    @staticmethod
    def _expectation(value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            return (value.strip(),) if value.strip() else ()
        if isinstance(value, (list, tuple)):
            return tuple(str(item).strip() for item in value if str(item).strip())
        return ()

    @staticmethod
    def _hypothesis_priority(value: Mapping[str, Any]) -> float:
        return DiagnosisPlanner._number(value.get("confidence"), 0)

    @staticmethod
    def _number(value: Any, default: float) -> float:
        if isinstance(value, bool):
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default


def validate_capability_params(params: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    return DiagnosisPlanner()._validate_params(params, schema)
