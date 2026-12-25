#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线程 dump 分析契约测试（Phase B / B3）。

上半部分样本按 Arthas ``thread -n 9999`` 的结构化字段构造（id/name/state/lockName/
lockOwnerId/lockedMonitors/stackTrace）；文件末尾的 REAL_* 样本则逐字取自真实
Arthas 4.3.5 输出（本机 attach 到 JDK 1.8.0_172 进程采集），一份健康 JVM、一份
人为构造的真死锁，用来钉住「构造样本与解析器共享同一个想象」这类偏差。
"""
from __future__ import annotations

import pytest

from services.evidence_parsers import (
    ThreadDumpParseError,
    aggregate_hot_frames,
    analyze_thread_dump,
    parse_jstack_text,
)


def _thread(tid, name, state, **extra):
    thread = {"id": tid, "name": name, "state": state, "stackTrace": []}
    thread.update(extra)
    return thread


DEADLOCK_BY_OWNER_ID = [
    _thread("11", "worker-A", "BLOCKED",
            lockName="java.lang.Object@1a2b3c4d", lockOwnerId="22",
            lockedMonitors=[{"identityHashCode": "5e6f7a8b", "className": "java.lang.Object"}]),
    _thread("22", "worker-B", "BLOCKED",
            lockName="java.lang.Object@5e6f7a8b", lockOwnerId="11",
            lockedMonitors=[{"identityHashCode": "1a2b3c4d", "className": "java.lang.Object"}]),
    _thread("33", "idle-C", "WAITING"),
]


def test_two_thread_cycle_detected_via_lock_owner_id():
    facts = analyze_thread_dump(DEADLOCK_BY_OWNER_ID)

    assert facts.deadlock_count == 1
    cycle = facts.deadlock_cycles[0]
    assert set(cycle.thread_ids) == {"11", "22"}
    assert set(cycle.thread_names) == {"worker-A", "worker-B"}
    assert facts.unresolved_wait_edges == 0


def test_cycle_detected_via_identity_hash_when_owner_id_absent():
    dump = [
        _thread("11", "worker-A", "BLOCKED", lockName="java.lang.Object@1a2b3c4d",
                lockedMonitors=[{"identityHashCode": "5e6f7a8b", "className": "java.lang.Object"}]),
        _thread("22", "worker-B", "BLOCKED", lockName="java.lang.Object@5e6f7a8b",
                lockedMonitors=[{"identityHashCode": "1a2b3c4d", "className": "java.lang.Object"}]),
    ]

    facts = analyze_thread_dump(dump)

    assert facts.deadlock_count == 1
    assert set(facts.deadlock_cycles[0].thread_ids) == {"11", "22"}


def test_three_thread_cycle_is_one_cycle_not_three():
    dump = [
        _thread("1", "t1", "BLOCKED", lockName="L@a", lockOwnerId="3"),
        _thread("2", "t2", "BLOCKED", lockName="L@b", lockOwnerId="1"),
        _thread("3", "t3", "BLOCKED", lockName="L@c", lockOwnerId="2"),
    ]

    facts = analyze_thread_dump(dump)

    assert facts.deadlock_count == 1
    assert set(facts.deadlock_cycles[0].thread_ids) == {"1", "2", "3"}


def test_no_cycle_when_wait_chain_terminates():
    dump = [
        _thread("11", "worker-A", "BLOCKED", lockName="java.lang.Object@1a2b3c4d", lockOwnerId="22"),
        _thread("22", "holder-B", "RUNNABLE",
                lockedMonitors=[{"identityHashCode": "1a2b3c4d", "className": "java.lang.Object"}]),
    ]

    facts = analyze_thread_dump(dump)

    assert facts.deadlock_count == 0
    assert facts.deadlock_cycles == ()


def test_self_wait_is_not_a_cycle():
    dump = [_thread("11", "self", "BLOCKED", lockName="L@a", lockOwnerId="11")]

    assert analyze_thread_dump(dump).deadlock_count == 0


def test_unresolvable_wait_edge_is_counted_not_dropped():
    dump = [
        _thread("11", "worker-A", "BLOCKED", lockName="java.lang.Object@deadbeef"),
        _thread("22", "holder-B", "RUNNABLE"),
    ]

    facts = analyze_thread_dump(dump)

    assert facts.deadlock_count == 0
    assert facts.unresolved_wait_edges == 1


def test_state_counts_and_waiting_total():
    facts = analyze_thread_dump(DEADLOCK_BY_OWNER_ID)

    assert facts.thread_count == 3
    assert facts.state_counts == {"BLOCKED": 2, "WAITING": 1}
    assert facts.waiting_thread_count == 3


def test_lock_contention_is_ranked_by_blocked_count_with_holder():
    dump = [
        _thread("1", "holder", "RUNNABLE",
                lockedMonitors=[{"identityHashCode": "aa", "className": "java.lang.Object"}]),
        _thread("2", "w1", "BLOCKED", lockName="java.lang.Object@aa", lockOwnerId="1"),
        _thread("3", "w2", "BLOCKED", lockName="java.lang.Object@aa", lockOwnerId="1"),
        _thread("4", "w3", "BLOCKED", lockName="java.lang.Object@bb", lockOwnerId="1"),
    ]

    facts = analyze_thread_dump(dump)

    assert [item.lock for item in facts.lock_contention] == ["java.lang.Object@aa", "java.lang.Object@bb"]
    top = facts.lock_contention[0]
    assert top.blocked_count == 2
    assert top.blocked_threads == ("w1", "w2")
    assert top.holder == "holder"


def test_to_dict_is_json_friendly_and_exposes_deadlock_count():
    payload = analyze_thread_dump(DEADLOCK_BY_OWNER_ID).to_dict()

    assert payload["deadlock_count"] == 1
    assert payload["deadlock_cycles"][0]["thread_names"] == ["worker-A", "worker-B"] or \
        payload["deadlock_cycles"][0]["thread_names"] == ["worker-B", "worker-A"]
    assert set(payload) == {
        "thread_count", "state_counts", "deadlock_cycles", "deadlock_count",
        "lock_contention", "unresolved_wait_edges", "waiting_thread_count",
    }


@pytest.mark.parametrize("bad", [
    [],
    "not a list",
    ["thread-as-string"],
    [None],
])
def test_malformed_dump_fails_closed(bad):
    with pytest.raises(ThreadDumpParseError):
        analyze_thread_dump(bad)


def test_hot_frames_require_presence_across_multiple_dumps():
    frame_hot = {"className": "com/seeyon/udc/util/Money", "methodName": "round"}
    frame_cold = {"className": "com/seeyon/udc/boot/Init", "methodName": "once"}
    dumps = [
        [_thread("1", "a", "RUNNABLE", stackTrace=[frame_hot])],
        [_thread("1", "a", "RUNNABLE", stackTrace=[frame_hot, frame_cold])],
        [_thread("1", "a", "RUNNABLE", stackTrace=[frame_hot])],
    ]

    hot = aggregate_hot_frames(dumps, min_dumps=2)

    labels = [item.frame for item in hot]
    assert "com/seeyon/udc/util/Money.round" in labels
    # 只出现在一份 dump 中的帧不满足 min_dumps，必须被排除而非排在后面
    assert "com/seeyon/udc/boot/Init.once" not in labels

    top = hot[0]
    assert top.dumps_present == 3
    assert top.occurrences == 3


def test_hot_frames_rank_by_dump_presence_then_occurrences():
    often = {"className": "A", "methodName": "loop"}
    wide = {"className": "B", "methodName": "park"}
    dumps = [
        [_thread("1", "a", "RUNNABLE", stackTrace=[often, often, wide])],
        [_thread("1", "a", "RUNNABLE", stackTrace=[often, wide])],
    ]

    hot = aggregate_hot_frames(dumps, min_dumps=2)

    # wide 出现在 2 份 dump 且共 2 次；often 出现在 2 份 dump 且共 3 次
    assert [(item.frame, item.dumps_present, item.occurrences) for item in hot] == [
        ("A.loop", 2, 3),
        ("B.park", 2, 2),
    ]


def test_hot_frames_min_dumps_floor_is_two():
    dumps = [[_thread("1", "a", "RUNNABLE", stackTrace=[{"className": "A", "methodName": "x"}])]]

    # min_dumps=1 会被下限夹到 2，单份 dump 不应产出任何热点帧
    assert aggregate_hot_frames(dumps, min_dumps=1) == []


# ── 真实 Arthas 4.3.5 输出（本机 attach JDK 1.8.0_172 采集，字段逐字保留）──────────
# 注意：健康 JVM 的等待线程**没有 lockOwnerName 这个键**，这正是修复前误判的来源。
REAL_HEALTHY_WAITERS = [
    {"id": 2, "name": "Reference Handler", "state": "WAITING", "daemon": True,
     "priority": 10, "group": "system",
     "lockName": "java.lang.ref.Reference$Lock@5615647c", "lockOwnerId": -1,
     "lockedMonitors": [],
     "stackTrace": [{"fileName": "Object.java", "lineNumber": -2,
                     "className": "java.lang.Object", "methodName": "wait"}]},
    {"id": 3, "name": "Finalizer", "state": "WAITING", "daemon": True,
     "priority": 8, "group": "system",
     "lockName": "java.lang.ref.ReferenceQueue$Lock@32cca06c", "lockOwnerId": -1,
     "lockedMonitors": [],
     "stackTrace": [{"fileName": "Object.java", "lineNumber": -2,
                     "className": "java.lang.Object", "methodName": "wait"}]},
    {"id": 20, "name": "arthas-timer", "state": "WAITING", "daemon": True,
     "priority": 5, "group": "system",
     "lockName": "java.util.TaskQueue@43de8509", "lockOwnerId": -1,
     "lockedMonitors": [],
     "stackTrace": [{"fileName": "Object.java", "lineNumber": -2,
                     "className": "java.lang.Object", "methodName": "wait"}]},
    {"id": 1, "name": "main", "state": "RUNNABLE", "daemon": False,
     "priority": 5, "group": "main", "lockOwnerId": -1, "lockedMonitors": [],
     "stackTrace": [{"fileName": "HotCpuApplication.java", "lineNumber": 11,
                     "className": "com.example.phase65.HotCpuApplication",
                     "methodName": "main"}]},
]

# 真死锁：两个线程互持对方所需监视器（堆栈帧已省略，其余字段逐字保留）
REAL_DEADLOCK = [
    {"id": 19, "name": "deadlock-thread-1", "state": "BLOCKED", "daemon": False,
     "priority": 5, "group": "main",
     "lockName": "java.lang.Object@190080c7", "lockOwnerId": 20,
     "lockOwnerName": "deadlock-thread-2", "lockedMonitors": []},
    {"id": 20, "name": "deadlock-thread-2", "state": "BLOCKED", "daemon": False,
     "priority": 5, "group": "main",
     "lockName": "java.lang.Object@652a4a4c", "lockOwnerId": 19,
     "lockOwnerName": "deadlock-thread-1", "lockedMonitors": []},
]


def test_real_parked_daemons_are_not_unresolved_wait_edges():
    """每份真实 dump 都有 Reference Handler / Finalizer 这类等待：它们在条件队列上
    park，本来就没有持锁者（lockOwnerId=-1 且无 lockOwnerName）。修复前这份健康 dump
    会报 7 条未解析等待边，产品层随即打印「死锁检测可能存在漏报」——等于每份正常
    dump 都告警，真出问题时反而没人信。"""
    facts = analyze_thread_dump(REAL_HEALTHY_WAITERS)

    assert facts.unresolved_wait_edges == 0
    assert facts.deadlock_count == 0
    assert facts.lock_contention == ()
    assert facts.waiting_thread_count == 3


def test_real_arthas_deadlock_is_detected_with_holders():
    facts = analyze_thread_dump(REAL_DEADLOCK)

    assert facts.deadlock_count == 1
    assert set(facts.deadlock_cycles[0].thread_names) == {
        "deadlock-thread-1", "deadlock-thread-2",
    }
    assert facts.unresolved_wait_edges == 0
    assert {item.lock: item.holder for item in facts.lock_contention} == {
        "java.lang.Object@190080c7": "deadlock-thread-2",
        "java.lang.Object@652a4a4c": "deadlock-thread-1",
    }


JSTACK_DEADLOCK = '''2026-11-27 15:23:27
Full thread dump OpenJDK 64-Bit Server VM (25.512-b08 mixed mode):

"worker-A" #11 prio=5 tid=0x01 nid=0x1 waiting for monitor entry [0x0000000000000000]
   java.lang.Thread.State: BLOCKED (on object monitor)
        at com.example.Worker.run(Worker.java:20)
        - waiting to lock <0x0000000086a802b0> (a java.lang.Object)
        - locked <0x0000000086a80038> (a java.lang.Object)

"worker-B" #22 prio=5 tid=0x02 nid=0x2 waiting for monitor entry [0x0000000000000000]
   java.lang.Thread.State: BLOCKED (on object monitor)
        at com.example.Worker.run(Worker.java:30)
        - waiting to lock <0x0000000086a80038> (a java.lang.Object)
        - locked <0x0000000086a802b0> (a java.lang.Object)

Found one Java-level deadlock:
java.lang.Object@0x0000000086a802b0
  waiting for: worker-A
  held by: worker-B
java.lang.Object@0x0000000086a80038
  waiting for: worker-B
  held by: worker-A
'''


def test_parse_jstack_text_detects_real_wait_for_cycle():
    facts = analyze_thread_dump(parse_jstack_text(JSTACK_DEADLOCK))

    assert facts.thread_count == 2
    assert facts.state_counts == {"BLOCKED": 2}
    assert facts.deadlock_count == 1
    assert set(facts.deadlock_cycles[0].thread_names) == {"worker-A", "worker-B"}
    assert facts.unresolved_wait_edges == 0


def test_parse_jstack_text_preserves_frames_and_ignores_parking_without_owner():
    text = '''Full thread dump OpenJDK 64-Bit Server VM (25.512-b08 mixed mode):
"pool-1" #2 daemon prio=5 tid=0x02 nid=0x2 waiting on condition [0x0]
   java.lang.Thread.State: TIMED_WAITING (parking)
        at sun.misc.Unsafe.park(Native Method)
        - parking to wait for  <0x0000000086a802b0> (a java.util.concurrent.locks.AbstractQueuedSynchronizer$ConditionObject)
        at java.util.concurrent.ThreadPoolExecutor.getTask(ThreadPoolExecutor.java:1073)
'''

    threads = parse_jstack_text(text)
    facts = analyze_thread_dump(threads)

    assert threads[0]["stackTrace"][0]["className"] == "sun.misc.Unsafe"
    assert threads[0]["stackTrace"][0]["methodName"] == "park"
    assert facts.unresolved_wait_edges == 0
    assert facts.lock_contention == ()


@pytest.mark.parametrize("bad", ["", "not a thread dump", '"name" #1\n'])
def test_parse_jstack_text_fails_closed_on_unrecognized_input(bad):
    with pytest.raises(ThreadDumpParseError):
        parse_jstack_text(bad)
