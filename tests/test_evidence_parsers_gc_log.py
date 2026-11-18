#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GC 日志解析契约测试（Phase B / B2），覆盖两种日志世代。

样本按 JDK 21 统一日志与 JDK 8 旧格式的真实行形态构造，期望值手工推算。
"""
from __future__ import annotations

import pytest

from services.evidence_parsers.gc_log import GcLogParseError, parse_gc_log


UNIFIED = """\
[2026-11-17T10:00:00.123+0800][info][gc           ] GC(12) Pause Young (Normal) (G1 Evacuation Pause) 1024M->512M(2048M) 12.345ms
[2026-11-17T10:00:00.200+0800][info][gc,phases    ] GC(12) Using 2 workers of 8 for evacuation
[2026-11-17T10:00:05.456+0800][info][gc           ] GC(13) Pause Young (Normal) (G1 Evacuation Pause) 1536M->600M(2048M) 20.000ms
[2026-11-17T10:00:30.789+0800][info][gc           ] GC(14) Pause Full (G1 Compaction Pause) 2048M->1024M(2048M) 456.789ms
"""

LEGACY = """\
2026-11-17T10:00:00.123+0800: 12.345: [GC (Allocation Failure) [PSYoungGen: 1024K->100K(1536K)] 2048K->1500K(5120K), 0.0123456 secs]
2026-11-17T10:00:10.000+0800: 22.000: [GC (Allocation Failure) [PSYoungGen: 1124K->120K(1536K)] 2524K->1620K(5120K), 0.0200000 secs]
2026-11-17T10:00:40.000+0800: 52.000: [Full GC (Ergonomics) [PSYoungGen: 120K->0K(1536K)] [ParOldGen: 1500K->1400K(3584K)] 1620K->1400K(5120K), [Metaspace: 3000K->3000K(1056768K)], 0.5000000 secs]
"""


def test_unified_format_detected_and_pauses_extracted():
    facts = parse_gc_log(UNIFIED)

    assert facts.log_format == "unified"
    # 第二行是 phases 明细，不是独立暂停事件
    assert facts.pause_count == 3
    assert facts.full_gc_count == 1
    assert facts.pause_ms_max == 456.789
    assert facts.pause_ms_total == pytest.approx(489.134, abs=0.001)


def test_unified_causes_taken_verbatim_and_ranked():
    facts = parse_gc_log(UNIFIED)
    counts = {item["cause"]: item["count"] for item in facts.to_dict()["cause_counts"]}

    assert counts["G1 Evacuation Pause"] == 2
    assert counts["G1 Compaction Pause"] == 1
    assert counts["Normal"] == 2


def test_unified_heap_extremes_use_kb():
    facts = parse_gc_log(UNIFIED)

    assert facts.heap_after_max_kb == 1024 * 1024
    assert facts.heap_total_min_kb == 2048 * 1024


def test_unified_throughput_from_timestamps_and_no_promotion_claim():
    facts = parse_gc_log(UNIFIED)

    # 跨度 30.666s，暂停 0.489134s
    assert facts.throughput_percent == pytest.approx(98.4, abs=0.1)
    # 统一日志的暂停行不含分代尺寸，不得近似出晋升率
    assert facts.promotion_kb_per_gc is None


def test_legacy_format_detected_and_full_gc_counted():
    facts = parse_gc_log(LEGACY)

    assert facts.log_format == "legacy"
    assert facts.pause_count == 3
    assert facts.full_gc_count == 1
    assert facts.pause_ms_max == pytest.approx(500.0, abs=0.001)


def test_legacy_promotion_estimated_from_young_and_total_deltas():
    facts = parse_gc_log(LEGACY)

    # (924-548) + (1004-904) + (120-220) = 376 + 100 - 100，均值 125.33
    assert facts.promotion_kb_per_gc == pytest.approx(125.33, abs=0.01)


def test_legacy_throughput_from_timestamps():
    facts = parse_gc_log(LEGACY)

    # 跨度 39.877s，暂停 0.5323456s
    assert facts.throughput_percent == pytest.approx(98.67, abs=0.1)


def test_legacy_cause_ranking():
    counts = {item["cause"]: item["count"] for item in parse_gc_log(LEGACY).to_dict()["cause_counts"]}

    assert counts["Allocation Failure"] == 2
    assert counts["Ergonomics"] == 1


def test_percentiles_are_deterministic():
    first = parse_gc_log(UNIFIED).to_dict()
    second = parse_gc_log(UNIFIED).to_dict()

    assert first == second
    assert first["pause_ms_p50"] == 20
    assert first["pause_ms_p95"] >= first["pause_ms_p50"]


def test_phase_detail_lines_are_not_counted_as_unparsed():
    facts = parse_gc_log(UNIFIED)

    assert facts.unparsed_pause_lines == 0


def test_unsupported_format_fails_closed():
    zgc_like = "[2026-11-17T10:00:00.123+0800][info][gc] Pause Mark End 0.987ms\n" * 3

    with pytest.raises(GcLogParseError) as excinfo:
        parse_gc_log(zgc_like)
    assert excinfo.value.reason == "unsupported_format"


@pytest.mark.parametrize("bad", ["", "   \n\n", "random text\nmore random text\n"])
def test_empty_or_garbage_fails_closed(bad):
    with pytest.raises(GcLogParseError):
        parse_gc_log(bad)


def test_non_text_fails_closed():
    with pytest.raises(GcLogParseError):
        parse_gc_log(b"[info][gc] GC(1) Pause Young 1M->1M(2M) 1ms")


def test_to_dict_shape_is_stable():
    payload = parse_gc_log(LEGACY).to_dict()

    assert set(payload) == {
        "log_format", "pause_count", "full_gc_count", "pause_ms_p50", "pause_ms_p95",
        "pause_ms_max", "pause_ms_total", "cause_counts", "heap_after_max_kb",
        "heap_total_min_kb", "throughput_percent", "promotion_kb_per_gc",
        "unparsed_pause_lines",
    }


# 以下两段逐字取自真实 JVM 输出（JDK 11.0.26 `-Xlog:gc*:...:time,uptime,level,tags`
# 与 JDK 1.8.0_172 `-XX:+PrintGCDetails -XX:+PrintGCDateStamps`）。上面的 UNIFIED/LEGACY
# 是按想象拼的行形态，曾让「只认三个装饰器」的解析器在真实日志上直接 unsupported_format，
# 而测试全绿——真实样本就是用来钉住这类偏差的。
REAL_UNIFIED_JDK11 = """\
[2026-11-18T21:47:45.643+0800][0.092s][info][gc,heap] Heap region size: 1M
[2026-11-18T21:47:45.827+0800][0.276s][info][gc,start     ] GC(0) Pause Young (Concurrent Start) (G1 Humongous Allocation)
[2026-11-18T21:47:45.836+0800][0.284s][info][gc            ] GC(0) Pause Young (Concurrent Start) (G1 Humongous Allocation) 29M->1M(64M) 8.295ms
[2026-11-18T21:47:45.831+0800][0.280s][info][gc,phases    ] GC(0)   Pre Evacuate Collection Set: 0.0ms
[2026-11-18T21:47:45.832+0800][0.281s][info][gc,phases    ] GC(0)   Evacuate Collection Set: 1.8ms
[2026-11-18T21:47:45.845+0800][0.294s][info][gc,start     ] GC(1) Pause Remark
[2026-11-18T21:47:45.846+0800][0.295s][info][gc            ] GC(1) Pause Remark 45M->45M(64M) 1.119ms
[2026-11-18T21:47:45.848+0800][0.297s][info][gc,start      ] GC(1) Pause Cleanup
[2026-11-18T21:47:45.849+0800][0.298s][info][gc            ] GC(1) Pause Cleanup 48M->48M(64M) 1.126ms
"""

REAL_LEGACY_JDK8 = """\
Java HotSpot(TM) 64-Bit Server VM (25.172-b11) for linux-amd64 JRE (1.8.0_172-b11)
CommandLine flags: -XX:InitialHeapSize=67108864 -XX:+PrintGCDetails -XX:+UseParallelGC
2026-11-18T21:47:41.177+0800: 0.093: [GC (Allocation Failure) [PSYoungGen: 16384K->944K(18944K)] 16384K->952K(62976K), 0.0081413 secs] [Times: user=0.07 sys=0.01, real=0.01 secs]
"""


def test_parses_real_jdk11_unified_output_with_four_decorators():
    facts = parse_gc_log(REAL_UNIFIED_JDK11)

    assert facts.log_format == "unified"
    assert facts.pause_count == 3
    # gc,start 行也含 "Pause"，但没有耗时，属预期噪声，不得计入未解析
    assert facts.unparsed_pause_lines == 0
    assert facts.pause_ms_total == pytest.approx(10.54)
    assert facts.pause_ms_max == pytest.approx(8.295)
    assert facts.heap_total_min_kb == 64 * 1024
    assert facts.heap_after_max_kb == 48 * 1024
    assert facts.full_gc_count == 0
    assert dict(facts.cause_counts) == {
        "(unspecified)": 2,
        "Concurrent Start": 1,
        "G1 Humongous Allocation": 1,
    }
    assert facts.throughput_percent is not None


def test_parses_real_jdk8_legacy_output():
    facts = parse_gc_log(REAL_LEGACY_JDK8)

    assert facts.log_format == "legacy"
    assert facts.pause_count == 1
    assert facts.unparsed_pause_lines == 0
    # 真实值 8.1413ms，事实层按 3 位小数（微秒）收敛
    assert facts.pause_ms_total == pytest.approx(8.1413, abs=1e-3)
    assert dict(facts.cause_counts) == {"Allocation Failure": 1}
    assert facts.heap_total_min_kb == 62976
    # (16384-944) - (16384-952) = 8KB 晋升
    assert facts.promotion_kb_per_gc == pytest.approx(8.0)


@pytest.mark.parametrize("line", [
    # JDK 9+ 默认装饰器：uptime/level/tags，没有绝对时间戳
    "[0.284s][info][gc] GC(0) Pause Young (Normal) (G1 Evacuation Pause) 29M->1M(64M) 8.295ms",
    # 关闭装饰器（-Xlog:gc*::none）
    "GC(0) Pause Young (Normal) (G1 Evacuation Pause) 29M->1M(64M) 8.295ms",
])
def test_unified_parses_regardless_of_decorator_configuration(line):
    facts = parse_gc_log(line + "\n")

    assert facts.log_format == "unified"
    assert facts.pause_count == 1
    assert facts.pause_ms_total == pytest.approx(8.295)
    # 没有绝对时间戳时不得编造吞吐量
    assert facts.throughput_percent is None


def test_remark_and_cleanup_count_as_pauses():
    """G1 并发标记的 Remark/Cleanup 也是 STW 停顿，漏掉会低估暂停时间。"""
    log = (
        "[0.100s][info][gc,start     ] GC(1) Pause Remark\n"
        "[0.101s][info][gc           ] GC(1) Pause Remark 45M->45M(64M) 1.119ms\n"
        "[0.102s][info][gc,start     ] GC(1) Pause Cleanup\n"
        "[0.103s][info][gc           ] GC(1) Pause Cleanup 48M->48M(64M) 1.126ms\n"
    )

    facts = parse_gc_log(log)

    assert facts.pause_count == 2
    assert facts.unparsed_pause_lines == 0
    assert facts.pause_ms_total == pytest.approx(2.245)
