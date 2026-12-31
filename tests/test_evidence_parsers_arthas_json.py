"""Arthas MCP JSON headline parsers.

Shapes below are trimmed copies of real ``data/task-logs/<run>/execution.log``
files produced by the in-pod MCP server on a seeyon-test pod (thread_top,
jvm_dashboard, jvm_info). Only the fields the parsers read are kept.
"""

import json

import pytest

from services.evidence_parsers.arthas_json import (
    ArthasJsonParseError,
    parse_for_evidence_type,
    parse_jvm_dashboard,
    parse_jvm_info,
    parse_thread_top,
    summarize_facts,
)


def _frame(cls, method, line=100):
    return {"className": cls, "methodName": method, "fileName": "X.java", "lineNumber": line}


def _thread(name, cpu, frames):
    return {"id": 1, "name": name, "cpu": cpu, "daemon": True, "stackTrace": frames}


def _log(payload) -> str:
    return (
        "run_id: abc\n[command]\nmcp:thread_top\n[stdout]\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n[stderr]\n\n"
    )


def _thread_top_log():
    return _log({
        "command": "thread -n 10", "jobId": 689, "jobStatus": "TERMINATED",
        "results": [{
            "all": False, "type": "thread",
            "busyThreads": [
                _thread("arthas-command-execute", 0.96, [_frame("sun.management.ThreadImpl", "dumpThreads0", -2)]),
                _thread("http-nio-8080-exec-3", 41.7, [
                    _frame("com.seeyon.ctp.affair.manager.AffairManagerImpl", "getAffairs", 212),
                    _frame("com.seeyon.ctp.affair.controller.AffairController", "list", 88),
                ]),
                _thread("grpc-nio-worker-ELG-1-2", 0.33, [_frame("sun.nio.ch.EPollArrayWrapper", "epollWait", -2)]),
                _thread("Kafka-Consumer-TEST_AFFAIR", 2.1, [_frame("sun.nio.ch.EPollArrayWrapper", "epollWait", -2)]),
            ],
        }],
    })


def _dashboard_log(max_heap=2 * 1024 ** 3, used=899152688):
    return _log({
        "command": "dashboard -n 1", "jobId": 684, "jobStatus": "TERMINATED",
        "results": [{
            "type": "dashboard",
            "gcInfos": [
                {"collectionCount": 690, "collectionTime": 29900, "name": "g1_young_generation"},
                {"collectionCount": 0, "collectionTime": 0, "name": "g1_old_generation"},
            ],
            "memoryInfo": {
                "heap": [{"max": max_heap, "name": "heap", "total": 1162870784, "type": "heap", "used": used},
                         {"max": -1, "name": "g1_eden_space", "total": 1, "type": "heap", "used": 1}],
                "nonheap": [],
            },
            "runtimeInfo": {"javaVersion": "1.8.0_512", "processors": 2, "systemLoadAverage": 1.83349609375},
            "threads": [{"cpu": 0.0, "name": "C2 CompilerThread0"}, {"cpu": 0.0, "name": "http-nio-8080-exec-3"}],
        }],
    })


def _jvm_info_log():
    return _log({
        "command": "jvm", "jobId": 690, "jobStatus": "TERMINATED",
        "results": [{
            "type": "jvm",
            "jvmInfo": {
                "RUNTIME": [
                    {"name": "MACHINE-NAME", "value": "10@ctp-affair-66c8b5478-vfdkp"},
                    {"name": "JVM-START-TIME", "value": "2026-11-28 10:54:48"},
                    {"name": "VM-NAME", "value": "OpenJDK 64-Bit Server VM"},
                    {"name": "VM-VENDOR", "value": "Azul Systems, Inc."},
                    {"name": "VM-VERSION", "value": "25.512-b08"},
                    {"name": "SPEC-VERSION", "value": "1.8"},
                ],
                "GARBAGE-COLLECTORS": [
                    {"name": "G1 Young Generation", "value": {"collectionCount": 690, "collectionTime": 29900}},
                    {"name": "G1 Old Generation", "value": {"collectionCount": 0, "collectionTime": 0}},
                ],
                "OPERATING-SYSTEM": [
                    {"name": "OS", "value": "Linux"},
                    {"name": "PROCESSORS-COUNT", "value": 2},
                    {"name": "LOAD-AVERAGE", "value": 3.0478515625},
                ],
                "THREAD": [
                    {"name": "COUNT", "value": 365},
                    {"name": "PEAK-COUNT", "value": 474},
                    {"name": "DEADLOCK-COUNT", "value": 0},
                ],
            },
        }],
    })


