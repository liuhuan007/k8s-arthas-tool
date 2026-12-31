"""Read-only CPU coverage and ordering for follow-up collection."""
from .contracts import CPU_STEP_EVIDENCE_TYPES, DiagnosisPlan, Evidence
from .correlation_analyzer import enough_cpu_samples


def is_cpu_collection_plan(plan: DiagnosisPlan) -> bool:
    return (len(plan.steps) == len(CPU_STEP_EVIDENCE_TYPES)
            and {step.plan_step_id for step in plan.steps} == CPU_STEP_EVIDENCE_TYPES.keys())


def cpu_collection_review(plan: DiagnosisPlan, evidence: list[Evidence]) -> dict | None:
    if not is_cpu_collection_plan(plan):
        return None
    steps = {step.plan_step_id: step for step in plan.steps}
    by_type = {}
    for item in evidence:
        step = steps.get(item.plan_step_id)
        if (step and item.status == "success" and item.session_id == plan.session_id
                and item.plan_id == plan.plan_id and item.action_id == step.action_id
                and item.run_id and item.evidence_type == CPU_STEP_EVIDENCE_TYPES[item.plan_step_id]):
            by_type.setdefault(item.evidence_type, []).append(item)

    # Service-scoped evidence can refer to different replicas even within one plan.
    targets = [item.target_snapshot for matches in by_type.values() for item in matches]
    for field in ("cluster_name", "namespace", "pod_name", "pod_uid", "container_name", "java_pid", "start_ticks"):
        values = {str(t[field]) for t in targets if t.get(field) not in (None, "")}
        if len(values) > 1:
            return {"plan_id": plan.plan_id, "state": "unknown", "pending": [],
                    "uncertain": list(CPU_STEP_EVIDENCE_TYPES.values()), "reason": "target_changed"}

    def facts(key):
        items = by_type.get(key, [])
        return items[0].attributes if len(items) == 1 else {}

    gc = facts("gc_summary")
    top = facts("top_cpu_threads")
    name = top.get("headline_top_thread_name")
    cpu = top.get("headline_top_thread_cpu_percent")
    locks = gc.get("headline_deadlock_count")
    busy = isinstance(name, str) and name.strip() and type(cpu) in (int, float) and cpu > 0
    gc_worker = busy and name.casefold().startswith(("gc thread", "g1 ", "zgc ", "shenandoah ", "pargc"))
    pending = []
    uncertain = []
    for index, step in enumerate(plan.steps):
        key = CPU_STEP_EVIDENCE_TYPES[step.plan_step_id]
        matches = by_type.get(key, [])
        if len(matches) == 1:
            if key == "cpu_profile" and not enough_cpu_samples(matches[0]):
                uncertain.append(key)
            continue
        if matches or step.execution_state != "ready" or step.risk_level not in {"low", "medium"}:
            uncertain.append(key)
            continue
        order, reason, source = 10 + index, "plan_order", None
        if step.requires_confirmation or step.risk_level != "low" or key == "cpu_profile":
            order, reason = 100, "confirm_after_checks"
        elif key == "thread_stacks" and type(locks) is int and locks > 0:
            order, reason, source = 0, "deadlock_observed", "gc_summary"
        elif key == "gc_summary" and gc_worker:
            order, reason, source = 1, "gc_worker_busy", "top_cpu_threads"
        elif key == "thread_stacks" and busy:
            order, reason, source = 2, "busy_thread", "top_cpu_threads"
        pending.append({"action_id": step.action_id, "evidence_type": key, "priority": order,
                        "reason": reason, "source_evidence_id": by_type[source][0].evidence_id if source else None})
    pending.sort(key=lambda item: item["priority"])
    return {"plan_id": plan.plan_id, "state": "needs_collection" if pending else "unknown" if uncertain else "complete",
            "pending": pending, "uncertain": uncertain}
