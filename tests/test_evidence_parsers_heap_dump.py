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


def _class_dump(
    cid,
    super_id,
    instance_size,
    fields,
    static_fields=(),
    *,
    loader_id=0,
    signers_id=0,
    protection_domain_id=0,
    constant_pool=(),
):
    body = (
        _id(cid) + _u4(0) + _id(super_id) + _id(loader_id)
        + _id(signers_id) + _id(protection_domain_id) + _id(0) * 2
        + _u4(instance_size)
    )
    body += _u2(len(constant_pool))
    for _, type_code, value in constant_pool:
        body += _u2(0) + _u1(type_code) + value
    body += _u2(len(static_fields))
    for name_sid, type_code, value in static_fields:
        body += _id(name_sid) + _u1(type_code) + value
    body += _u2(len(fields))
    for name_sid, type_code in fields:
        body += _id(name_sid) + _u1(type_code)
    return _u1(0x20) + body


def _object_array(iid, cid, elements):
    return (
        _u1(0x22) + _id(iid) + _u4(0) + _u4(len(elements))
        + _id(cid) + b"".join(_id(value) for value in elements)
    )


def _instance(iid, cid, values):
    return _u1(0x21) + _id(iid) + _u4(0) + _id(cid) + _u4(len(values)) + values


_PRIMITIVE_ELEMENT_SIZES = {4: 1, 5: 2, 6: 4, 7: 8, 8: 1, 9: 2, 10: 4, 11: 8}


def _primitive_array(iid, payload, element_type=8):
    size = _PRIMITIVE_ELEMENT_SIZES[element_type]
    assert len(payload) % size == 0, "payload must hold whole elements"
    count = len(payload) // size
    return _u1(0x23) + _id(iid) + _u4(0) + _u4(count) + _u1(element_type) + payload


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
    assert top.class_name == "[B"
    names = {item.class_name for item in facts.top_classes_by_shallow}
    assert "com.example.Holder" in names
    assert not any(name.startswith("<class") for name in names)


def test_primitive_arrays_are_named_by_element_type():
    """基本类型数组记录只带元素类型码、不带 class object id，必须由元素类型还原出
    JVM 数组类名。修复前它们全部落进 `<class 0x0>` 一个桶：在真实 10.9MB dump 上
    那个桶是 15026 个对象、占 84% 浅层字节，等于把「[B 占满堆」这个最关键的泄漏
    信号抹成一行无意义的占位符。元素类型码取 JVM atype 约定（5=char、10=int、
    11=long），已用真实 dump 的逐类实例数与 `jmap -histo` 精确对齐验证。"""
    extra = (
        _primitive_array(0x51, b"\x00" * 16, element_type=5)    # char[8]  -> 16 bytes
        + _primitive_array(0x52, b"\x00" * 48, element_type=10)  # int[12]  -> 48 bytes
        + _primitive_array(0x53, b"\x00" * 128, element_type=11)  # long[16] -> 128 bytes
    )

    facts = parse_hprof_bytes(_dump(extra))
    by_name = {item.class_name: item for item in facts.top_classes_by_shallow}

    assert by_name["[B"].instance_count == 2
    assert by_name["[B"].shallow_bytes == 150
    assert (by_name["[C"].instance_count, by_name["[C"].shallow_bytes) == (1, 16)
    assert (by_name["[I"].instance_count, by_name["[I"].shallow_bytes) == (1, 48)
    assert (by_name["[J"].instance_count, by_name["[J"].shallow_bytes) == (1, 128)
    assert not any(name.startswith("<class") for name in by_name)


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


def test_sticky_class_root_reaches_objects_through_static_fields():
    segment = (
        _u1(0x05) + _id(HOLDER)
        + _class_dump(HOLDER, 0, 4, [], [(S_FIELD, 2, _id(OBJ_P))])
        + _primitive_array(OBJ_P, b"x" * 100)
    )
    data = (
        b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0)
        + _string(S_HOLDER, "com/example/Holder")
        + _string(S_FIELD, "CACHE")
        + _load_class(1, HOLDER, S_HOLDER)
        + _record(0x0C, segment)
    )

    facts = parse_hprof_bytes(data)

    assert facts.object_count == 1
    assert facts.total_shallow_bytes == 100
    assert facts.retained_available is True
    assert facts.top_retained[0].object_id == HOLDER
    assert facts.top_retained[0].class_name == "com.example.Holder"
    assert facts.top_retained[0].retained_bytes == 100


@pytest.mark.parametrize("reference_kind", [
    "superclass", "loader", "signers", "protection_domain", "constant_pool",
])
def test_sticky_class_root_follows_each_class_level_reference(reference_kind):
    kwargs = {}
    if reference_kind == "constant_pool":
        kwargs["constant_pool"] = [(1, 2, _id(LEAF))]
    elif reference_kind == "superclass":
        kwargs["super_id"] = LEAF
    else:
        kwargs[f"{reference_kind}_id"] = LEAF
    segment = (
        _u1(0x05) + _id(HOLDER)
        + _class_dump(HOLDER, kwargs.pop("super_id", 0), 4, [], **kwargs)
        + _class_dump(LEAF, 0, 4, [], [(S_FIELD, 2, _id(OBJ_P))])
        + _primitive_array(OBJ_P, b"x" * 100)
    )
    data = (
        b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0)
        + _string(S_HOLDER, "com/example/Holder")
        + _string(S_LEAF, "com/example/Leaf")
        + _string(S_FIELD, "CACHE")
        + _load_class(1, HOLDER, S_HOLDER)
        + _load_class(2, LEAF, S_LEAF)
        + _record(0x0C, segment)
    )

    facts = parse_hprof_bytes(data)
    retained = {item.object_id: item.retained_bytes for item in facts.top_retained}

    assert facts.retained_available is True
    assert retained == {HOLDER: 100, LEAF: 100, OBJ_P: 100}


def test_multiple_roots_do_not_double_count_a_shared_child():
    left, right = 0x5000, 0x6000
    segment = (
        _u1(0xFF) + _id(left)
        + _u1(0xFF) + _id(right)
        + _class_dump(HOLDER, 0, 4, [])
        + _object_array(left, HOLDER, [OBJ_P])
        + _object_array(right, HOLDER, [OBJ_P])
        + _primitive_array(OBJ_P, b"x" * 100)
    )
    data = (
        b"JAVA PROFILE 1.0.2\x00" + _u4(4) + _u8(0)
        + _string(S_HOLDER, "com/example/Holder")
        + _load_class(1, HOLDER, S_HOLDER)
        + _record(0x0C, segment)
    )

    facts = parse_hprof_bytes(data)
    retained = {item.object_id: item.retained_bytes for item in facts.top_retained}

    assert facts.root_count == 2
    assert facts.retained_available is True
    assert retained == {OBJ_P: 100, left: 4, right: 4}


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
