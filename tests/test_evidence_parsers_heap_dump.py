#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HPROF 解析契约测试（Phase B / B4）。

没有真实 heap dump 可用，故用一个小写入器按 JAVA PROFILE 1.0.2 二进制格式
**合成** dump。合成拓扑：

    root ── Holder(0x1000, 4B) ── Leaf(0x2000, 4B) ── byte[100](0x3000)
           byte[50](0x4000)  ← 不可达，不得出现在 retained 排名中

期望 retained：byte[100]=100，Leaf=104，Holder=108。
"""
from __future__ import annotations

import struct

import pytest

from services.evidence_parsers import HprofParseError, parse_hprof_bytes

HOLDER, LEAF = 0x100, 0x200
OBJ_H, OBJ_L, OBJ_P, OBJ_U = 0x1000, 0x2000, 0x3000, 0x4000
S_HOLDER, S_LEAF, S_FIELD = 1, 2, 3


def _u1(value):
    return bytes([value])


def _u2(value):
    return struct.pack(">H", value)


def _u4(value):
    return struct.pack(">I", value)


def _u8(value):
    return struct.pack(">Q", value)


def _id(value):
    return _u4(value)


def _record(tag, body):
    return _u1(tag) + _u4(0) + _u4(len(body)) + body


def _string(sid, text):
    return _record(0x01, _id(sid) + text.encode("utf-8"))


def _load_class(serial, cid, name_sid):
    return _record(0x02, _u4(serial) + _id(cid) + _u4(0) + _id(name_sid))


def _class_dump(cid, super_id, instance_size, fields):
    body = _id(cid) + _u4(0) + _id(super_id) + _id(0) * 5 + _u4(instance_size)
    body += _u2(0) + _u2(0) + _u2(len(fields))
    for name_sid, type_code in fields:
        body += _id(name_sid) + _u1(type_code)
    return _u1(0x20) + body


def _instance(iid, cid, values):
    return _u1(0x21) + _id(iid) + _u4(0) + _id(cid) + _u4(len(values)) + values


def _primitive_array(iid, payload):
    return _u1(0x23) + _id(iid) + _u4(0) + _u4(len(payload)) + _u1(8) + payload


def _root_java_frame(iid):
    return _u1(0x03) + _id(iid) + _u4(1) + _u4(1)


def _dump(*extra_segment_bytes):
    segment = (
        _root_java_frame(OBJ_H)
        + _class_dump(HOLDER, 0, 4, [(S_FIELD, 2)])
        + _class_dump(LEAF, 0, 4, [(S_FIELD, 2)])
        + _instance(OBJ_H, HOLDER, _id(OBJ_L))
        + _instance(OBJ_L, LEAF, _id(OBJ_P))
        + _primitive_array(OBJ_P, b"x" * 100)
        + _primitive_array(OBJ_U, b"y" * 50)
        + b"".join(extra_segment_bytes)
    )
    return (
        b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0)
        + _string(S_HOLDER, "com/example/Holder")
        + _string(S_LEAF, "com/example/Leaf")
        + _string(S_FIELD, "next")
        + _load_class(1, HOLDER, S_HOLDER)
        + _load_class(2, LEAF, S_LEAF)
        + _record(0x0C, segment)
    )


def test_header_and_shape():
    facts = parse_hprof_bytes(_dump())

    assert facts.format_version == "JAVA PROFILE 1.0.2"
    assert facts.identifier_size == 4
    assert facts.object_count == 4
    assert facts.class_count == 2
    assert facts.root_count == 1
    assert facts.total_shallow_bytes == 158
    assert facts.shallow_excludes_object_headers is True


def test_class_ranking_by_shallow_bytes():
    facts = parse_hprof_bytes(_dump())
    top = facts.top_classes_by_shallow[0]

    # 两个原始数组（byte[100] + byte[50]）合计 150，居首
    assert top.shallow_bytes == 150
    assert top.instance_count == 2
    assert top.percent == round(150 * 100.0 / 158, 2)
    names = {item.class_name for item in facts.top_classes_by_shallow}
    assert "com.example.Holder" in names


def test_retained_follows_the_dominator_tree():
    facts = parse_hprof_bytes(_dump())

    assert facts.retained_available is True
    by_id = {item.object_id: item.retained_bytes for item in facts.top_retained}
    assert by_id[OBJ_P] == 100
    assert by_id[OBJ_L] == 104
    assert by_id[OBJ_H] == 108
    assert facts.top_retained[0].object_id == OBJ_H
    assert facts.top_retained[0].class_name == "com.example.Holder"


def test_unreachable_objects_are_excluded_from_retained():
    facts = parse_hprof_bytes(_dump())

    assert OBJ_U not in {item.object_id for item in facts.top_retained}
    # 但不可达对象仍计入已解析对象与浅层总量，不能被悄悄丢弃
    assert facts.object_count == 4
    assert facts.total_shallow_bytes == 158


def test_retained_is_capped_rather_than_faked():
    facts = parse_hprof_bytes(_dump(), max_objects_for_retained=2)

    assert facts.retained_available is False
    assert "exceeds max_objects_for_retained" in facts.retained_reason
    assert facts.top_retained == ()
    # 浅层统计不受上限影响
    assert facts.total_shallow_bytes == 158


def test_no_roots_means_retained_undefined_not_zero():
    segment = (
        _class_dump(HOLDER, 0, 4, [(S_FIELD, 2)])
        + _instance(OBJ_H, HOLDER, b"\x00\x00\x00\x00")
    )
    data = (
        b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0)
        + _string(S_HOLDER, "com/example/Holder")
        + _string(S_FIELD, "next")
        + _load_class(1, HOLDER, S_HOLDER)
        + _record(0x0C, segment)
    )

    facts = parse_hprof_bytes(data)

    assert facts.root_count == 0
    assert facts.retained_available is False
    assert "no GC root" in facts.retained_reason


@pytest.mark.parametrize("bad,reason", [
    (b"NOT A HEAP DUMP AT ALL" + b"\x00" * 32, "unsupported_format"),
    (b"JAVA PROFILE 1.0.2\x00" + _u4(3) + _u8(0), "malformed"),
])
def test_bad_header_fails_closed(bad, reason):
    with pytest.raises(HprofParseError) as excinfo:
        parse_hprof_bytes(bad)
    assert excinfo.value.reason == reason


def test_truncated_record_fails_closed():
    data = _dump()
    with pytest.raises(HprofParseError) as excinfo:
        parse_hprof_bytes(data[:-6])
    assert excinfo.value.reason == "truncated"


def test_heap_without_objects_fails_closed():
    data = b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0) + _record(0x0C, b"")

    with pytest.raises(HprofParseError) as excinfo:
        parse_hprof_bytes(data)
    assert excinfo.value.reason == "unsupported_format"


def test_unknown_heap_subrecord_fails_closed():
    with pytest.raises(HprofParseError) as excinfo:
        parse_hprof_bytes(_dump(_u1(0x7E) + b"\x00" * 8))
    assert excinfo.value.reason == "unsupported_format"


def test_non_bytes_input_fails_closed():
    with pytest.raises(HprofParseError):
        parse_hprof_bytes("not bytes")


def test_to_dict_is_json_friendly():
    import json

    payload = parse_hprof_bytes(_dump()).to_dict()
    round_tripped = json.loads(json.dumps(payload, ensure_ascii=False))

    assert round_tripped["object_count"] == 4
    assert round_tripped["top_retained"][0]["retained_bytes"] == 108
