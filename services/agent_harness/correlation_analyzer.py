from __future__ import annotations

import json
from collections import defaultdict
from types import MappingProxyType
from typing import Any, Mapping

from services.evidence_parsers.cpu_profile import (
    MIN_HOTSPOT_SAMPLES, MIN_HOTSPOT_SELF_PERCENT, headline_hotspot_share, is_unresolved_frame,
)

from .contracts import (
    CorrelationResult,
    CorrelationStatement,
    Evidence,
    Hypothesis,
    sanitize_problem_text,
)


_INACTIVE_STATUSES = {"failed", "cancelled", "unavailable", "corrupt"}
_SNAPSHOT_TYPES = {"metric_snapshot", "pod_snapshot", "node_snapshot"}
_FACT_SNAPSHOT_KEYS = {
    "scope_type",
    "cluster_name",
    "namespace",
    "service_name",
    "workload_kind",
    "workload_name",
    "pod_name",
    "pod_uid",
    "container_name",
    "node_name",
    "incident_id",
    "connection_id",
    "status",
    "object_kind",
    "object_name",
    "event_uid",
}
_NON_FACT_ATTRIBUTE_KEYS = {
    "note",
    "text",
    "message",
    "description",
    "title",
    "summary",
    "analysis",
    "inference",
    "hypothesis",
    "model",
    "reasoning",
    "metadata",
    "supports",
    "contradicts",
    "artifact",
    "artifacts",
    "artifact_refs",
    "path",
    "file_path",
    "log_path",
    "external_ref",
    # collection-run metadata: describes how the evidence was gathered, not the target
    "duration",
    "task",
    "execution",
}


def _text(value: Any, limit: int = 500) -> str:
    return sanitize_problem_text(str(value or ""))[:limit]


def _as_evidence(value: Any) -> Evidence:
    if isinstance(value, Evidence):
        return value
    if isinstance(value, Mapping):
        return Evidence.from_dict(value)
    raise ValueError("evidence must be a typed Evidence record")


def _resolve_hypothesis_alias(data: dict[str, Any], names: tuple[str, ...], name: str, default: Any) -> Any:
    values = [data[key] for key in names if key in data and data[key] is not None]
    if not values:
        return default
    first = values[0]
    if any(type(value) is not type(first) or value != first for value in values[1:]):
        raise ValueError(f"{name} aliases conflict")
    return first


def _normalize_hypothesis_sequence(value: Any, name: str) -> tuple[str, ...]:
    if type(value) is str:
        values = (value,)
    elif type(value) in {list, tuple, set}:
        values = tuple(value)
    else:
        raise ValueError(f"{name} must be an array or text")
    if any(type(item) is not str for item in values):
        raise ValueError(f"{name} entries must be text")
    return tuple(sorted({item.strip() for item in values if item.strip()}))


def _as_hypothesis(value: Any, index: int) -> dict[str, Any]:
    if isinstance(value, Hypothesis):
        data = value.to_dict()
    elif type(value) is dict:
        data = dict(value)
    else:
        raise ValueError("hypothesis must be an object")
    hypothesis_id = _resolve_hypothesis_alias(data, ("hypothesis_id", "id"), "hypothesis_id", f"h{index}")
    if type(hypothesis_id) is not str:
        raise ValueError("hypothesis_id must be text")
    hypothesis_id = hypothesis_id.strip()
    if not hypothesis_id:
        raise ValueError("hypothesis_id is required")
    required = _resolve_hypothesis_alias(
        data, ("required_evidence", "required_types"), "required_evidence", ()
    )
    sources = data.get("required_sources", ())
    required_values = _normalize_hypothesis_sequence(required, "required_evidence")
    source_values = _normalize_hypothesis_sequence(sources, "required_sources")
    title = _resolve_hypothesis_alias(data, ("title", "name"), "title", hypothesis_id)
    if type(title) is not str:
        raise ValueError("title must be text")
    target = _resolve_hypothesis_alias(data, ("target_snapshot", "target"), "target", {})
    if type(target) is not dict:
        raise ValueError("target must be an object")
    time_range = data.get("time_range", {})
    if type(time_range) is not dict:
        raise ValueError("time_range must be an object")
    return {
        "hypothesis_id": hypothesis_id,
        "title": _text(title),
        "required_evidence": tuple(item.lower() for item in required_values),
        "required_sources": source_values,
        "scope_key": data.get("scope_key", "").strip() if type(data.get("scope_key", "")) is str else "",
        "target_snapshot": dict(target),
        "time_range": dict(time_range),
    }


