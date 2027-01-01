#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""collapsed 工件 → 结构化事实 sidecar 的集成测试（Phase B / B1 接线）。

覆盖两件事：绑定 run 路径不再把非 html 产物强制改名成 .html；以及 collapsed
产物会额外产出一个 cpu_profile_facts sidecar，解析失败时 sidecar 仍然存在但
标记为 corrupt，而不是静默缺失。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.config import Config
from services.profiler_service import ProfilerService


RUN_ID = "a" * 32

COLLAPSED = (
    "java/lang/Thread.run;com/seeyon/udc/service/OrderService.calcTotal;"
    "com/seeyon/udc/util/Money.round 620\n"
    "java/lang/Thread.run;com/seeyon/udc/dispatch/RequestDispatcher.handle;"
    "com/seeyon/udc/repo/OrderDao.findByUser 240\n"
    "java/lang/Thread.run;[unknown_Java] 40\n"
)


@pytest.fixture
def service(conformant_database, monkeypatch, tmp_path):
    output_root = tmp_path / "profiler"
    monkeypatch.setattr(Config, "OUTPUT_DIR", str(output_root), raising=False)
    svc = ProfilerService()
    svc.output_root = Path(output_root)
    return svc


def _task(pod_name="orders-1"):
    return {"run_id": RUN_ID, "pod_name": pod_name}


def _write_source(service, task, name, content):
    run_dir = service._task_output_dir(task)
    source = run_dir / name
    source.write_text(content, encoding="utf-8")
    return source


@pytest.mark.parametrize("name,content", [("empty.collapsed", ""), ("report.unknown", "invalid")])
def test_bound_profile_rejects_unusable_files(service, name, content):
    task = _task()
    source = _write_source(service, task, name, content)
    with pytest.raises(ValueError):
        service._normalize_bound_artifact(task, {"local_file": str(source)})


@pytest.mark.parametrize("name", ["", "missing.html", "empty.html", "wrong.jfr", "../outside.html"])
def test_recovery_does_not_publish_missing_or_invalid_artifacts(tmp_path, monkeypatch, name):
    from api import task_center
    monkeypatch.setattr(task_center, "_PROFILER_OUTPUT_ROOT", tmp_path)
    monkeypatch.setattr(task_center, "_RUN_LOG_ROOT", tmp_path / "logs")
    run_dir = tmp_path / RUN_ID
    run_dir.mkdir()
    (run_dir / "empty.html").touch()
    (run_dir / "wrong.jfr").write_bytes(b"abc")
    (tmp_path / "outside.html").write_bytes(b"abc")
    result = task_center._profiler_recovery_result({
        "run_id": RUN_ID, "status": "completed", "format": "html",
        "output_path": f"data/profiler/{RUN_ID}/{name}" if name else "",
    })
    assert result["status"] == "failed" and result["exit_code"] == 1 and result["artifacts"] == []


def test_reject_changed_artifact_before_publishing(tmp_path, monkeypatch):
    from api import task_center
    monkeypatch.setattr(task_center, "_PROFILER_OUTPUT_ROOT", tmp_path)
    source = tmp_path / RUN_ID / "report.html"
    source.parent.mkdir()
    source.write_text("changed", encoding="utf-8")
    ref = dict(artifact_type="profiler_artifact", format="html",
               path=f"data/profiler/{RUN_ID}/report.html", sha256="0" * 64)
    with pytest.raises(ValueError, match="SHA256"):
        task_center._validated_profiler_artifact_refs(RUN_ID, [ref])


