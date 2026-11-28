#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thread dump analysis: deadlock cycles, lock contention ranking, hot stacks.

Replaces the previous ``thread_text.lower().count("deadlock")`` heuristic, which
counted occurrences of a word in rendered text and therefore reported a
"deadlock" for any dump whose Arthas ``thread -b`` appendix merely mentioned the
word, and zero for a real cycle rendered without it.

The wait-for graph is built from the structured dump:

- an edge ``T -> U`` exists when thread ``T`` is blocked/waiting on a lock that
  thread ``U`` holds;
- the owner is resolved from ``lockOwnerId`` / ``lockOwnerName`` when the dump
  carries them (authoritative), otherwise by matching the identity hash in
  ``lockName`` against ``lockedMonitors[].identityHashCode``;
- edges that cannot be resolved to a holder are counted in
  ``unresolved_wait_edges`` instead of being dropped, so a false negative is
  visible rather than silent. A detector that quietly finds nothing is worse
  than one that says how much it could not see.

Only detection and counting happen here. Whether a cycle is a bug, and whether
a contended lock matters, are judgement calls left to a human or the rule
engine.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

# States in which a thread is waiting to acquire a monitor.
_WAITING_STATES = frozenset({"BLOCKED", "WAITING", "TIMED_WAITING"})

# "java.lang.Object@1a2b3c4d" or "lock@0x1a2b3c4d"
_IDENTITY_IN_LOCK_NAME = re.compile(r"@0?x?([0-9a-fA-F]+)\s*$")
_THREAD_HEADER = re.compile(r'^"(?P<name>.+)"\s+#(?P<id>\d+)(?P<rest>.*)$')
_THREAD_STATE = re.compile(r"^\s*java\.lang\.Thread\.State:\s*([A-Z_]+)")
_STACK_FRAME = re.compile(
    r"^\s*at\s+(?:[^\s/]+/)?(?P<class>[\w.$]+)\.(?P<method>[\w$<>]+)\((?P<location>.*)\)\s*$"
)
_LOCK_LINE = re.compile(
    r"^\s*-\s*(?P<kind>waiting to lock|locked)\s+<(?P<identity>0x[0-9a-fA-F]+)>\s+\(a\s+(?P<class>[^)]+)\)"
)
_DEADLOCK_LOCK = re.compile(r"^[\w.$]+@(0x[0-9a-fA-F]+)\s*$")
_DEADLOCK_HOLDER = re.compile(r"^\s*held by:\s*(.+?)\s*$")


class ThreadDumpParseError(ValueError):
    """Raised when the input is not a usable structured thread dump."""


@dataclass(frozen=True)
class DeadlockCycle:
    thread_ids: Tuple[str, ...]
    thread_names: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {"thread_ids": list(self.thread_ids), "thread_names": list(self.thread_names)}


@dataclass(frozen=True)
class LockContention:
    lock: str
    blocked_threads: Tuple[str, ...]
    holder: str

    @property
    def blocked_count(self) -> int:
        return len(self.blocked_threads)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lock": self.lock,
            "blocked_count": self.blocked_count,
            "blocked_threads": list(self.blocked_threads),
            "holder": self.holder,
        }


@dataclass(frozen=True)
class HotFrame:
    frame: str
    dumps_present: int
    occurrences: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "frame": self.frame,
            "dumps_present": self.dumps_present,
            "occurrences": self.occurrences,
        }


@dataclass(frozen=True)
class ThreadDumpFacts:
    thread_count: int
    state_counts: Dict[str, int]
    deadlock_cycles: Tuple[DeadlockCycle, ...]
    lock_contention: Tuple[LockContention, ...]
    unresolved_wait_edges: int
    waiting_thread_count: int

    @property
    def deadlock_count(self) -> int:
        return len(self.deadlock_cycles)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "thread_count": self.thread_count,
            "state_counts": dict(self.state_counts),
            "deadlock_cycles": [item.to_dict() for item in self.deadlock_cycles],
            "deadlock_count": self.deadlock_count,
            "lock_contention": [item.to_dict() for item in self.lock_contention],
            "unresolved_wait_edges": self.unresolved_wait_edges,
            "waiting_thread_count": self.waiting_thread_count,
        }