def _type_matches(evidence_type: str, expected: str) -> bool:
    expected = expected.lower().strip()
    if expected in {"snapshot", "metrics", "metric"}:
        return evidence_type in _SNAPSHOT_TYPES
    if expected in {"artifact", "file"}:
        return evidence_type in {
            "file_artifact", "profiler_artifact", "cpu_profile_facts", "gc_log_facts",
            "heap_facts", "thread_dump_facts", "jfr", "heapdump", "thread_dump",
        }
    if expected in {"log", "logs"}:
        return evidence_type in {"application_log", "container_log"}
    return evidence_type == expected or expected in evidence_type


def _scope_key(evidence: Evidence) -> str:
    scope = evidence.scope_snapshot
    if scope.get("scope_key"):
        return str(scope["scope_key"])
    fields = [
        str(scope.get("scope_type") or ""),
        str(scope.get("cluster_name") or ""),
        str(scope.get("namespace") or ""),
        str(scope.get("service_name") or scope.get("pod_name") or scope.get("node_name") or ""),
    ]
    return ":".join(fields).rstrip(":")


def _thaw_json_value(value: Any) -> Any:
    if type(value) in {str, int, float, bool, type(None)}:
        return value
    if type(value) is MappingProxyType:
        raise ValueError("plain JSON containers are required")
    if type(value) is dict:
        result = {}
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("plain JSON object keys are required")
            result[key] = _thaw_json_value(child)
        return result
    if type(value) in {tuple, list}:
        return [_thaw_json_value(child) for child in value]
    if isinstance(value, (Mapping, tuple, list)):
        raise ValueError("plain JSON containers are required")
    raise ValueError("plain JSON values are required")


def _flatten_plain(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if type(value) is dict:
        items = []
        for key in sorted(value):
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            items.extend(_flatten_plain(value[key], child_prefix))
        return items
    if type(value) is list:
        return [(prefix, json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))]
    return [(prefix, value)]


