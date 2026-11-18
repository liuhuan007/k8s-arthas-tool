#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GC log parser for both JVM logging generations (Phase B / B2).

Supports, and distinguishes between:

- **unified** (JDK 9+, ``-Xlog:gc*``), e.g.::

    [2026-11-17T10:00:00.123+0800][info][gc] GC(12) Pause Young (Normal) (G1 Evacuation Pause) 1024M->512M(2048M) 12.345ms

- **legacy** (JDK 8, ``-Xloggc`` + ``PrintGCDetails`` + ``PrintGCDateStamps``), e.g.::

    2026-11-17T10:00:00.123+0800: 12.345: [GC (Allocation Failure) [PSYoungGen: 1024K->512K(1536K)] 2048K->1024K(5120K), 0.0123456 secs]

Anything else fails closed with ``GcLogParseError(unsupported_format)``: a
half-general parser that guesses at an unfamiliar collector's wording would
invent pause statistics, which is worse than reporting that it cannot read the
log.

What is derived, and what deliberately is not:

- pause count / full-GC count / pause distribution (p50, p95, max, total)
- cause ranking, taken verbatim from the parenthesised cause groups
- heap before/after/total extremes
- throughput percent, only when both endpoints carry parseable timestamps;
  otherwise reported as ``None`` rather than estimated
- promotion estimate, legacy only, where per-generation brackets exist.
  Unified pause lines carry no per-generation sizes, so promotion is reported
  as ``None`` there instead of being approximated from whole-heap deltas.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 统一日志（JDK 9+）的装饰器数量与顺序由 -Xlog 配置决定：默认是
# [uptime][level][tags]，而 Oracle 文档推荐的 time,uptime,level,tags 会多出一个
# [time]。因此这里不锚定装饰器个数，只要求「若干 [..] 前缀 + GC(n) Pause ... ms」。
_UNIFIED_PAUSE = re.compile(
    r"^(?:\[[^\]]*\])*\s*GC\((?P<id>\d+)\)\s+"
    r"Pause\s+(?P<kind>Young|Full|Concurrent|Remark|Cleanup)"
    r"(?P<causes>(?:\s*\([^)]*\))*)"
    r"\s*(?:(?P<before>\d+)(?P<bu>[KMG])->(?P<after>\d+)(?P<au>[KMG])"
    r"\((?P<total>\d+)(?P<tu>[KMG])\))?"
    r"\s*(?P<ms>[\d.]+)ms"
)

# 只有带 time 装饰器时才有绝对时间戳；否则吞吐量无法计算，保持 None。
_UNIFIED_TIMESTAMP = re.compile(r"\[(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*)\]")

_LEGACY_PAUSE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{4}):\s+"
    r"(?P<uptime>[\d.]+):\s+"
    r"\[(?P<full>Full\s+)?GC\s*(?P<cause>\([^)]*\))?"
    r"(?P<gens>(?:\s*\[[A-Za-z0-9 ]+:\s*[^\]]*\])*)"
    r"\s*(?P<before>\d+)(?P<bu>[KMG])->(?P<after>\d+)(?P<au>[KMG])"
    r"\((?P<total>\d+)(?P<tu>[KMG])\)"
    r"(?:\s*,\s*\[[^\]]*\])*"
    r"\s*,\s*(?P<secs>[\d.]+)\s*secs"
)

_LEGACY_YOUNG_GEN = re.compile(r"\[(?:PSYoungGen|ParNew|DefNew|G1\s*Young):\s*(\d+)([KMG])->(\d+)([KMG])")

_UNIT_KB = {"K": 1, "M": 1024, "G": 1024 * 1024}

_TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
)


class GcLogParseError(ValueError):
    """Raised when the input is not a readable GC log."""

    def __init__(self, message: str, reason: str = "malformed"):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class GcPause:
    order: int
    gc_id: str
    kind: str
    causes: Tuple[str, ...]
    heap_before_kb: int
    heap_after_kb: int
    heap_total_kb: int
    pause_ms: float
    timestamp: Optional[datetime]
    young_before_kb: Optional[int]
    young_after_kb: Optional[int]
    log_format: str