class TestParseThreadTop:
    def test_excludes_arthas_agent_thread_and_reports_top_application_thread(self):
        facts = parse_thread_top(_thread_top_log())

        assert facts["headline_top_thread_name"] == "http-nio-8080-exec-3"
        assert facts["headline_top_thread_cpu_percent"] == 41.7
        assert facts["headline_top_frame"] == "com.seeyon.ctp.affair.manager.AffairManagerImpl.getAffairs(line 212)"
        assert facts["headline_thread_count"] == 4
        assert facts["headline_app_thread_count"] == 3

    def test_ranks_by_cpu_not_by_list_order(self):
        payload = json.loads(_thread_top_log().split("[stdout]\n")[1].split("\n[stderr]")[0])
        threads = payload["results"][0]["busyThreads"]
        payload["results"][0]["busyThreads"] = [threads[0], threads[2], threads[3], threads[1]]
        facts = parse_thread_top(_log(payload))

        assert facts["headline_top_thread_name"] == "http-nio-8080-exec-3"

    def test_native_frame_without_line_number_omits_location(self):
        facts = parse_thread_top(_log({
            "results": [{"type": "thread", "busyThreads": [
                _thread("arthas-command-execute", 0.9, []),
                _thread("worker-1", 5.0, [_frame("sun.nio.ch.EPollArrayWrapper", "epollWait", -2)]),
            ]}],
        }))

        assert facts["headline_top_frame"] == "sun.nio.ch.EPollArrayWrapper.epollWait"

    @pytest.mark.parametrize("payload", [
        {"results": []},
        {"results": [{"type": "dashboard", "busyThreads": []}]},
        {"results": [{"type": "thread", "busyThreads": []}]},
        {"results": [{"type": "thread", "busyThreads": [_thread("arthas-command-execute", 0.9, [])]}]},
        {"results": [{"type": "thread"}]},
    ])
    def test_rejects_empty_or_foreign_envelopes(self, payload):
        with pytest.raises(ArthasJsonParseError):
            parse_thread_top(_log(payload))

    def test_rejects_log_without_stdout_section(self):
        with pytest.raises(ArthasJsonParseError, match="stdout"):
            parse_thread_top("run_id: abc\n[command]\nmcp:thread_top\n[stderr]\nboom\n")


class TestParseJvmDashboard:
    def test_extracts_heap_gc_thread_and_load_headlines(self):
        facts = parse_jvm_dashboard(_dashboard_log())

        assert facts["headline_heap_used_bytes"] == 899152688
        assert facts["headline_heap_max_bytes"] == 2 * 1024 ** 3
        assert facts["headline_heap_used_percent"] == 41.9
        assert facts["headline_gc_count"] == 690
        assert facts["headline_gc_total_ms"] == 29900
        assert facts["headline_thread_count"] == 2
        assert facts["headline_system_load_average"] == 1.83

    def test_omits_percent_when_heap_max_is_unbounded(self):
        facts = parse_jvm_dashboard(_dashboard_log(max_heap=-1))

        assert facts["headline_heap_used_bytes"] == 899152688
        assert "headline_heap_max_bytes" not in facts
        assert "headline_heap_used_percent" not in facts

    def test_rejects_dashboard_without_aggregate_heap_entry(self):
        payload = json.loads(_dashboard_log().split("[stdout]\n")[1].split("\n[stderr]")[0])
        payload["results"][0]["memoryInfo"]["heap"] = payload["results"][0]["memoryInfo"]["heap"][1:]
        with pytest.raises(ArthasJsonParseError, match="heap"):
            parse_jvm_dashboard(_log(payload))


