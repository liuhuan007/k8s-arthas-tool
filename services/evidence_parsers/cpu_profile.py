#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""async-profiler collapsed-stack parser.

Reads the ``collapsed`` output format and produces structured CPU facts: which
methods hold the most *self* samples (where CPU is actually burned), which hold
the most *total* samples (inclusive of callees), the hottest full call paths,
and how much of the profile could not be resolved to a symbol.

Format, one stack per line::

    frame;frame;frame;<sample_count>

With async-profiler's ``-t`` / ``--threads`` the thread name is prepended as an
extra first element. That is indistinguishable from an ordinary frame by
inspection alone, so the caller must declare it via ``thread_column=True``
rather than have this module guess and silently mislabel a frame as a thread.

Frames are aggregated verbatim. No package-separator or line-number
normalisation is applied, because inventing one would silently merge or split
methods that the profiler reported distinctly.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Sequence, Tuple

# async-profiler emits bracketed placeholders for frames it could not symbolise.
_UNRESOLVED_PREFIX = "[unknown"


def is_unresolved_frame(frame: str) -> bool:
    """Use the same symbol-availability rule in summaries and evidence correlation."""
    return not frame.strip() or frame.strip().startswith(_UNRESOLVED_PREFIX)

# Pilot thresholds shared by correlation and the release workload verifier.
MIN_HOTSPOT_SAMPLES = 100
MIN_HOTSPOT_SELF_PERCENT = 20

DEFAULT_TOP_N = 10
MAX_TOP_N = 100


class CpuProfileParseError(ValueError):
    """Raised when the input is not a usable collapsed-stack profile."""


@dataclass(frozen=True)
class MethodShare:
    method: str
    samples: int
    percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {"method": self.method, "samples": self.samples, "percent": self.percent}


@dataclass(frozen=True)
class CallPath:
    frames: Tuple[str, ...]
    samples: int
    percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {"frames": list(self.frames), "samples": self.samples, "percent": self.percent}


@dataclass(frozen=True)
class ThreadShare:
    thread: str
    samples: int
    percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {"thread": self.thread, "samples": self.samples, "percent": self.percent}


@dataclass(frozen=True)
class CpuProfileFacts:
    """Structured CPU profile facts. Percentages are relative to total_samples."""

    total_samples: int
    stack_count: int
    distinct_methods: int
    deepest_stack: int
    unresolved_samples: int
    unresolved_percent: float
    top_self_methods: Tuple[MethodShare, ...]
    top_total_methods: Tuple[MethodShare, ...]
    top_call_paths: Tuple[CallPath, ...]
    thread_samples: Tuple[ThreadShare, ...]
    event: str = ""

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "total_samples": self.total_samples,
            "stack_count": self.stack_count,
            "distinct_methods": self.distinct_methods,
            "deepest_stack": self.deepest_stack,
            "unresolved_samples": self.unresolved_samples,
            "unresolved_percent": self.unresolved_percent,
            "top_self_methods": [item.to_dict() for item in self.top_self_methods],
            "top_total_methods": [item.to_dict() for item in self.top_total_methods],
            "top_call_paths": [item.to_dict() for item in self.top_call_paths],
            "thread_samples": [item.to_dict() for item in self.thread_samples],
        }
        if self.event:
            payload["event"] = self.event
        return payload