def test_collapsed_artifact_keeps_its_own_format(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", COLLAPSED)

    path, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    assert artifacts[0]["format"] == "collapsed"
    assert path.endswith(".collapsed")
    assert artifacts[0]["artifact_type"] == "profiler_artifact"


def test_html_artifact_naming_is_unchanged(service):
    """回归护栏：默认 html 路径的命名与格式必须与改动前一致。"""
    task = _task()
    source = _write_source(service, task, "in.html", "<html>flamegraph</html>")

    path, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    assert artifacts[0]["format"] == "html"
    assert path.endswith(".html")


def test_collapsed_produces_a_facts_sidecar(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", COLLAPSED)
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    facts_artifacts = service._profile_facts_artifact(task, artifacts, "cpu")

    assert len(facts_artifacts) == 1
    entry = facts_artifacts[0]
    assert entry["artifact_type"] == "cpu_profile_facts"
    assert entry["format"] == "json"
    assert entry["path"].endswith(".facts.json")
    assert entry["path"].startswith(f"data/profiler/{RUN_ID}/")

    written = service._task_output_dir(task) / Path(entry["path"]).name
    payload = json.loads(written.read_text(encoding="utf-8"))

    assert payload["schema"] == "cpu-profile-facts-v1"
    assert payload["status"] == "success"
    facts = payload["facts"]
    assert facts["event"] == "cpu"
    assert facts["total_samples"] == 900
    assert facts["stack_count"] == 3
    top_self = facts["top_self_methods"][0]
    assert top_self["method"] == "com/seeyon/udc/util/Money.round"
    assert top_self["samples"] == 620
    assert top_self["percent"] == 68.89
    assert facts["unresolved_samples"] == 40


def test_unparseable_collapsed_records_corrupt_instead_of_vanishing(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", "this;is;notanumber\n")
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    facts_artifacts = service._profile_facts_artifact(task, artifacts, "cpu")

    assert len(facts_artifacts) == 1
    written = service._task_output_dir(task) / Path(facts_artifacts[0]["path"]).name
    payload = json.loads(written.read_text(encoding="utf-8"))

    assert payload["status"] == "corrupt"
    assert "facts" not in payload
    assert payload["error"]


def test_zero_sample_profile_is_corrupt_not_an_empty_hotspot_list(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", "a;b 0\n")
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    facts_artifacts = service._profile_facts_artifact(task, artifacts, "cpu")
    written = service._task_output_dir(task) / Path(facts_artifacts[0]["path"]).name

    assert json.loads(written.read_text(encoding="utf-8"))["status"] == "corrupt"


def test_non_collapsed_artifacts_produce_no_sidecar(service):
    task = _task()
    source = _write_source(service, task, "in.html", "<html>flamegraph</html>")
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    assert service._profile_facts_artifact(task, artifacts, "cpu") == []


def test_facts_sidecar_is_written_inside_the_run_directory(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", COLLAPSED)
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    facts_artifacts = service._profile_facts_artifact(task, artifacts, "cpu")

    run_dir = service._task_output_dir(task)
    written = (run_dir / Path(facts_artifacts[0]["path"]).name).resolve()
    assert written.parent == run_dir.resolve()


def test_headline_facts_ride_on_the_artifact_for_correlation(service):
    """B6：解析出的头条数字必须成为 Evidence 属性，才能被确定性关联分析消费。"""
    task = _task()
    source = _write_source(service, task, "in.collapsed", COLLAPSED)
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    entry = service._profile_facts_artifact(task, artifacts, "cpu")[0]

    assert entry["headline_total_samples"] == 900
    assert entry["headline_stack_count"] == 3
    assert entry["headline_top_self_method"] == "com/seeyon/udc/util/Money.round"
    assert entry["headline_top_self_samples"] == 620
    assert entry["headline_top_self_percent"] == 68.89
    assert entry["headline_unresolved_percent"] == 4.44


def test_corrupt_sidecar_carries_no_headline_facts(service):
    task = _task()
    source = _write_source(service, task, "in.collapsed", "a;b 0\n")
    _, artifacts = service._normalize_bound_artifact(task, {"local_file": str(source)})

    entry = service._profile_facts_artifact(task, artifacts, "cpu")[0]

    assert not [key for key in entry if key.startswith("headline_")]


def test_headline_attribute_keys_are_registered_and_not_misjudged_as_non_fact():
    """B6：白名单必须放行头条字段，且关联分析不得把它们当散文丢弃。"""
    from services.agent_harness.contracts import _EVIDENCE_ATTRIBUTE_FIELDS
    from services.agent_harness.correlation_analyzer import CorrelationAnalyzer

    headline_keys = (
        "headline_total_samples",
        "headline_stack_count",
        "headline_top_self_method",
        "headline_top_self_samples",
        "headline_top_self_percent",
        "headline_unresolved_percent",
    )
    allowed = _EVIDENCE_ATTRIBUTE_FIELDS["cpu_profile_facts"]

    for key in headline_keys:
        assert key in allowed, f"{key} 未登记进 cpu_profile_facts 属性白名单"
        assert not CorrelationAnalyzer._is_non_fact_attribute(key), (
            f"{key} 会被误判为非事实属性，从而从 facts 中被丢弃"
        )


THREAD_FACTS = {
    "thread_count": 3,
    "state_counts": {"BLOCKED": 2, "RUNNABLE": 1},
    "deadlock_count": 1,
    "lock_contention": [
        {"lock": "java.lang.Object@1a2b", "blocked_count": 2,
         "blocked_threads": ["a", "b"], "holder": "h"},
    ],
}


def test_thread_facts_sidecar_becomes_a_registered_artifact(service, tmp_path):
    import json as _json

    task = _task()
    run_dir = service._task_output_dir(task)
    source = run_dir / "threaddump-orders-1-20261117.json"
    from services.evidence_parsers import analyze_thread_dump

    threads = [
        dict(id=1, name="a", state="BLOCKED", lockName="java.lang.Object@1a2b", lockOwnerId=2),
        dict(id=2, name="b", state="BLOCKED", lockName="java.lang.Object@2a2b", lockOwnerId=1),
        dict(id=3, name="h", state="RUNNABLE"),
    ]
    facts = analyze_thread_dump(threads).to_dict()
    source.write_text(_json.dumps({"threads": threads, "facts": facts}), encoding="utf-8")
    result = {"threads_json_file": str(source), "thread_facts": facts}

    artifacts = service._thread_facts_artifact(task, result)

    assert len(artifacts) == 1
    entry = artifacts[0]
    assert entry["artifact_type"] == "thread_dump_facts"
    assert entry["format"] == "json"
    assert entry["headline_thread_count"] == 3
    assert entry["headline_blocked_count"] == 2
    assert entry["headline_deadlock_count"] == 1
    assert entry["headline_top_blocked_lock"] == "java.lang.Object@1a2b"
    # 原始 sidecar 被移入 run 目录，避免成为孤儿文件
    assert not source.exists()
    assert (run_dir / "threads.json").is_file()


def test_thread_facts_artifact_is_absent_without_facts(service):
    task = _task()

    assert service._thread_facts_artifact(task, {"threads_json_file": "", "thread_facts": None}) == []
    assert service._thread_facts_artifact(task, {}) == []


def test_thread_snapshot_rejects_foreign_files_and_forged_facts(service, tmp_path):
    task = _task()
    for root in (tmp_path, service._task_output_dir(task)):
        source = root / "forged.json"
        source.write_text(json.dumps({"threads": [], "facts": THREAD_FACTS}), encoding="utf-8")
        with pytest.raises(ValueError):
            service._thread_facts_artifact(task, {"threads_json_file": str(source), "thread_facts": THREAD_FACTS})
        assert source.exists()
