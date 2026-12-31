"""Pure parsers for Arthas MCP JSON results (the ``results[0]`` payload of
``thread -n``, ``dashboard`` and ``jvm`` commands as emitted by the in-pod MCP server).

Real runs write 30-120 KB JSON to ``data/task-logs/<run>/execution.log``; the
evidence layer previously only kept a ``log_path`` and a generic summary, so
the diagnosis model never saw a single number from the target JVM. These
parsers extract a small, deterministic headline set so facts reach the report
without an LLM reading raw logs. Arthas' own ``arthas-command-execute`` thread
always ranks first in ``thread -n`` and is excluded, otherwise every diagnosis
would conclude that the diagnostic agent itself is the CPU hotspot.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping

_STDOUT_SECTION = re.compile(r"\[stdout\]\n(.*?)(?:\n\[stderr\]|$)", re.S)
_ARTHAS_THREAD_PREFIXES = ("arthas-", "Arthas", "com.taobao.arthas")
_MAX_FRAME_TEXT = 160


class ArthasJsonParseError(ValueError):
    """Input is not a recognisable Arthas MCP result envelope."""


def extract_stdout_json(log_text: str) -> Dict[str, Any]:
    section = _STDOUT_SECTION.search(log_text or "")
    if not section:
        raise ArthasJsonParseError("execution log has no [stdout] section")
    try:
        payload = json.loads(section.group(1))
    except ValueError as exc:
        raise ArthasJsonParseError("stdout section is not JSON") from exc
    if type(payload) is not dict:
        raise ArthasJsonParseError("stdout JSON must be an object")
    return payload


def _result(payload: Mapping[str, Any], expected_type: str) -> Dict[str, Any]:
    results = payload.get("results")
    if type(results) is not list or not results:
        raise ArthasJsonParseError("result envelope has no results")
    first = results[0]
    if type(first) is not dict:
        raise ArthasJsonParseError("results[0] must be an object")
    if str(first.get("type") or "") != expected_type:
        raise ArthasJsonParseError(f"results[0].type is not {expected_type}")
    return first


def _is_arthas_thread(name: str) -> bool:
    return any(name.startswith(prefix) for prefix in _ARTHAS_THREAD_PREFIXES)


def _frame_text(frame: Any) -> str:
    if type(frame) is not dict:
        return ""
    cls = str(frame.get("className") or "")
    method = str(frame.get("methodName") or "")
    if not cls or not method:
        return ""
    line = frame.get("lineNumber")
    location = f"(line {line})" if isinstance(line, int) and line > 0 else ""
    return f"{cls}.{method}{location}"[:_MAX_FRAME_TEXT]


def _busy_threads(result: Mapping[str, Any]) -> List[Dict[str, Any]]:
    threads = result.get("busyThreads")
    if type(threads) is not list:
        raise ArthasJsonParseError("busyThreads is missing")
    return [thread for thread in threads if type(thread) is dict]


def _top_frame(thread: Mapping[str, Any]) -> str:
    stack = thread.get("stackTrace")
    if type(stack) is not list:
        return ""
    for frame in stack:
        text = _frame_text(frame)
        if text:
            return text
    return ""


def parse_thread_top(log_text: str) -> Dict[str, Any]:
    result = _result(extract_stdout_json(log_text), "thread")
    threads = _busy_threads(result)
    if not threads:
        raise ArthasJsonParseError("busyThreads is empty")
    app_threads = [t for t in threads if not _is_arthas_thread(str(t.get("name") or ""))]
    if not app_threads:
        raise ArthasJsonParseError("busyThreads contains only arthas threads")
    top = max(app_threads, key=lambda t: float(t.get("cpu") or 0))
    return {
        "headline_thread_count": len(threads),
        "headline_app_thread_count": len(app_threads),
        "headline_top_thread_name": str(top.get("name") or "")[:80],
        "headline_top_thread_cpu_percent": round(float(top.get("cpu") or 0), 2),
        "headline_top_frame": _top_frame(top),
    }


def _gc_totals(values):
    """A missing or unsupported collector counter makes that aggregate unknown."""
    if not values or not all(isinstance(row, dict) for row in values):
        return {}
    totals = {}
    for field, headline in (("collectionCount", "headline_gc_count"), ("collectionTime", "headline_gc_total_ms")):
        counters = [row.get(field) for row in values]
        if all(type(value) is int and value >= 0 for value in counters):
            totals[headline] = sum(counters)
    return totals


def parse_jvm_dashboard(log_text: str) -> Dict[str, Any]:
    result = _result(extract_stdout_json(log_text), "dashboard")
    memory = result.get("memoryInfo")
    if type(memory) is not dict or type(memory.get("heap")) is not list:
        raise ArthasJsonParseError("memoryInfo.heap is missing")
    heap = next((e for e in memory["heap"] if type(e) is dict and e.get("name") == "heap"), None)
    if heap is None:
        raise ArthasJsonParseError("memoryInfo.heap has no aggregate heap entry")
    used = int(heap.get("used") or 0)
    max_value = heap.get("max")
    gc_infos = result.get("gcInfos") if isinstance(result.get("gcInfos"), list) else []
    runtime = result.get("runtimeInfo") if type(result.get("runtimeInfo")) is dict else {}
    facts: Dict[str, Any] = {
        "headline_heap_used_bytes": used,
        **_gc_totals(gc_infos),
    }
    if isinstance(result.get("threads"), list):
        facts["headline_thread_count"] = len(result["threads"])
    if isinstance(max_value, int) and not isinstance(max_value, bool) and max_value > 0:
        facts["headline_heap_max_bytes"] = max_value
        facts["headline_heap_used_percent"] = round(used * 100.0 / max_value, 1)
    load_average = runtime.get("systemLoadAverage")
    if isinstance(load_average, (int, float)) and not isinstance(load_average, bool):
        facts["headline_system_load_average"] = round(float(load_average), 2)
    return facts


def _section_rows(info: Mapping[str, Any], section: str) -> Dict[str, Any]:
    rows = info.get(section)
    if type(rows) is not list:
        return {}
    return {str(r["name"]): r.get("value") for r in rows if type(r) is dict and r.get("name")}


def _int_or_none(value: Any) -> Any:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_jvm_info(log_text: str) -> Dict[str, Any]:
    result = _result(extract_stdout_json(log_text), "jvm")
    info = result.get("jvmInfo")
    if type(info) is not dict or type(info.get("RUNTIME")) is not list:
        raise ArthasJsonParseError("jvmInfo.RUNTIME is missing")
    runtime = _section_rows(info, "RUNTIME")
    facts: Dict[str, Any] = {}
    start_time = str(runtime.get("JVM-START-TIME") or "")
    if start_time:
        facts["headline_jvm_start_time"] = start_time[:32]
    vm_name = str(runtime.get("VM-NAME") or "")
    vm_version = str(runtime.get("VM-VERSION") or "")
    if vm_name:
        facts["headline_vm_name"] = (f"{vm_name} ({vm_version})" if vm_version else vm_name)[:80]
    spec_version = str(runtime.get("SPEC-VERSION") or "")
    if spec_version:
        facts["headline_java_version"] = spec_version[:32]
    collectors = info.get("GARBAGE-COLLECTORS")
    if type(collectors) is list:
        usable = [
            row for row in collectors
            if type(row) is dict and type(row.get("value")) is dict and "collectionCount" in row["value"]
        ]
        names = [str(row.get("name") or "") for row in usable if row.get("name")]
        if names:
            facts["headline_gc_collector"] = " / ".join(names)[:80]
        facts.update(_gc_totals([row.get("value") if isinstance(row, dict) else None for row in collectors]))
    os = _section_rows(info, "OPERATING-SYSTEM")
    load_average = os.get("LOAD-AVERAGE")
    if isinstance(load_average, (int, float)) and not isinstance(load_average, bool):
        facts["headline_system_load_average"] = round(float(load_average), 2)
    processors = _int_or_none(os.get("PROCESSORS-COUNT"))
    if processors is not None:
        facts["headline_processor_count"] = processors
    threads = _section_rows(info, "THREAD")
    for key, headline in (("COUNT", "headline_thread_count"), ("DEADLOCK-COUNT", "headline_deadlock_count")):
        count = _int_or_none(threads.get(key))
        if count is not None:
            facts[headline] = count
    return facts


_PARSERS = {
    "top_cpu_threads": parse_thread_top,
    "thread_stacks": parse_thread_top,
    "jvm_overview": parse_jvm_dashboard,
    "gc_summary": parse_jvm_info,
}


def parse_for_evidence_type(evidence_type: str, log_text: str) -> Dict[str, Any]:
    parser = _PARSERS.get(str(evidence_type or ""))
    return parser(log_text) if parser else {}


def summarize_facts(evidence_type: str, facts: Mapping[str, Any]) -> str:
    if not facts:
        return ""
    if evidence_type in {"top_cpu_threads", "thread_stacks"}:
        return (
            f"thread -n: {facts.get('headline_app_thread_count', 0)} busy application threads, "
            f"top '{facts.get('headline_top_thread_name', '')}' cpu={facts.get('headline_top_thread_cpu_percent', 0)}% "
            f"at {facts.get('headline_top_frame', '')}"
        ).rstrip()
    if evidence_type == "jvm_overview":
        text = (
            f"dashboard: heap {facts.get('headline_heap_used_bytes', 0) // (1024 * 1024)}MB used"
            + (f" ({facts['headline_heap_used_percent']}%)" if "headline_heap_used_percent" in facts else "")
            + f", gc count={facts.get('headline_gc_count', 'unknown')}"
            + (f" total {facts['headline_gc_total_ms']}ms" if "headline_gc_total_ms" in facts else " total unknown")
            + f", threads={facts.get('headline_thread_count', 'unknown')}"
        )
        if "headline_system_load_average" in facts:
            text += f", system load={facts['headline_system_load_average']}"
        return text
    if evidence_type == "gc_summary":
        text = (
            f"jvm: {facts.get('headline_vm_name') or 'unknown'}"
            + (f" java {facts['headline_java_version']}" if "headline_java_version" in facts else "")
            + f", collector={facts.get('headline_gc_collector') or 'unknown'}"
        )
        if "headline_thread_count" in facts:
            text += f", threads={facts['headline_thread_count']} deadlocks={facts.get('headline_deadlock_count', 'unknown')}"
        if "headline_system_load_average" in facts:
            text += f", load={facts['headline_system_load_average']}"
        if "headline_processor_count" in facts:
            text += f" on {facts['headline_processor_count']} cpus"
        return text + f", started {facts.get('headline_jvm_start_time') or 'unknown'}"
    return ""