def cpu_profile_headline(facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Stable Evidence fields shared by publication, recovery and release verification."""
    methods = facts.get("top_self_methods")
    top = methods[0] if isinstance(methods, list) and methods and isinstance(methods[0], dict) else {}
    headline = {
        "headline_total_samples": facts.get("total_samples") or 0,
        "headline_stack_count": facts.get("stack_count") or 0,
        "headline_top_self_method": top.get("method") or "",
        "headline_top_self_percent": top.get("percent") or 0.0,
        "headline_unresolved_percent": facts.get("unresolved_percent") or 0.0,
    }
    # Older sidecars may omit the numerator. Never manufacture it from a rounded percent.
    if "samples" in top:
        headline["headline_top_self_samples"] = top["samples"]
    return headline


def meets_hotspot_share(samples: Any, total: Any) -> bool:
    """Compare the integer ratio without rounding the displayed percentage."""
    return (type(samples) is int and type(total) is int and 0 <= samples <= total
            and total > 0 and samples * 100 >= total * MIN_HOTSPOT_SELF_PERCENT)


def headline_hotspot_share(attributes: Mapping[str, Any]) -> bool:
    """Verify current exact counts; allow legacy percentages only when unambiguous."""
    total = attributes.get("headline_total_samples")
    percent = attributes.get("headline_top_self_percent")
    if type(total) is not int or total <= 0 or type(percent) not in (int, float):
        return False
    if not MIN_HOTSPOT_SELF_PERCENT <= percent <= 100:
        return False
    if "headline_top_self_samples" in attributes:
        samples = attributes["headline_top_self_samples"]
        return meets_hotspot_share(samples, total) and _percent(samples, total) == percent
    if percent > MIN_HOTSPOT_SELF_PERCENT:
        return True
    # The largest integer count strictly below the boundary may round up to it.
    # If so, a legacy 20.00% alone cannot establish that the threshold was met.
    below = (total * MIN_HOTSPOT_SELF_PERCENT - 1) // 100
    return _percent(below, total) < MIN_HOTSPOT_SELF_PERCENT


def _percent(part: int, whole: int) -> float:
    return round(part * 100.0 / whole, 2)


def _parse_line(line: str, line_number: int, thread_column: bool) -> Tuple[str, Tuple[str, ...], int]:
    """Split one collapsed line into (thread, frames, samples).

    async-profiler writes ``frame;frame;... <count>``: the sample count is the
    last whitespace-separated token, and a line may carry a single frame with no
    separator at all. Frames themselves may contain spaces (``I2C/C2I adapters``),
    so only the final whitespace run splits the count.
    """
    pieces = line.strip().rsplit(None, 1)
    if len(pieces) < 2:
        raise CpuProfileParseError(
            f"line {line_number}: expected '<frame>[;<frame>...] <count>', got {line.strip()[:60]!r}"
        )

    body, count_text = pieces
    try:
        samples = int(count_text)
    except ValueError:
        raise CpuProfileParseError(
            f"line {line_number}: sample count is not an integer: {count_text[:40]!r}"
        ) from None
    if samples < 0:
        raise CpuProfileParseError(f"line {line_number}: negative sample count {samples}")

    elements = body.split(";")
    if not any(element.strip() for element in elements):
        raise CpuProfileParseError(f"line {line_number}: no frames preceding the sample count")

    thread = ""
    if thread_column:
        if len(elements) < 2:
            raise CpuProfileParseError(
                f"line {line_number}: thread_column=True but no frame follows the thread name"
            )
        thread = elements[0].strip()
        elements = elements[1:]

    frames = tuple(element.strip() for element in elements)
    return thread, frames, samples


def parse_collapsed_stacks(
    text: str,
    *,
    top_n: int = DEFAULT_TOP_N,
    thread_column: bool = False,
    event: str = "",
    self_counts: Dict[str, int] | None = None,
) -> CpuProfileFacts:
    """Parse async-profiler collapsed output into structured facts.

    Raises:
        CpuProfileParseError: input is empty, malformed, or carries zero samples.
            A zero-sample profile yields no facts at all; returning zeros would
            read downstream as "profiled and found no hotspot", which is a
            different and false claim.
    """
    if not isinstance(text, str):
        raise CpuProfileParseError("collapsed profile must be decoded text")

    limit = max(1, min(int(top_n or DEFAULT_TOP_N), MAX_TOP_N))

    self_samples: Dict[str, int] = {}
    total_samples: Dict[str, int] = {}
    thread_totals: Dict[str, int] = {}
    stacks: List[Tuple[Tuple[str, ...], int]] = []
    unresolved = 0
    total = 0
    deepest = 0
    line_number = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line_number += 1
        thread, frames, samples = _parse_line(line, line_number, thread_column)

        total += samples
        deepest = max(deepest, len(frames))
        stacks.append((frames, samples))

        # Self time belongs to the leaf frame only.
        leaf = frames[-1]
        self_samples[leaf] = self_samples.get(leaf, 0) + samples

        # Total (inclusive) time counts a method once per stack, however deep
        # or often it recurses within that stack.
        for frame in set(frames):
            total_samples[frame] = total_samples.get(frame, 0) + samples

        if thread:
            thread_totals[thread] = thread_totals.get(thread, 0) + samples

    if line_number == 0:
        raise CpuProfileParseError("collapsed profile is empty")
    if total <= 0:
        raise CpuProfileParseError(
            f"collapsed profile has {line_number} stack(s) but zero samples"
        )

    if self_counts is not None:
        self_counts.update(self_samples)

    # Unresolved frames are counted per stack occurrence, weighted by samples.
    for frames, samples in stacks:
        if any(is_unresolved_frame(frame) for frame in frames):
            unresolved += samples

    def _rank(counter: Mapping[str, int]) -> Tuple[MethodShare, ...]:
        ordered = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        return tuple(
            MethodShare(method=name, samples=count, percent=_percent(count, total))
            for name, count in ordered
        )

    thread_shares = tuple(
        ThreadShare(thread=name, samples=count, percent=_percent(count, total))
        for name, count in sorted(thread_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    )

    path_shares = tuple(
        CallPath(frames=frames, samples=samples, percent=_percent(samples, total))
        for frames, samples in sorted(stacks, key=lambda item: (-item[1], item[0]))[:limit]
    )

    return CpuProfileFacts(
        total_samples=total,
        stack_count=line_number,
        distinct_methods=len(total_samples),
        deepest_stack=deepest,
        unresolved_samples=unresolved,
        unresolved_percent=_percent(unresolved, total),
        top_self_methods=_rank(self_samples),
        top_total_methods=_rank(total_samples),
        top_call_paths=path_shares,
        thread_samples=thread_shares,
        event=str(event or ""),
    )


def parse_collapsed_file(path: Any, **kwargs: Any) -> CpuProfileFacts:
    """Read and parse a collapsed-stack file. Encoding errors fail closed."""
    from pathlib import Path

    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise CpuProfileParseError(f"{target.name} is not UTF-8 collapsed text: {error}") from error
    except OSError as error:
        raise CpuProfileParseError(f"cannot read {target.name}: {error}") from error
    return parse_collapsed_stacks(text, **kwargs)


__all__ = [
    "CallPath",
    "CpuProfileFacts",
    "CpuProfileParseError",
    "MethodShare",
    "ThreadShare",
    "parse_collapsed_file",
    "parse_collapsed_stacks",
]


# Bound interactive analysis separately from offline ingestion. Never rank a truncated profile.
SUMMARY_MAX_BYTES = 2 * 1024 * 1024


class ProfileTooLarge(ValueError):
    pass


def cpu_summary_facts(data: bytes, *, self_counts=None) -> Dict[str, Any]:
    if (len(data) > SUMMARY_MAX_BYTES or data.count(b";") > 150_000
            or data.count(b"\n") + data.count(b"\r") > 30_000):
        raise ProfileTooLarge
    profile = parse_collapsed_stacks(data.decode("utf-8"), event="cpu", top_n=3, self_counts=self_counts)
    lead = profile.top_self_methods[0]
    if profile.total_samples < MIN_HOTSPOT_SAMPLES:
        quality = "sparse"
    elif is_unresolved_frame(lead.method):
        quality = "unresolved"
    elif meets_hotspot_share(lead.samples, profile.total_samples):
        quality = "candidate"
    else:
        quality = "distributed"
    return {
        "total_samples": profile.total_samples,
        "minimum_samples": MIN_HOTSPOT_SAMPLES,
        "minimum_percent": MIN_HOTSPOT_SELF_PERCENT,
        "unresolved_samples": profile.unresolved_samples,
        "quality": quality,
        "methods": [dict(item.to_dict(), method=item.method[:240]) for item in profile.top_self_methods
                    if item.samples > 0],
    }


def compare_cpu_samples(before, after):
    """Rank both profiles independently, then look up each leaf across the entire other profile."""
    first, left = before
    second, right = after
    reasons = []
    if first["duration"] != second["duration"] or not first["duration"]:
        reasons.append("配置时长不一致或未知")
    if any(item["quality"] == "sparse" for item in (first, second)):
        reasons.append("样本不足")
    if any(item["quality"] == "unresolved" for item in (first, second)):
        reasons.append("首位栈帧未解析")
    rows = []
    if not reasons:
        names = {}
        for counts in (left, right):
            for name in sorted(counts, key=lambda key: (-counts[key], key))[:3]:
                if counts[name] and not is_unresolved_frame(name):
                    names[name] = None
        for name in names:
            a = left.get(name, 0) * 100 / first["total_samples"]
            b = right.get(name, 0) * 100 / second["total_samples"]
            rows.append(dict(method=name if len(name) <= 240 else name[:119] + "…" + name[-120:],
                             before=round(a, 2), after=round(b, 2), delta_pp=round(b - a, 2)))
    return dict(before=first, after=second, reasons=reasons, changes=rows)
