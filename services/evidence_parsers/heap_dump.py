#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pure-Python HPROF (heap dump) parser: shallow sizes, class ranking, retained.

Implements enough of the ``JAVA PROFILE 1.0.x`` binary format to answer the two
questions a leak investigation actually starts from: which classes hold the most
bytes, and which objects retain the most heap once reachability from GC roots is
taken into account.

Scope and honesty rules:

- Shallow size is the declared payload: the instance byte count from the class
  dump, or the element bytes of an array. JVM object headers are NOT included
  and ``shallow_excludes_object_headers`` says so in the facts, because
  pretending to include them would put a fabricated number into a report.
- Retained size needs a dominator tree over the reference graph. It is computed
  in-process only while the object count stays under
  ``max_objects_for_retained``; above that the parser reports
  ``retained_available=False`` with a reason instead of substituting shallow
  sizes for retained ones, which would be a different and false claim.
- Anything malformed -- wrong magic, truncated record, unknown heap sub-record
  -- raises HprofParseError. A heap dump is forensic evidence; half-parsed
  evidence is worse than none.
"""
from __future__ import annotations

import struct
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Sequence, Tuple

_MAGIC_PREFIX = b"JAVA PROFILE 1.0"

_TAG_STRING = 0x01
_TAG_LOAD_CLASS = 0x02
_TAG_HEAP_DUMP = 0x0C
_TAG_HEAP_DUMP_SEGMENT = 0x1C
_TAG_HEAP_DUMP_END = 0x2C

_SUB_ROOT_UNKNOWN = 0xFF
_SUB_ROOT_JNI_GLOBAL = 0x01
_SUB_ROOT_JNI_LOCAL = 0x02
_SUB_ROOT_JAVA_FRAME = 0x03
_SUB_ROOT_NATIVE_STACK = 0x04
_SUB_ROOT_STICKY_CLASS = 0x05
_SUB_ROOT_THREAD_BLOCK = 0x06
_SUB_ROOT_MONITOR_USED = 0x07
_SUB_ROOT_THREAD_OBJ = 0x08
_SUB_CLASS_DUMP = 0x20
_SUB_INSTANCE_DUMP = 0x21
_SUB_OBJECT_ARRAY_DUMP = 0x22
_SUB_PRIMITIVE_ARRAY_DUMP = 0x23

# HPROF basic type codes; 2 is "object" and uses the file's identifier size.
_TYPE_SIZES = {4: 1, 5: 2, 6: 4, 7: 8, 8: 1, 9: 2, 10: 4, 11: 8}

# Primitive array records carry an element type instead of a class object id, so
# the JVM array class name has to be derived from it. Verified against real
# `jmap -histo` output: the element type uses the JVM atype codes (4=boolean ...
# 11=long), and per-type array counts then match jmap exactly.
_PRIMITIVE_ARRAY_CLASS_NAMES = {
    4: "[Z", 5: "[C", 6: "[F", 7: "[D", 8: "[B", 9: "[S", 10: "[I", 11: "[J",
}

# Synthetic class ids for primitive arrays; real class object ids are unsigned.
def _primitive_class_id(element_type: int) -> int:
    return -element_type

DEFAULT_MAX_OBJECTS_FOR_RETAINED = 200_000
DEFAULT_TOP_N = 10

_SYNTHETIC_ROOT = object()


class HprofParseError(ValueError):
    """Raised when the bytes are not a readable HPROF heap dump."""

    def __init__(self, message: str, reason: str = "malformed"):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ClassShare:
    class_name: str
    instance_count: int
    shallow_bytes: int
    percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "class_name": self.class_name,
            "instance_count": self.instance_count,
            "shallow_bytes": self.shallow_bytes,
            "percent": self.percent,
        }


@dataclass(frozen=True)
class RetainedShare:
    object_id: int
    class_name: str
    retained_bytes: int
    percent: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "object_id": self.object_id,
            "class_name": self.class_name,
            "retained_bytes": self.retained_bytes,
            "percent": self.percent,
        }


@dataclass(frozen=True)
class HeapFacts:
    identifier_size: int
    format_version: str
    object_count: int
    class_count: int
    root_count: int
    total_shallow_bytes: int
    shallow_excludes_object_headers: bool
    top_classes_by_shallow: Tuple[ClassShare, ...]
    retained_available: bool
    retained_reason: str
    top_retained: Tuple[RetainedShare, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "identifier_size": self.identifier_size,
            "format_version": self.format_version,
            "object_count": self.object_count,
            "class_count": self.class_count,
            "root_count": self.root_count,
            "total_shallow_bytes": self.total_shallow_bytes,
            "shallow_excludes_object_headers": self.shallow_excludes_object_headers,
            "top_classes_by_shallow": [item.to_dict() for item in self.top_classes_by_shallow],
            "retained_available": self.retained_available,
            "retained_reason": self.retained_reason,
            "top_retained": [item.to_dict() for item in self.top_retained],
        }


@dataclass
class _ClassRecord:
    instance_size: int
    fields: List[Tuple[int, int]] = field(default_factory=list)
    super_id: int = 0


class _Reader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    @property
    def pos(self) -> int:
        return self._pos

    def remaining(self) -> int:
        return len(self._data) - self._pos

    def take(self, count: int) -> bytes:
        if count < 0 or self._pos + count > len(self._data):
            raise HprofParseError(
                f"truncated record: wanted {count} bytes at offset {self._pos}",
                reason="truncated",
            )
        chunk = self._data[self._pos:self._pos + count]
        self._pos += count
        return chunk

    def u1(self) -> int:
        return self.take(1)[0]

    def u2(self) -> int:
        return struct.unpack(">H", self.take(2))[0]

    def u4(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def u8(self) -> int:
        return struct.unpack(">Q", self.take(8))[0]

    def identifier(self, size: int) -> int:
        if size == 4:
            return self.u4()
        if size == 8:
            return self.u8()
        raise HprofParseError(f"unsupported identifier size {size}")

    def skip(self, count: int) -> None:
        self.take(count)


def _type_size(type_code: int, identifier_size: int) -> int:
    if type_code == 2:
        return identifier_size
    size = _TYPE_SIZES.get(type_code)
    if size is None:
        raise HprofParseError(f"unknown basic type code {type_code}")
    return size


def _dominators(
    node_ids: Sequence[int],
    edges: Dict[int, List[int]],
    roots: Sequence[int],
) -> Tuple[Dict[int, int], set]:
    """Iterative dominator tree (Cooper-Harvey-Kennedy).

    A synthetic root joins all GC roots so a dump with several roots still
    yields one tree. Returns (child -> immediate dominator, reachable nodes);
    edges whose dominator is the synthetic root are omitted from the map.
    Unreachable objects are excluded from the reachable set: a retained size
    for an object no root can reach is meaningless, and ranking it would put a
    fabricated leak suspect into a report.
    """
    nodes = set(node_ids)
    order: List[Any] = [_SYNTHETIC_ROOT]
    index_of: Dict[Any, int] = {_SYNTHETIC_ROOT: 0}
    seen = {_SYNTHETIC_ROOT}
    queue: deque = deque()
    for root in roots:
        if root in nodes and root not in seen:
            seen.add(root)
            queue.append(root)
    while queue:
        node = queue.popleft()
        index_of[node] = len(order)
        order.append(node)
        for nxt in edges.get(node, ()):
            if nxt in nodes and nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)

    if len(order) == 1:
        return {}, set()

    preds: Dict[int, List[int]] = {i: [] for i in range(len(order))}
    for i, node in enumerate(order):
        outgoing = list(roots) if node is _SYNTHETIC_ROOT else edges.get(node, ())
        for nxt in outgoing:
            j = index_of.get(nxt)
            if j is not None:
                preds[j].append(i)

    undefined = -1
    idom: List[int] = [undefined] * len(order)
    idom[0] = 0
    changed = True
    while changed:
        changed = False
        for i in range(1, len(order)):
            processed = [p for p in preds[i] if idom[p] != undefined]
            if not processed:
                continue
            new = processed[0]
            for p in processed[1:]:
                new = _intersect(idom, new, p)
            if idom[i] != new:
                idom[i] = new
                changed = True

    return (
        {
            order[i]: order[idom[i]]
            for i in range(1, len(order))
            if idom[i] != undefined and order[idom[i]] is not _SYNTHETIC_ROOT
        },
        seen - {_SYNTHETIC_ROOT},
    )


def _intersect(idom: List[int], a: int, b: int) -> int:
    while a != b:
        while a > b:
            a = idom[a]
        while b > a:
            b = idom[b]
    return a


def parse_hprof_bytes(
    data: bytes,
    *,
    top_n: int = DEFAULT_TOP_N,
    max_objects_for_retained: int = DEFAULT_MAX_OBJECTS_FOR_RETAINED,
) -> HeapFacts:
    """Parse HPROF bytes into heap facts. Raises HprofParseError when unusable."""
    if not isinstance(data, (bytes, bytearray)):
        raise HprofParseError("heap dump must be bytes")
    raw = bytes(data)
    if not raw.startswith(_MAGIC_PREFIX):
        raise HprofParseError("not an HPROF heap dump: bad magic", reason="unsupported_format")
    nul = raw.find(b"\x00", 0, 64)
    if nul == -1:
        raise HprofParseError("not an HPROF heap dump: unterminated version string",
                              reason="unsupported_format")
    version_text = raw[:nul].decode("ascii", errors="replace")
    reader = _Reader(raw[nul + 1:])
    identifier_size = reader.u4()
    if identifier_size not in (4, 8):
        raise HprofParseError(f"unsupported identifier size {identifier_size}")
    reader.skip(8)  # timestamp

    strings: Dict[int, str] = {}
    class_name_id: Dict[int, int] = {}
    classes: Dict[int, _ClassRecord] = {}
    shallow: Dict[int, int] = {}
    class_of: Dict[int, int] = {}
    edges: Dict[int, List[int]] = {}
    roots: List[int] = []

    while reader.remaining() >= 9:
        tag = reader.u1()
        reader.skip(4)  # record timestamp
        length = reader.u4()
        body = reader.take(length)
        sub = _Reader(body)

        if tag == _TAG_STRING:
            string_id = sub.identifier(identifier_size)
            strings[string_id] = sub.take(sub.remaining()).decode("utf-8", errors="replace")
        elif tag == _TAG_LOAD_CLASS:
            sub.u4()  # serial
            class_object_id = sub.identifier(identifier_size)
            sub.u4()  # stack trace serial
            class_name_id[class_object_id] = sub.identifier(identifier_size)
        elif tag in (_TAG_HEAP_DUMP, _TAG_HEAP_DUMP_SEGMENT):
            _parse_heap_segment(sub, identifier_size, classes, shallow, class_of, edges, roots)
        elif tag == _TAG_HEAP_DUMP_END:
            continue
        else:
            continue

    if not shallow:
        raise HprofParseError("heap dump contains no object records", reason="unsupported_format")

    limit = max(1, min(int(top_n or DEFAULT_TOP_N), 100))
    per_class: Dict[int, List[int]] = {}
    for object_id, size in shallow.items():
        bucket = per_class.setdefault(class_of.get(object_id, 0), [0, 0])
        bucket[0] += 1
        bucket[1] += size
    total = sum(shallow.values())

    def _class_name(class_id: int) -> str:
        if class_id < 0:
            return _PRIMITIVE_ARRAY_CLASS_NAMES.get(
                -class_id, f"<primitive array type {-class_id}>"
            )
        return strings.get(class_name_id.get(class_id, 0), f"<class {class_id:#x}>").replace("/", ".")

    ranked = sorted(per_class.items(), key=lambda kv: (-kv[1][1], kv[0]))[:limit]
    top_classes = tuple(
        ClassShare(
            class_name=_class_name(class_id),
            instance_count=count,
            shallow_bytes=bytes_total,
            percent=round(bytes_total * 100.0 / total, 2),
        )
        for class_id, (count, bytes_total) in ranked
    )

    retained_available = False
    retained_reason = ""
    top_retained: Tuple[RetainedShare, ...] = ()
    if len(shallow) > max_objects_for_retained:
        retained_reason = (
            f"object count {len(shallow)} exceeds max_objects_for_retained "
            f"{max_objects_for_retained}; retained sizes not computed in-process"
        )
    else:
        graph_nodes = tuple(set(shallow) | set(classes))
        idom, reachable = _dominators(graph_nodes, edges, roots)
        if not reachable:
            retained_reason = "no GC root reaches any parsed object; retained sizes undefined"
        else:
            retained = {oid: shallow.get(oid, 0) for oid in reachable}
            children: Dict[int, List[int]] = {}
            for child, parent in idom.items():
                children.setdefault(parent, []).append(child)
            tree_roots = [oid for oid in reachable if oid not in idom]
            # Postorder: a node's retained size is only complete once every
            # dominated subtree has been folded in. Sorting by size would not
            # guarantee children are processed before their parents.
            for tree_root in tree_roots:
                stack: List[Tuple[int, bool]] = [(tree_root, False)]
                while stack:
                    node, expanded = stack.pop()
                    if expanded:
                        parent = idom.get(node)
                        if parent is not None and parent in retained:
                            retained[parent] += retained[node]
                        continue
                    stack.append((node, True))
                    stack.extend((child, False) for child in children.get(node, ()))
            ranked_retained = sorted(retained.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
            top_retained = tuple(
                RetainedShare(
                    object_id=object_id,
                    class_name=_class_name(
                        object_id if object_id in classes else class_of.get(object_id, 0)
                    ),
                    retained_bytes=bytes_total,
                    percent=round(bytes_total * 100.0 / total, 2),
                )
                for object_id, bytes_total in ranked_retained
            )
            retained_available = True
            retained_reason = "dominator tree computed over the parsed reference graph"

    return HeapFacts(
        identifier_size=identifier_size,
        format_version=version_text,
        object_count=len(shallow),
        class_count=len(classes),
        root_count=len(roots),
        total_shallow_bytes=total,
        shallow_excludes_object_headers=True,
        top_classes_by_shallow=top_classes,
        retained_available=retained_available,
        retained_reason=retained_reason,
        top_retained=top_retained,
    )


def _parse_heap_segment(
    sub: _Reader,
    identifier_size: int,
    classes: Dict[int, _ClassRecord],
    shallow: Dict[int, int],
    class_of: Dict[int, int],
    edges: Dict[int, List[int]],
    roots: List[int],
) -> None:
    while sub.remaining() >= 1:
        tag = sub.u1()
        if tag == _SUB_ROOT_UNKNOWN or tag == _SUB_ROOT_STICKY_CLASS or tag == _SUB_ROOT_MONITOR_USED:
            roots.append(sub.identifier(identifier_size))
        elif tag == _SUB_ROOT_JNI_GLOBAL:
            roots.append(sub.identifier(identifier_size))
            sub.identifier(identifier_size)
        elif tag in (_SUB_ROOT_JNI_LOCAL, _SUB_ROOT_JAVA_FRAME, _SUB_ROOT_NATIVE_STACK):
            roots.append(sub.identifier(identifier_size))
            sub.u4()
            sub.u4()
        elif tag == _SUB_ROOT_THREAD_BLOCK:
            roots.append(sub.identifier(identifier_size))
            sub.u4()
        elif tag == _SUB_ROOT_THREAD_OBJ:
            roots.append(sub.identifier(identifier_size))
            sub.u4()
            sub.u4()
        elif tag == _SUB_CLASS_DUMP:
            _parse_class_dump(sub, identifier_size, classes, edges)
        elif tag == _SUB_INSTANCE_DUMP:
            object_id = sub.identifier(identifier_size)
            sub.u4()  # stack trace serial
            class_id = sub.identifier(identifier_size)
            byte_count = sub.u4()
            values = sub.take(byte_count)
            shallow[object_id] = byte_count
            class_of[object_id] = class_id
            _collect_instance_references(values, class_id, classes, identifier_size, object_id, edges)
        elif tag == _SUB_OBJECT_ARRAY_DUMP:
            object_id = sub.identifier(identifier_size)
            sub.u4()  # stack trace serial
            count = sub.u4()
            class_id = sub.identifier(identifier_size)
            elements = [sub.identifier(identifier_size) for _ in range(count)]
            shallow[object_id] = count * identifier_size
            class_of[object_id] = class_id
            refs = [element for element in elements if element]
            if refs:
                edges.setdefault(object_id, []).extend(refs)
        elif tag == _SUB_PRIMITIVE_ARRAY_DUMP:
            object_id = sub.identifier(identifier_size)
            sub.u4()  # stack trace serial
            count = sub.u4()
            element_type = sub.u1()
            element_size = _type_size(element_type, identifier_size)
            sub.skip(count * element_size)
            shallow[object_id] = count * element_size
            class_of[object_id] = _primitive_class_id(element_type)
        else:
            raise HprofParseError(
                f"unknown heap dump sub-record 0x{tag:02x} at offset {sub.pos}",
                reason="unsupported_format",
            )


def _parse_class_dump(
    sub: _Reader,
    identifier_size: int,
    classes: Dict[int, _ClassRecord],
    edges: Dict[int, List[int]],
) -> None:
    class_id = sub.identifier(identifier_size)
    sub.u4()  # stack trace serial
    super_id = sub.identifier(identifier_size)
    loader_id = sub.identifier(identifier_size)
    signers_id = sub.identifier(identifier_size)
    protection_domain_id = sub.identifier(identifier_size)
    sub.identifier(identifier_size)  # reserved
    sub.identifier(identifier_size)  # reserved
    instance_size = sub.u4()

    refs = [value for value in (super_id, loader_id, signers_id, protection_domain_id) if value]
    constant_pool_count = sub.u2()
    for _ in range(constant_pool_count):  # constant pool
        sub.u2()
        type_code = sub.u1()
        if type_code == 2:
            value = sub.identifier(identifier_size)
            if value:
                refs.append(value)
        else:
            sub.skip(_type_size(type_code, identifier_size))
    static_field_count = sub.u2()
    for _ in range(static_field_count):  # static fields
        sub.identifier(identifier_size)
        type_code = sub.u1()
        if type_code == 2:
            value = sub.identifier(identifier_size)
            if value:
                refs.append(value)
        else:
            sub.skip(_type_size(type_code, identifier_size))

    fields = []
    field_count = sub.u2()
    for _ in range(field_count):
        name_id = sub.identifier(identifier_size)
        fields.append((name_id, sub.u1()))

    classes[class_id] = _ClassRecord(instance_size=instance_size, fields=fields, super_id=super_id)
    if refs:
        edges.setdefault(class_id, []).extend(refs)


def _collect_instance_references(
    values: bytes,
    class_id: int,
    classes: Dict[int, _ClassRecord],
    identifier_size: int,
    object_id: int,
    edges: Dict[int, List[int]],
) -> None:
    chain: List[_ClassRecord] = []
    current = class_id
    guard = 0
    while current and current in classes and guard < 64:
        chain.append(classes[current])
        current = classes[current].super_id
        guard += 1

    layout: List[int] = []
    for record in reversed(chain):
        layout.extend(type_code for _, type_code in record.fields)

    reader = _Reader(values)
    refs: List[int] = []
    for type_code in layout:
        if type_code == 2:
            reference = reader.identifier(identifier_size)
            if reference:
                refs.append(reference)
        else:
            reader.skip(_type_size(type_code, identifier_size))
    if refs:
        edges.setdefault(object_id, []).extend(refs)


__all__ = ["ClassShare", "HeapFacts", "HprofParseError", "RetainedShare", "parse_hprof_bytes"]
