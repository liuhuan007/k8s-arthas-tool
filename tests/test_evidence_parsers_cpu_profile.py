#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""async-profiler collapsed-stack parser 契约测试。

样本按 async-profiler ``collapsed`` 真实输出格式构造（``frame;frame;count``，
``-t`` 时线程名作为额外首列），并使用真实 Java 栈形态。注意：这些是按格式手工
构造的样本，不是从真实 Pod 采样落盘的工件——没有可用集群时无法取得后者。
"""
from __future__ import annotations

import json

import pytest

from services.evidence_parsers import (
    CpuProfileFacts,
    CpuProfileParseError,
    parse_collapsed_stacks,
)
from services.evidence_parsers.cpu_profile import parse_collapsed_file


# 一个典型的「热点在业务循环、调度层 inclusive 高但 self 低」的 CPU profile。
SAMPLE = """\
java/lang/Thread.run;com/seeyon/udc/dispatch/RequestDispatcher.handle;com/seeyon/udc/service/OrderService.calcTotal;com/seeyon/udc/util/Money.round;620
java/lang/Thread.run;com/seeyon/udc/dispatch/RequestDispatcher.handle;com/seeyon/udc/service/OrderService.calcTotal;240
java/lang/Thread.run;com/seeyon/udc/dispatch/RequestDispatcher.handle;com/seeyon/udc/repo/OrderDao.findByUser;java/sql/PreparedStatement.executeQuery;90
java/lang/Thread.run;com/seeyon/udc/dispatch/RequestDispatcher.handle;[unknown_Java];30
java/lang/Thread.run;org/apache/tomcat/util/threads/ThreadPoolExecutor.runWorker;20
"""


def test_parses_totals_and_shape():
    facts = parse_collapsed_stacks(SAMPLE)

    assert isinstance(facts, CpuProfileFacts)
    assert facts.total_samples == 1000
    assert facts.stack_count == 5
    assert facts.deepest_stack == 4
    assert facts.distinct_methods == 8


def test_self_time_attributes_only_to_leaf_frames():
    facts = parse_collapsed_stacks(SAMPLE)
    self_by_method = {item.method: item.samples for item in facts.top_self_methods}

    # Money.round 只作为叶子出现，self = 620
    assert self_by_method["com/seeyon/udc/util/Money.round"] == 620
    # calcTotal 作为叶子出现一次（240），另一次在更深栈中不是叶子
    assert self_by_method["com/seeyon/udc/service/OrderService.calcTotal"] == 240
    # 调度层从不是叶子，self 必须为 0（不出现在 self 榜）
    assert "com/seeyon/udc/dispatch/RequestDispatcher.handle" not in self_by_method


def test_total_time_is_inclusive_and_counts_a_method_once_per_stack():
    facts = parse_collapsed_stacks(SAMPLE)
    total_by_method = {item.method: item.samples for item in facts.top_total_methods}

    # 调度层出现在 4 条栈中：620+240+90+30 = 980
    assert total_by_method["com/seeyon/udc/dispatch/RequestDispatcher.handle"] == 980
    assert total_by_method["java/lang/Thread.run"] == 1000
    assert total_by_method["com/seeyon/udc/util/Money.round"] == 620


def test_percentages_are_relative_to_total_samples():
    facts = parse_collapsed_stacks(SAMPLE)
    top_self = facts.top_self_methods[0]

    assert top_self.method == "com/seeyon/udc/util/Money.round"
    assert top_self.samples == 620
    assert top_self.percent == 62.0
    assert facts.top_total_methods[0].percent == 100.0


def test_ranking_is_deterministic_and_ties_break_by_name():
    tied = "a.A;leafB;10\na.A;leafA;10\n"

    first = parse_collapsed_stacks(tied)
    second = parse_collapsed_stacks(tied)

    assert [item.method for item in first.top_self_methods] == ["leafA", "leafB"]
    assert first.to_dict() == second.to_dict()


def test_top_n_bounds_the_result_and_is_clamped():
    many = "".join(f"root;leaf{i};{i + 1}\n" for i in range(50))

    assert len(parse_collapsed_stacks(many, top_n=5).top_self_methods) == 5
    assert len(parse_collapsed_stacks(many, top_n=0).top_self_methods) == 10
    assert len(parse_collapsed_stacks(many, top_n=10_000).top_self_methods) == 50


def test_top_call_paths_are_ordered_by_samples():
    facts = parse_collapsed_stacks(SAMPLE, top_n=3)

    assert len(facts.top_call_paths) == 3
    assert facts.top_call_paths[0].samples == 620
    assert facts.top_call_paths[0].frames[-1] == "com/seeyon/udc/util/Money.round"
    assert [path.samples for path in facts.top_call_paths] == [620, 240, 90]


def test_unresolved_frames_are_counted_not_dropped():
    facts = parse_collapsed_stacks(SAMPLE)

    # 含 [unknown_Java] 的那条栈贡献 30 个样本
    assert facts.unresolved_samples == 30
    assert facts.unresolved_percent == 3.0
    # 未解析帧仍计入方法总数，不能被静默丢弃
    assert "[unknown_Java]" in {item.method for item in facts.top_total_methods}


def test_thread_column_attributes_samples_per_thread():
    threaded = (
        "http-nio-5005-exec-1;com/foo/A.hot;600\n"
        "http-nio-5005-exec-2;com/foo/B.warm;300\n"
        "http-nio-5005-exec-1;com/foo/C.cold;100\n"
    )

    facts = parse_collapsed_stacks(threaded, thread_column=True)

    assert facts.total_samples == 1000
    assert [(item.thread, item.samples) for item in facts.thread_samples] == [
        ("http-nio-5005-exec-1", 700),
        ("http-nio-5005-exec-2", 300),
    ]
    assert facts.thread_samples[0].percent == 70.0
    # 线程名不得被当成栈帧
    assert "http-nio-5005-exec-1" not in {item.method for item in facts.top_total_methods}


def test_thread_column_is_not_guessed_when_absent():
    facts = parse_collapsed_stacks(SAMPLE)

    assert facts.thread_samples == ()


def test_event_label_is_carried_through_when_given():
    assert parse_collapsed_stacks(SAMPLE, event="cpu").event == "cpu"
    assert "event" not in parse_collapsed_stacks(SAMPLE).to_dict()


def test_to_dict_is_json_serialisable():
    payload = parse_collapsed_stacks(SAMPLE, top_n=2, event="cpu").to_dict()

    round_tripped = json.loads(json.dumps(payload, ensure_ascii=False))

    assert round_tripped["total_samples"] == 1000
    assert round_tripped["top_self_methods"][0]["method"] == "com/seeyon/udc/util/Money.round"
    assert set(round_tripped) == {
        "total_samples", "stack_count", "distinct_methods", "deepest_stack",
        "unresolved_samples", "unresolved_percent", "top_self_methods",
        "top_total_methods", "top_call_paths", "thread_samples", "event",
    }


def test_blank_lines_are_skipped_without_inflating_stack_count():
    facts = parse_collapsed_stacks("\n\na;b;10\n\n   \nc;d;5\n")

    assert facts.stack_count == 2
    assert facts.total_samples == 15


@pytest.mark.parametrize("bad", [
    "",                       # 空
    "   \n\n  ",               # 仅空白
    "a;b;c\n",                 # 缺少样本数列
    "a;b;notanumber\n",        # 样本数非整数
    "a;b;-5\n",                # 负样本数
    ";10\n",                   # 只有计数没有帧
    "10\n",                    # 单字段
])
def test_malformed_input_fails_closed(bad):
    with pytest.raises(CpuProfileParseError):
        parse_collapsed_stacks(bad)


def test_zero_sample_profile_fails_closed_rather_than_reporting_no_hotspot():
    # 零样本不等于「采样后未发现热点」，返回全零会被下游误读为后者
    with pytest.raises(CpuProfileParseError, match="zero samples"):
        parse_collapsed_stacks("a;b;0\nc;d;0\n")


def test_non_text_input_fails_closed():
    with pytest.raises(CpuProfileParseError):
        parse_collapsed_stacks(b"a;b;10")


def test_thread_column_requires_a_frame_after_the_thread_name():
    with pytest.raises(CpuProfileParseError, match="thread_column"):
        parse_collapsed_stacks("only-thread-name;10\n", thread_column=True)


def test_error_message_carries_the_offending_line_number():
    with pytest.raises(CpuProfileParseError, match=r"line 2"):
        parse_collapsed_stacks("a;b;10\nc;d;bogus\n")


def test_parse_collapsed_file_reads_utf8_and_fails_closed_on_binary(tmp_path):
    good = tmp_path / "cpu.collapsed"
    good.write_text(SAMPLE, encoding="utf-8")

    assert parse_collapsed_file(good).total_samples == 1000

    binary = tmp_path / "cpu.html"
    binary.write_bytes(b"<html>\x00\xff\xfe binary flamegraph")
    with pytest.raises(CpuProfileParseError):
        parse_collapsed_file(binary)

    with pytest.raises(CpuProfileParseError):
        parse_collapsed_file(tmp_path / "missing.collapsed")