def _thread_id(thread: Mapping[str, Any]) -> str:
    raw = thread.get("id")
    if raw is None:
        raw = thread.get("threadId") or thread.get("name") or ""
    return str(raw)


def _thread_name(thread: Mapping[str, Any]) -> str:
    return str(thread.get("name") or _thread_id(thread))


def _normalize_identity(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text[2:] if text.startswith("0x") else text


def _lock_identity(lock_name: Any) -> str:
    """Extract the identity hash from a lockName such as java.lang.Object@1a2b."""
    match = _IDENTITY_IN_LOCK_NAME.search(str(lock_name or "").strip())
    return _normalize_identity(match.group(1)) if match else ""


def _held_identities(thread: Mapping[str, Any]) -> set:
    identities = set()
    for monitor in thread.get("lockedMonitors") or []:
        if isinstance(monitor, Mapping):
            identity = _normalize_identity(monitor.get("identityHashCode"))
            if identity:
                identities.add(identity)
    for sync in thread.get("lockedSynchronizers") or []:
        if isinstance(sync, Mapping):
            identity = _normalize_identity(sync.get("identityHashCode"))
            if identity:
                identities.add(identity)
    return identities


def _validate_threads(threads: Any) -> List[Mapping[str, Any]]:
    if not isinstance(threads, Sequence) or isinstance(threads, (str, bytes)):
        raise ThreadDumpParseError("thread dump must be a list of thread objects")
    normalized = [item for item in threads if isinstance(item, Mapping)]
    if len(normalized) != len(threads):
        raise ThreadDumpParseError("every thread entry must be an object")
    if not normalized:
        raise ThreadDumpParseError("thread dump contains no threads")
    return normalized


def _build_wait_edges(
    threads: List[Mapping[str, Any]],
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str], int]:
    """Return (waiter -> owner id, waiter -> lock label, lock -> holder id, unresolved)."""
    by_id = {_thread_id(thread): thread for thread in threads}
    id_by_name = {_thread_name(thread): _thread_id(thread) for thread in threads}
    holder_by_identity: Dict[str, str] = {}
    holder_by_lock_label: Dict[str, str] = {}
    for thread in threads:
        owner = _thread_id(thread)
        for identity in _held_identities(thread):
            holder_by_identity.setdefault(identity, owner)
        for monitor in thread.get("lockedMonitors") or []:
            if isinstance(monitor, Mapping) and monitor.get("className"):
                holder_by_lock_label.setdefault(str(monitor["className"]), owner)

    edges: Dict[str, str] = {}
    locks: Dict[str, str] = {}
    holder_by_lock: Dict[str, str] = {}
    unresolved = 0
    for thread in threads:
        state = str(thread.get("state") or "").upper()
        if state not in _WAITING_STATES:
            continue
        lock_name = thread.get("lockName")
        if not lock_name:
            continue
        owner_id = thread.get("lockOwnerId")
        owner_name = thread.get("lockOwnerName")
        owner_hint = "" if owner_id is None else str(owner_id).strip()
        # 条件队列 / LockSupport.park 之类的等待本来就没有持锁者：JMX 报
        # lockOwnerId=-1 且不给 lockOwnerName。这类等待永远解析不出 holder，计入
        # unresolved 会让每一份正常 dump 都告警「死锁检测可能漏报」。真正需要告警的
        # 是 BLOCKED（必然有人持锁却对不上号）或给了 owner 线索却找不到的情况。
        if not owner_name and owner_hint in ("", "-1") and state != "BLOCKED":
            continue

        waiter = _thread_id(thread)
        lock_label = str(lock_name)
        locks[waiter] = lock_label

        resolved = ""
        if owner_id is not None and str(owner_id) in by_id and str(owner_id) != waiter:
            resolved = str(owner_id)
        elif owner_name and str(owner_name) in id_by_name:
            candidate = id_by_name[str(owner_name)]
            resolved = candidate if candidate != waiter else ""
        else:
            identity = _lock_identity(lock_label)
            if identity and identity in holder_by_identity:
                candidate = holder_by_identity[identity]
                resolved = candidate if candidate != waiter else ""
            else:
                label = lock_label.split("@")[0].strip()
                if label and label in holder_by_lock_label:
                    candidate = holder_by_lock_label[label]
                    resolved = candidate if candidate != waiter else ""

        if resolved:
            edges[waiter] = resolved
            holder_by_lock[lock_label] = resolved
        else:
            unresolved += 1
    return edges, locks, holder_by_lock, unresolved


