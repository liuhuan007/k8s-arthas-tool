#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Evidence parsers: turn collected artifacts into structured facts.

The platform already *collects* profiler, GC, thread and heap artifacts, but
until now nothing *read* them: a flame graph was written to ``data/profiler``
and served as a download, so no program or model could answer "which method
burned 40% of CPU". Each module here parses one artifact family into plain
JSON-serialisable facts that can be attached to Evidence.

Contract shared by every parser in this package:

- Parsing is pure: it takes text or bytes and returns facts. No I/O, no
  database, no network, so it is testable against real captured artifacts.
- Fail closed. Malformed, empty or unrecognised input raises the module's
  ``*ParseError`` rather than returning partial or invented numbers. Callers map
  that to an Evidence status of ``corrupt`` / ``unavailable`` and must record the
  gap in ``unresolved_items`` instead of silently reporting zero findings.
- No thresholds, no diagnosis. A parser reports what the artifact says
  ("method X holds 41.2% of self samples"); deciding whether that is a problem
  belongs to the rule engine or a human.
"""

from .arthas_json import (
    ArthasJsonParseError,
    extract_stdout_json,
    parse_for_evidence_type,
    parse_jvm_dashboard,
    parse_jvm_info,
    parse_thread_top,
    summarize_facts,
)
from .cpu_profile import (
    CpuProfileFacts,
    CpuProfileParseError,
    parse_collapsed_file,
    parse_collapsed_stacks,
)
from .gc_log import GcLogFacts, GcLogParseError, parse_gc_log
from .heap_dump import HeapFacts, HprofParseError, parse_hprof_bytes
from .thread_dump import (
    DeadlockCycle,
    HotFrame,
    LockContention,
    ThreadDumpFacts,
    ThreadDumpParseError,
    aggregate_hot_frames,
    analyze_thread_dump,
    parse_jstack_text,
)

__all__ = [
    "ArthasJsonParseError",
    "CpuProfileFacts",
    "CpuProfileParseError",
    "DeadlockCycle",
    "GcLogFacts",
    "GcLogParseError",
    "HeapFacts",
    "HotFrame",
    "LockContention",
    "ThreadDumpFacts",
    "ThreadDumpParseError",
    "aggregate_hot_frames",
    "analyze_thread_dump",
    "extract_stdout_json",
    "parse_collapsed_file",
    "parse_collapsed_stacks",
    "parse_for_evidence_type",
    "parse_gc_log",
    "parse_hprof_bytes",
    "parse_jstack_text",
    "parse_jvm_dashboard",
    "parse_jvm_info",
    "parse_thread_top",
    "summarize_facts",
]