@dataclass(frozen=True)
class GcLogFacts:
    log_format: str
    pause_count: int
    full_gc_count: int
    pause_ms_p50: int
    pause_ms_p95: int
    pause_ms_max: float
    pause_ms_total: float
    cause_counts: Tuple[Tuple[str, int], ...]
    heap_after_max_kb: int
    heap_total_min_kb: int
    throughput_percent: Optional[float]
    promotion_kb_per_gc: Optional[float]
    unparsed_pause_lines: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "log_format": self.log_format,
            "pause_count": self.pause_count,
            "full_gc_count": self.full_gc_count,
            "pause_ms_p50": self.pause_ms_p50,
            "pause_ms_p95": self.pause_ms_p95,
            "pause_ms_max": self.pause_ms_max,
            "pause_ms_total": self.pause_ms_total,
            "cause_counts": [{"cause": cause, "count": count} for cause, count in self.cause_counts],
            "heap_after_max_kb": self.heap_after_max_kb,
            "heap_total_min_kb": self.heap_total_min_kb,
            "throughput_percent": self.throughput_percent,
            "promotion_kb_per_gc": self.promotion_kb_per_gc,
            "unparsed_pause_lines": self.unparsed_pause_lines,
        }


def _to_kb(value: int, unit: str) -> int:
    return value * _UNIT_KB[unit.upper()]