def _find_cycles(edges: Mapping[str, str]) -> List[Tuple[str, ...]]:
    """Enumerate distinct cycles in a functional waiter -> owner graph."""
    cycles: List[Tuple[str, ...]] = []
    seen_cycle_keys = set()
    for start in edges:
        path: List[str] = []
        visited = set()
        node: str = start
        while node and node not in visited:
            visited.add(node)
            path.append(node)
            node = edges.get(node, "")
        if node and node in visited:
            index = path.index(node)
            cycle = tuple(path[index:])
            key = frozenset(cycle)
            if len(cycle) >= 2 and key not in seen_cycle_keys:
                seen_cycle_keys.add(key)
                cycles.append(cycle)
    return cycles


def parse_jstack_text(text: str) -> List[Dict[str, Any]]:
    """Parse HotSpot ``jstack`` text into the structured thread contract."""
    if not isinstance(text, str) or not text.strip():
        raise ThreadDumpParseError("thread dump text is required")

    threads: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    deadlock_lock = ""
    in_deadlock = False

    def finish_waiting_lock(identity: str, holder_name: str) -> None:
        for thread in threads:
            if _lock_identity(thread.get("lockName")) == _normalize_identity(identity):
                thread["lockOwnerName"] = holder_name
                thread["lockOwnerId"] = next(
                    (item["id"] for item in threads if item.get("name") == holder_name),
                    -1,
                )

    for line in text.splitlines():
        if line.startswith("Found ") and "deadlock" in line.lower():
            in_deadlock = True
        if in_deadlock:
            lock_match = _DEADLOCK_LOCK.match(line.strip())
            if lock_match:
                deadlock_lock = lock_match.group(1)
                continue
            holder_match = _DEADLOCK_HOLDER.match(line)
            if holder_match and deadlock_lock:
                finish_waiting_lock(deadlock_lock, holder_match.group(1))
                deadlock_lock = ""
                continue

        header = _THREAD_HEADER.match(line)
        if header:
            rest = header.group("rest")
            current = {
                "id": int(header.group("id")),
                "name": header.group("name"),
                "daemon": " daemon " in f" {rest} ",
                "priority": int(match.group(1)) if (match := re.search(r"\bprio=(\d+)", rest)) else 5,
                "state": "UNKNOWN",
                "stackTrace": [],
                "lockedMonitors": [],
            }
            threads.append(current)
            continue
        if current is None:
            continue

        state_match = _THREAD_STATE.match(line)
        if state_match:
            current["state"] = state_match.group(1)
            continue
        frame_match = _STACK_FRAME.match(line)
        if frame_match:
            location = frame_match.group("location")
            line_match = re.search(r":(\d+)\)?$", location)
            native = location == "Native Method"
            unknown = location in {"Unknown Source", "Compiled Code"}
            current["stackTrace"].append({
                "className": frame_match.group("class"),
                "methodName": frame_match.group("method"),
                "fileName": "" if native or unknown else location.rsplit(":", 1)[0],
                "lineNumber": int(line_match.group(1)) if line_match else (-2 if native else -1),
            })
            continue
        lock_match = _LOCK_LINE.match(line)
        if lock_match:
            identity = lock_match.group("identity")
            class_name = lock_match.group("class").strip()
            if lock_match.group("kind") == "waiting to lock":
                current["lockName"] = f"{class_name}@{identity}"
            else:
                current["lockedMonitors"].append({
                    "identityHashCode": identity,
                    "className": class_name,
                })

    if not threads or any(thread["state"] == "UNKNOWN" for thread in threads):
        raise ThreadDumpParseError("input does not contain recognizable jstack thread records")
    return threads