def _flatten(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    return _flatten_plain(_thaw_json_value(value), prefix)


def _value_text(value: Any) -> str:
    thawed = _thaw_json_value(value)
    if type(thawed) is str:
        return thawed
    return json.dumps(thawed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _compatible_target(evidence: Evidence, hypothesis: Mapping[str, Any]) -> bool:
    expected = hypothesis.get("target_snapshot") or {}
    if not expected:
        return True
    target = evidence.target_snapshot
    return all(target.get(key) == value for key, value in expected.items())


def _compatible_time(evidence: Evidence, hypothesis: Mapping[str, Any]) -> bool:
    expected = hypothesis.get("time_range") or {}
    if not expected:
        return True
    try:
        return not (
            evidence.time_range["end"] < str(expected["start"])
            or evidence.time_range["start"] > str(expected["end"])
        )
    except (KeyError, TypeError):
        return False


def _candidate(evidence: Evidence, hypothesis: Mapping[str, Any]) -> bool:
    hypothesis_id = hypothesis["hypothesis_id"]
    if evidence.hypothesis_id and evidence.hypothesis_id != hypothesis_id:
        return False
    required_types = hypothesis["required_evidence"]
    if required_types and not any(_type_matches(evidence.evidence_type, item) for item in required_types):
        return False
    required_sources = hypothesis["required_sources"]
    if required_sources and evidence.source not in required_sources:
        return False
    if hypothesis.get("scope_key") and _scope_key(evidence) != hypothesis["scope_key"]:
        return False
    return _compatible_target(evidence, hypothesis) and _compatible_time(evidence, hypothesis)


def _contradicts(evidence: Evidence) -> bool:
    if evidence.status in _INACTIVE_STATUSES:
        return False
    attributes = evidence.attributes
    if attributes.get("contradicts") is True or attributes.get("supports") is False:
        return True
    values = attributes.get("contradicts_hypotheses") or ()
    return isinstance(values, (list, tuple, set)) and bool(values)


def _supports(evidence: Evidence) -> bool:
    if evidence.status in _INACTIVE_STATUSES:
        return False
    if _contradicts(evidence):
        return False
    if evidence.attributes.get("supports") is False:
        return False
    return True


# A hypothesis whose claim is a specific observation needs evidence that actually shows it.
# Evidence types outside the rule cannot observe the claim: a successful collection proves
# nothing either way (context such as JVM/GC summaries stays a fact, never a support).
# Each observing source is gated by the share its own measurement must reach: a thread's
# CPU% from thread sampling, and the top method's share of samples from a CPU profile
# (an idle pod yields a flat profile led by the dynamic linker at single digits).
# The profile gate also requires the top method to be application code: a native library
# path (/lib/ld-musl-x86_64.so.1) or a JVM runtime frame (GC/JIT compiler threads) can
# dominate an idle profile without any business method being hot.
_HOT_THREAD_CPU_PERCENT = 10.0
_NATIVE_FRAME_PREFIXES = ("/lib/", "/usr/lib/", "/opt/")
_NATIVE_FRAME_SUFFIXES = (".so", ".so.1", ".dylib", ".dll")
_JVM_RUNTIME_FRAME_PREFIXES = ("GC Thread", "G1 ", "C2 Compiler", "C1 Compiler", "VM Thread", "JIT ", "CompilerTh", "Sweeper", "Reference Handler")
_OBSERVATION_THRESHOLDS = {
    "thread_deadlock": {"thread_dump_facts": ("headline_deadlock_count", 1)},
    # CPU-only plans can name the hypothesis directly without a thread sampling step.
    "hypothesis-cpu": {
        "cpu_profile": ("headline_top_self_percent", MIN_HOTSPOT_SELF_PERCENT, "headline_top_self_method"),
    },
    "business_thread_hotspot": {
        "top_cpu_threads": ("headline_top_thread_cpu_percent", _HOT_THREAD_CPU_PERCENT),
        "thread_stacks": ("headline_top_thread_cpu_percent", _HOT_THREAD_CPU_PERCENT),
        "cpu_profile": ("headline_top_self_percent", MIN_HOTSPOT_SELF_PERCENT, "headline_top_self_method"),
    },
}
# Required types that provide context but cannot observe any specific claim. Once collected
# they are facts; they are neither support nor "missing".
_CONTEXT_EVIDENCE_TYPES = frozenset({"jvm_overview", "gc_summary", "jvm_info"})


def _is_non_business_frame(method: str) -> bool:
    name = method.strip()
    if name.startswith(_NATIVE_FRAME_PREFIXES) or name.endswith(_NATIVE_FRAME_SUFFIXES):
        return True
    return any(name.startswith(prefix) for prefix in _JVM_RUNTIME_FRAME_PREFIXES)


def enough_cpu_samples(item: Evidence) -> bool:
    count = item.attributes.get("headline_total_samples")
    return type(count) is int and count >= MIN_HOTSPOT_SAMPLES


def unresolved_cpu_top_frame(item: Evidence) -> bool:
    method = item.attributes.get("headline_top_self_method")
    return isinstance(method, str) and is_unresolved_frame(method)


def unverified_cpu_hotspot_share(item: Evidence) -> bool:
    percent = item.attributes.get("headline_top_self_percent")
    return (type(percent) in (int, float) and percent >= MIN_HOTSPOT_SELF_PERCENT
            and not headline_hotspot_share(item.attributes))


def _observes_claim(evidence: Evidence, hypothesis: Mapping[str, Any]) -> bool:
    rules = _OBSERVATION_THRESHOLDS.get(hypothesis["hypothesis_id"])
    if rules is None:
        return evidence.attributes.get("supports") is True and evidence.hypothesis_id == hypothesis["hypothesis_id"]
    rule = rules.get(evidence.evidence_type)
    if rule is None:
        return False
    attribute, threshold = rule[0], rule[1]
    value = evidence.attributes.get(attribute)
    if type(value) not in {int, float}:
        return False
    if attribute == "headline_deadlock_count":
        return type(value) is int and value >= threshold
    if not threshold <= value <= 100:
        return False
    if evidence.evidence_type == "cpu_profile" and (
        not enough_cpu_samples(evidence) or unresolved_cpu_top_frame(evidence)
        or not headline_hotspot_share(evidence.attributes)
    ):
        return False
    if len(rule) > 2:
        method = evidence.attributes.get(rule[2])
        if type(method) is not str or not method.strip() or _is_non_business_frame(method):
            return False
    return True


class CorrelationAnalyzer:
    def __init__(self, max_evidence: int = 200, max_hypotheses: int = 100):
        self.max_evidence = max(1, min(int(max_evidence), 1000))
        self.max_hypotheses = max(1, min(int(max_hypotheses), 200))

    def analyze(
        self,
        problem: Any,
        hypotheses: list[Any],
        evidence: list[Any],
    ) -> CorrelationResult:
        if not isinstance(hypotheses, (list, tuple)):
            raise ValueError("hypotheses must be an array")
        if not isinstance(evidence, (list, tuple)):
            raise ValueError("evidence must be an array")
        if len(hypotheses) > self.max_hypotheses or len(evidence) > self.max_evidence:
            raise ValueError("correlation input exceeds the allowed size")
        normalized_evidence = []
        seen_ids: dict[str, str] = {}
        seen_hashes: dict[str, str] = {}
        for item in evidence:
            current = _as_evidence(item)
            existing_hash = seen_ids.get(current.evidence_id)
            if existing_hash is not None and existing_hash != current.provenance_hash:
                raise ValueError(f"evidence identity collision for {current.evidence_id}")
            existing_id = seen_hashes.get(current.provenance_hash)
            if existing_id is not None and existing_id != current.evidence_id:
                raise ValueError(f"evidence provenance collision for {current.provenance_hash}")
            if existing_hash is not None:
                continue
            seen_ids[current.evidence_id] = current.provenance_hash
            seen_hashes[current.provenance_hash] = current.evidence_id
            normalized_evidence.append(current)
        normalized_evidence.sort(key=lambda item: (item.evidence_id, item.provenance_hash))
        normalized_hypotheses = [_as_hypothesis(item, index) for index, item in enumerate(hypotheses, 1)]
        normalized_hypotheses.sort(key=lambda item: item["hypothesis_id"])

        facts = self._facts(normalized_evidence)
        unresolved = self._conflicts(normalized_evidence)
        inferences = []
        supported = []
        contradicted = []
        for hypothesis in normalized_hypotheses:
            candidates = [item for item in normalized_evidence if _candidate(item, hypothesis)]
            support_ids = tuple(
                item.evidence_id
                for item in candidates
                if _supports(item) and _observes_claim(item, hypothesis)
            )
            contradict_ids = tuple(item.evidence_id for item in candidates if _contradicts(item))
            required = hypothesis["required_evidence"]
            support_id_set = set(support_ids)
            observation_rules = _OBSERVATION_THRESHOLDS.get(hypothesis["hypothesis_id"])
            matched_types = set()
            missing = []
            not_observed = []
            for required_type in required:
                observing = [
                    item for item in candidates
                    if _type_matches(item.evidence_type, required_type)
                ]
                if any(item.evidence_id in support_id_set for item in observing):
                    matched_types.add(required_type)
                    continue
                # A type that could have observed the claim but was collected without
                # showing it is not missing: saying so would send the reader to collect
                # evidence that already exists. Context types cannot observe the claim at
                # all, so once collected they are just facts and are reported as neither.
                successful = [item for item in observing if _supports(item)]
                if successful and (observation_rules is None or required_type in _CONTEXT_EVIDENCE_TYPES):
                    continue
                if observation_rules is not None and required_type in observation_rules and successful:
                    not_observed.append((required_type, successful))
                else:
                    missing.append(required_type)
            incompatible = [
                item.evidence_id
                for item in normalized_evidence
                if item.hypothesis_id == hypothesis["hypothesis_id"]
                and item.evidence_id not in {candidate.evidence_id for candidate in candidates}
            ]
            if missing:
                unresolved.append(
                    {
                        "code": "missing_evidence",
                        "hypothesis_id": hypothesis["hypothesis_id"],
                        "required_evidence": list(missing),
                        "evidence_ids": list(support_ids + contradict_ids),
                    }
                )
            for required_type, collected in not_observed:
                issue = {
                    "code": "claim_not_observed",
                    "hypothesis_id": hypothesis["hypothesis_id"],
                    "required_evidence": [required_type],
                    "evidence_ids": [item.evidence_id for item in collected],
                }
                if required_type == "cpu_profile":
                    adequate = [item for item in collected if enough_cpu_samples(item)]
                    if not adequate:
                        issue["field"] = "headline_total_samples"
                    elif all(unresolved_cpu_top_frame(item) for item in adequate):
                        issue["field"] = "headline_top_self_method"
                    elif any(unverified_cpu_hotspot_share(item) for item in adequate):
                        issue["field"] = "headline_top_self_samples"
                unresolved.append(issue)
            if incompatible:
                unresolved.append(
                    {
                        "code": "incompatible_evidence",
                        "hypothesis_id": hypothesis["hypothesis_id"],
                        "evidence_ids": sorted(incompatible),
                    }
                )
            if support_ids and not contradict_ids:
                supported.append(hypothesis["hypothesis_id"])
            if contradict_ids and not support_ids:
                contradicted.append(hypothesis["hypothesis_id"])
            coverage = (len(matched_types) / len(required)) if required else (1.0 if support_ids else 0.0)
            balance = len(support_ids) / (len(support_ids) + len(contradict_ids)) if support_ids or contradict_ids else 0.0
            confidence = min(95, max(0, int(round(100 * coverage * balance))))
            if support_ids and contradict_ids:
                confidence = 0
                text = f"Hypothesis {hypothesis['hypothesis_id']} has conflicting evidence"
            elif support_ids:
                text = f"Hypothesis {hypothesis['hypothesis_id']} is supported by authoritative evidence"
            elif contradict_ids:
                text = f"Hypothesis {hypothesis['hypothesis_id']} is contradicted by authoritative evidence"
            else:
                text = f"Hypothesis {hypothesis['hypothesis_id']} remains unresolved without supporting evidence"
            # An inference must anchor to the evidence it evaluated. When nothing supported
            # or contradicted the claim, that is the candidate evidence that was collected
            # and did not show it; with no candidates at all there is nothing to anchor to,
            # and an inference without anchors cannot be persisted (it would fail closed).
            anchor_ids = tuple(sorted(set(support_ids + contradict_ids)))
            if not anchor_ids:
                anchor_ids = tuple(sorted(item.evidence_id for item in candidates))
            if not anchor_ids:
                continue
            inferences.append(
                CorrelationStatement(
                    kind="inference",
                    text=text,
                    evidence_ids=anchor_ids,
                    supporting_evidence_ids=tuple(sorted(support_ids)),
                    contradicting_evidence_ids=tuple(sorted(contradict_ids)),
                    confidence=confidence,
                    hypothesis_id=hypothesis["hypothesis_id"],
                )
            )

        unresolved = self._dedupe_unresolved(unresolved)
        status = "empty" if not normalized_evidence else ("conflict" if any(item["code"] == "conflicting_snapshot" for item in unresolved) else ("needs_evidence" if unresolved else "complete"))
        problem_scope = problem.get("scope_key") if isinstance(problem, Mapping) else ""
        scope_key = str(problem_scope or (_scope_key(normalized_evidence[0]) if normalized_evidence else ""))
        return CorrelationResult(
            facts=tuple(facts),
            inferences=tuple(inferences),
            unresolved_items=tuple(unresolved),
            supported_hypotheses=tuple(sorted(set(supported))),
            contradicted_hypotheses=tuple(sorted(set(contradicted))),
            evidence_ids=tuple(item.evidence_id for item in normalized_evidence),
            scope_key=scope_key,
            status=status,
        )

    def _facts(self, evidence: list[Evidence]) -> list[CorrelationStatement]:
        facts = []
        seen = set()
        for item in evidence:
            if item.status != "success":
                continue
            item_data = item.to_dict()
            candidates = [("status", item.status)]
            artifact_refs = item_data["attributes"].get("artifact_refs") or ()
            if isinstance(artifact_refs, (list, tuple)):
                candidates.extend(
                    ("attribute.artifact_ref", artifact.get("artifact_id"))
                    for artifact in artifact_refs
                    if isinstance(artifact, Mapping) and artifact.get("artifact_id")
                )
            candidates.extend(
                (key, value)
                for key, value in _flatten(item_data["attributes"], "attribute")
                if not self._is_non_fact_attribute(key)
            )
            candidates.extend(
                (f"scope.{key}", value)
                for key, value in sorted(item_data["scope_snapshot"].items())
                if key in _FACT_SNAPSHOT_KEYS
            )
            candidates.extend(
                (f"target.{key}", value)
                for key, value in sorted(item_data["target_snapshot"].items())
                if key in _FACT_SNAPSHOT_KEYS
            )
            for key, value in candidates:
                text = f"Evidence {item.evidence_id} records {key}={self._fact_value_text(key, value)}"
                if text in seen:
                    continue
                seen.add(text)
                facts.append(
                    CorrelationStatement(
                        kind="fact",
                        text=text,
                        evidence_ids=(item.evidence_id,),
                    )
                )
        return sorted(facts, key=lambda item: (item.evidence_ids, item.text))

    # Profiler frames arrive as collapsed-stack names: Java/JNI frames use '/' between
    # package parts and native frames look like absolute library paths. Both would trip
    # the path filter applied to persisted correlation text, so a frame is stated as a
    # dotted method signature. Only the fact text is normalized; the attribute keeps the
    # raw frame so conflict detection still compares what the profiler reported.
    _METHOD_FRAME_KEYS = frozenset({"attribute.headline_top_self_method"})

    def _fact_value_text(self, key: str, value: Any) -> str:
        text = _value_text(value)
        if key in self._METHOD_FRAME_KEYS and type(value) is str:
            return value.strip().strip("/").replace("/", ".") or text
        return text

    @staticmethod
    def _is_non_fact_attribute(key: str) -> bool:
        normalized = key.lower().replace(".", "_")
        parts = set(normalized.split("_"))
        return normalized in _NON_FACT_ATTRIBUTE_KEYS or bool(parts & _NON_FACT_ATTRIBUTE_KEYS)

    def _conflicts(self, evidence: list[Evidence]) -> list[dict[str, Any]]:
        observations = defaultdict(list)
        for item in evidence:
            item_data = item.to_dict()
            identity = (_scope_key(item), json.dumps(item_data["target_snapshot"], sort_keys=True, ensure_ascii=False))
            for key, value in _flatten(item_data["attributes"]):
                if key in {"supports", "contradicts"} or key.endswith("_hypotheses"):
                    continue
                if self._is_non_fact_attribute(key):
                    continue
                if isinstance(value, (str, int, float, bool)):
                    # headline_* names are reused across evidence types with different meanings
                    # (top-N list size vs full thread count), so they only compare within a type.
                    group = identity + (item.evidence_type,) if key.startswith("headline_") else identity
                    observations[(group, key)].append((item.evidence_id, value))
        conflicts = []
        for (identity, key), values in sorted(observations.items(), key=lambda item: (item[0][0], item[0][1])):
            distinct = {json.dumps(value, sort_keys=True, ensure_ascii=False) for _, value in values}
            if len(distinct) > 1:
                conflicts.append(
                    {
                        "code": "conflicting_snapshot",
                        "field": key,
                        "evidence_ids": sorted(item[0] for item in values),
                    }
                )
        return conflicts

    @staticmethod
    def _dedupe_unresolved(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized = []
        seen = set()
        for item in items:
            candidate = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if candidate in seen:
                continue
            seen.add(candidate)
            normalized.append(item)
        return sorted(normalized, key=lambda item: (item.get("code", ""), item.get("hypothesis_id", ""), json.dumps(item, sort_keys=True, ensure_ascii=False)))