class TestParseJvmInfo:
    def test_extracts_version_collector_threads_and_start_time_from_real_sections(self):
        facts = parse_jvm_info(_jvm_info_log())

        assert facts["headline_java_version"] == "1.8"
        assert facts["headline_vm_name"] == "OpenJDK 64-Bit Server VM (25.512-b08)"
        assert facts["headline_gc_collector"] == "G1 Young Generation / G1 Old Generation"
        assert facts["headline_gc_count"] == 690
        assert facts["headline_gc_total_ms"] == 29900
        assert facts["headline_thread_count"] == 365
        assert facts["headline_deadlock_count"] == 0
        assert facts["headline_system_load_average"] == 3.05
        assert facts["headline_processor_count"] == 2
        assert facts["headline_jvm_start_time"] == "2026-11-28 10:54:48"

    def test_missing_sections_are_omitted_not_invented(self):
        payload = json.loads(_jvm_info_log().split("[stdout]\n")[1].split("\n[stderr]")[0])
        payload["results"][0]["jvmInfo"] = {"RUNTIME": [{"name": "JVM-START-TIME", "value": "2026-11-28 10:54:48"}]}
        facts = parse_jvm_info(_log(payload))

        assert facts == {"headline_jvm_start_time": "2026-11-28 10:54:48"}

    def test_rejects_envelope_without_jvm_info(self):
        with pytest.raises(ArthasJsonParseError, match="RUNTIME"):
            parse_jvm_info(_log({"results": [{"type": "jvm"}]}))


def test_parse_for_evidence_type_dispatches_by_report_evidence_type():
    assert parse_for_evidence_type("top_cpu_threads", _thread_top_log())["headline_top_thread_name"] == "http-nio-8080-exec-3"
    assert parse_for_evidence_type("thread_stacks", _thread_top_log())["headline_app_thread_count"] == 3
    assert parse_for_evidence_type("jvm_overview", _dashboard_log())["headline_gc_count"] == 690
    assert parse_for_evidence_type("gc_summary", _jvm_info_log())["headline_thread_count"] == 365
    assert parse_for_evidence_type("cpu_profile_facts", _thread_top_log()) == {}


def test_summarize_facts_renders_deterministic_headline_text():
    top = summarize_facts("top_cpu_threads", parse_thread_top(_thread_top_log()))
    assert top == (
        "thread -n: 3 busy application threads, top 'http-nio-8080-exec-3' cpu=41.7% "
        "at com.seeyon.ctp.affair.manager.AffairManagerImpl.getAffairs(line 212)"
    )
    overview = summarize_facts("jvm_overview", parse_jvm_dashboard(_dashboard_log()))
    assert overview == (
        "dashboard: heap 857MB used (41.9%), gc count=690 total 29900ms, threads=2, system load=1.83"
    )
    info = summarize_facts("gc_summary", parse_jvm_info(_jvm_info_log()))
    assert info == (
        "jvm: OpenJDK 64-Bit Server VM (25.512-b08) java 1.8, collector=G1 Young Generation / G1 Old Generation, "
        "threads=365 deadlocks=0, load=3.05 on 2 cpus, started 2026-11-28 10:54:48"
    )
    assert summarize_facts("cpu_profile_facts", {}) == ""


@pytest.mark.parametrize("bad", [None, -1, True, "unknown"])
def test_missing_collector_time_does_not_look_like_zero_or_a_partial_total(bad):
    for build, parse in ((_dashboard_log, parse_jvm_dashboard), (_jvm_info_log, parse_jvm_info)):
        payload = json.loads(build().split("[stdout]\n")[1].split("\n[stderr]")[0])
        result = payload["results"][0]
        collector = (result["gcInfos"][1] if "gcInfos" in result
                     else result["jvmInfo"]["GARBAGE-COLLECTORS"][1]["value"])
        collector["collectionTime"] = bad
        facts = parse(_log(payload))
        assert facts["headline_gc_count"] == 690
        assert "headline_gc_total_ms" not in facts
        if "gcInfos" in result:
            assert "total unknown" in summarize_facts("jvm_overview", facts)