def _percentile(values: Sequence[float], percent: int) -> int:
    """Deterministic percentile, matching the batch aggregation convention.

    Duplicated locally on purpose: services.batch_aggregation_service owns an
    equivalent helper but imports the kubectl stack, and this package must stay
    dependency-free to remain unit-testable in isolation.
    """
    if not values:
        return 0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return int(round(ordered[0]))
    rank = (percent / 100.0) * (len(ordered) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return int(round(ordered[lower] * (1 - weight) + ordered[upper] * weight))


def _parse_timestamp(raw: str) -> Optional[datetime]:
    text = raw.strip()
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _causes_from_groups(blob: str) -> Tuple[str, ...]:
    return tuple(part.strip() for part in re.findall(r"\(([^)]*)\)", blob) if part.strip())


def _detect_format(lines: Sequence[str]) -> str:
    for line in lines:
        if _UNIFIED_PAUSE.match(line):
            return "unified"
        if _LEGACY_PAUSE.match(line):
            return "legacy"
    raise GcLogParseError("no recognisable GC pause lines found", reason="unsupported_format")


def _unified_timestamp(line: str) -> Optional[datetime]:
    match = _UNIFIED_TIMESTAMP.search(line)
    return _parse_timestamp(match.group("ts")) if match else None


def _parse_unified(line: str, order: int) -> Optional[GcPause]:
    match = _UNIFIED_PAUSE.match(line)
    if not match:
        return None
    if match.group("before") is None:
        # 缺少堆占用信息的 Pause 行给不出事实，按未解析计数，而不是在 int(None) 上崩掉
        return None
    return GcPause(
        order=order,
        gc_id=match.group("id"),
        kind=match.group("kind").lower(),
        causes=_causes_from_groups(match.group("causes") or ""),
        heap_before_kb=_to_kb(int(match.group("before")), match.group("bu")),
        heap_after_kb=_to_kb(int(match.group("after")), match.group("au")),
        heap_total_kb=_to_kb(int(match.group("total")), match.group("tu")),
        pause_ms=float(match.group("ms")),
        timestamp=_unified_timestamp(line),
        young_before_kb=None,
        young_after_kb=None,
        log_format="unified",
    )


def _parse_legacy(line: str, order: int) -> Optional[GcPause]:
    match = _LEGACY_PAUSE.match(line)
    if not match:
        return None
    young = _LEGACY_YOUNG_GEN.search(match.group("gens") or "")
    young_before = young_after = None
    if young:
        young_before = _to_kb(int(young.group(1)), young.group(2))
        young_after = _to_kb(int(young.group(3)), young.group(4))
    return GcPause(
        order=order,
        gc_id="",
        kind="full" if match.group("full") else "young",
        causes=_causes_from_groups(match.group("cause") or ""),
        heap_before_kb=_to_kb(int(match.group("before")), match.group("bu")),
        heap_after_kb=_to_kb(int(match.group("after")), match.group("au")),
        heap_total_kb=_to_kb(int(match.group("total")), match.group("tu")),
        pause_ms=float(match.group("secs")) * 1000.0,
        timestamp=_parse_timestamp(match.group("ts")),
        young_before_kb=young_before,
        young_after_kb=young_after,
        log_format="legacy",
    )


def parse_gc_log(text: str, *, max_causes: int = 10) -> GcLogFacts:
    """Parse a GC log into facts. Raises GcLogParseError on unusable input."""
    if not isinstance(text, str):
        raise GcLogParseError("GC log must be decoded text")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise GcLogParseError("GC log is empty")

    log_format = _detect_format(lines)
    parser = _parse_unified if log_format == "unified" else _parse_legacy

    pauses: List[GcPause] = []
    unparsed = 0
    for order, line in enumerate(lines):
        if log_format == "legacy" and not re.match(r"^\d{4}-", line):
            continue
        pause = parser(line, order)
        if pause is None:
            # Only lines that look like pause events count as unparsed; phase
            # detail lines are expected noise in both formats. In unified logs a
            # `gc,start` line says "Pause" but has no duration, and a `gc,phases`
            # line has a duration but is not a pause, so require both.
            if log_format == "unified":
                if "Pause" in line and re.search(r"[\d.]+ms\s*$", line):
                    unparsed += 1
            elif re.search(r"\[(?:Full\s+)?GC", line):
                unparsed += 1
            continue
        pauses.append(pause)

    if not pauses:
        raise GcLogParseError(
            f"{log_format} header matched but no pause line parsed", reason="unsupported_format"
        )

    pause_ms = [item.pause_ms for item in pauses]
    cause_counter: Dict[str, int] = {}
    for item in pauses:
        for cause in item.causes or ("(unspecified)",):
            cause_counter[cause] = cause_counter.get(cause, 0) + 1
    ranked_causes = sorted(cause_counter.items(), key=lambda kv: (-kv[1], kv[0]))[: max(1, min(int(max_causes or 10), 50))]

    timestamps = [item.timestamp for item in pauses if item.timestamp is not None]
    throughput: Optional[float] = None
    if len(timestamps) >= 2:
        span_s = (max(timestamps) - min(timestamps)).total_seconds()
        if span_s > 0:
            paused_s = sum(pause_ms) / 1000.0
            throughput = round(100.0 * (1.0 - paused_s / span_s), 2)

    promotion: Optional[float] = None
    if log_format == "legacy":
        deltas = [
            (item.young_before_kb - item.young_after_kb)
            - (item.heap_before_kb - item.heap_after_kb)
            for item in pauses
            if item.young_before_kb is not None and item.young_after_kb is not None
        ]
        if deltas:
            promotion = round(sum(deltas) / len(deltas), 2)

    return GcLogFacts(
        log_format=log_format,
        pause_count=len(pauses),
        full_gc_count=sum(1 for item in pauses if item.kind == "full"),
        pause_ms_p50=_percentile(pause_ms, 50),
        pause_ms_p95=_percentile(pause_ms, 95),
        pause_ms_max=round(max(pause_ms), 3),
        pause_ms_total=round(sum(pause_ms), 3),
        cause_counts=tuple(ranked_causes),
        heap_after_max_kb=max(item.heap_after_kb for item in pauses),
        heap_total_min_kb=min(item.heap_total_kb for item in pauses),
        throughput_percent=throughput,
        promotion_kb_per_gc=promotion,
        unparsed_pause_lines=unparsed,
    )


__all__ = ["GcLogFacts", "GcLogParseError", "GcPause", "parse_gc_log"]