def analyze_thread_dump(threads: Any, *, top_locks: int = 10) -> ThreadDumpFacts:
    """Analyse one structured thread dump into facts.

    Raises:
        ThreadDumpParseError: input is not a non-empty list of thread objects.
    """
    normalized = _validate_threads(threads)
    limit = max(1, min(int(top_locks or 10), 100))

    state_counts: Dict[str, int] = {}
    for thread in normalized:
        state = str(thread.get("state") or "UNKNOWN").upper()
        state_counts[state] = state_counts.get(state, 0) + 1

    edges, locks, holder_by_lock, unresolved = _build_wait_edges(normalized)
    names_by_id = {_thread_id(thread): _thread_name(thread) for thread in threads}

    cycles = [
        DeadlockCycle(
            thread_ids=cycle,
            thread_names=tuple(names_by_id.get(tid, tid) for tid in cycle),
        )
        for cycle in _find_cycles(edges)
    ]

    contention: Dict[str, List[str]] = {}
    for waiter, lock in locks.items():
        if waiter in edges:
            contention.setdefault(lock, []).append(names_by_id.get(waiter, waiter))
    ranked = sorted(contention.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:limit]
    lock_contention = tuple(
        LockContention(
            lock=lock,
            blocked_threads=tuple(sorted(waiters)),
            holder=names_by_id.get(holder_by_lock.get(lock, ""), ""),
        )
        for lock, waiters in ranked
    )

    waiting = sum(
        1 for thread in normalized
        if str(thread.get("state") or "").upper() in _WAITING_STATES
    )

    return ThreadDumpFacts(
        thread_count=len(normalized),
        state_counts=state_counts,
        deadlock_cycles=tuple(cycles),
        lock_contention=lock_contention,
        unresolved_wait_edges=unresolved,
        waiting_thread_count=waiting,
    )


def aggregate_hot_frames(
    dumps: Iterable[Any],
    *,
    min_dumps: int = 2,
    top_frames: int = 10,
) -> List[HotFrame]:
    """Find stack frames that recur across several dumps of the same target.

    A frame appearing in many independent dumps is the classic signature of a
    thread parked in a hot loop or on a contended lock; a single dump cannot
    show that. ``min_dumps`` bounds how many dumps a frame must appear in to be
    reported, so noise from one-off frames is excluded rather than ranked.
    """
    per_dump: Dict[str, Tuple[int, int]] = {}
    dump_count = 0
    for dump in dumps:
        threads = _validate_threads(dump)
        dump_count += 1
        occurrences: Dict[str, int] = {}
        for thread in threads:
            for frame in thread.get("stackTrace") or []:
                if isinstance(frame, Mapping):
                    label = f"{frame.get('className','?')}.{frame.get('methodName','?')}"
                else:
                    label = str(frame)
                occurrences[label] = occurrences.get(label, 0) + 1
        for label, count in occurrences.items():
            seen_dumps, total = per_dump.get(label, (0, 0))
            per_dump[label] = (seen_dumps + 1, total + count)

    threshold = max(2, int(min_dumps or 2))
    limit = max(1, min(int(top_frames or 10), 100))
    candidates = [
        HotFrame(frame=label, dumps_present=seen, occurrences=total)
        for label, (seen, total) in per_dump.items()
        if seen >= threshold
    ]
    candidates.sort(key=lambda item: (-item.dumps_present, -item.occurrences, item.frame))
    return candidates[:limit]


__all__ = [
    "DeadlockCycle",
    "HotFrame",
    "LockContention",
    "ThreadDumpFacts",
    "ThreadDumpParseError",
    "aggregate_hot_frames",
    "analyze_thread_dump",
]
