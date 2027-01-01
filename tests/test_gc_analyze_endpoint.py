#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""/api/gc/analyze 端点契约测试（B2 采集缝）。

用 stub runner 代替 kubectl：cp_from_pod 把预置 GC 日志写到目标路径。
验证解析结果以 JSON 返回、解析失败返回 corrupt 而非空事实、临时目录被清理。
"""
from __future__ import annotations

import tempfile
from unittest.mock import Mock

import pytest

import server as server_module
from server import app


UNIFIED_GC = """\
[2026-11-17T10:00:00.123+0800][info][gc           ] GC(12) Pause Young (Normal) (G1 Evacuation Pause) 1024M->512M(2048M) 12.345ms
[2026-11-17T10:00:05.456+0800][info][gc           ] GC(13) Pause Young (Normal) (G1 Evacuation Pause) 1536M->600M(2048M) 20.000ms
[2026-11-17T10:00:30.789+0800][info][gc           ] GC(14) Pause Full (G1 Compaction Pause) 2048M->1024M(2048M) 456.789ms
"""


def _pod(uid="uid-a", cid="containerd://ctr-a"):
    return {"metadata": {"name": "orders-1", "namespace": "orders", "uid": uid},
            "spec": {"containers": [{"name": "app"}]},
            "status": {"phase": "Running", "containerStatuses": [
                {"name": "app", "containerID": cid, "restartCount": 0}]}}


class _StubRunner:
    def __init__(self, content):
        self.content = content
        self.calls = []
        self.get_pod_json = Mock(side_effect=lambda *args: _pod())
        self.commands = []
        self.pid = "42"
        self.start_ticks = "12345"
        self.size = len(content.encode("utf-8"))
        self.cmdline = "java\0-Xlog:gc*:file=/app/logs/gc.log:time,tags\0-Dfixture=private-test-marker\0com.example.OrdersApplication\0"

    def cp_from_pod(self, namespace, pod, container, src, dst):
        self.calls.append((namespace, pod, src, dst))
        # kubectl cp is a byte-for-byte copy; text mode would translate
        # newlines on Windows and corrupt the fixture.
        with open(dst, "wb") as handle:
            handle.write(self.content.encode("utf-8"))
        return 0, "", ""

    def exec_pod(self, namespace, pod, container, command, timeout=30):
        self.commands.append(command)
        if command.startswith("jps "):
            return 0, f"{self.pid} com.example.OrdersApplication\n", ""
        if command.startswith(f"cat /proc/{self.pid}/stat"):
            return 0, f"{self.pid} (name with ) space) " + "S " + "0 " * 18 + self.start_ticks, ""
        if command.startswith(f"cat /proc/{self.pid}/cmdline"):
            return 0, self.cmdline, ""
        if "stat -c %s" in command:
            return 0, str(self.size), ""
        if "tail -c" in command or "tail -500" in command:
            return 0, self.content, ""
        return 1, "", "unsupported probe command"


@pytest.fixture
def client(conformant_database, monkeypatch):
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        with test_client.session_transaction() as sess:
            sess["_user_id"] = "1"
        yield test_client


@pytest.fixture
def stub_runner(monkeypatch):
    holder = {}

    def _make_runner(cluster_name):
        runner = _StubRunner(holder.get("content", UNIFIED_GC))
        holder["runner"] = runner
        if holder.get("configure"):
            holder["configure"](runner)
        return runner, None

    monkeypatch.setattr(server_module, "_make_runner", _make_runner)
    return holder


def _payload():
    return {
        "cluster_name": "prod",
        "namespace": "orders",
        "pod_name": "orders-1",
        "container": "app",
        "log_path": "/app/logs/gc.log",
    }


def test_analyze_returns_structured_facts(client, stub_runner):
    response = client.post("/api/gc/analyze", json=_payload(), buffered=True)

    assert response.status_code == 200
    body = response.get_json()
    assert body["status"] == "success"
    facts = body["facts"]
    assert facts["log_format"] == "unified"
    assert facts["pause_count"] == 3
    assert facts["full_gc_count"] == 1
    assert facts["pause_ms_max"] == 456.789


def test_analyze_reports_corrupt_instead_of_empty_facts(client, stub_runner):
    stub_runner["content"] = "this is not a gc log at all\n"

    response = client.post("/api/gc/analyze", json=_payload(), buffered=True)

    assert response.status_code == 200
    body = response.get_json()
    assert body["status"] == "corrupt"
    assert body["reason"] == "unsupported_format"
    assert "facts" not in body


def test_analyze_requires_log_path(client, stub_runner):
    payload = _payload()
    del payload["log_path"]

    response = client.post("/api/gc/analyze", json=payload, buffered=True)

    assert response.status_code == 400


def test_analyze_requires_login(conformant_database, monkeypatch, stub_runner):
    app.config["TESTING"] = True
    with app.test_client() as anonymous:
        response = anonymous.post("/api/gc/analyze", json=_payload(), buffered=True)

    assert response.status_code in (401, 302)


def test_analyze_rejects_arbitrary_pod_path_before_copy(client, stub_runner):
    payload = _payload()
    payload["log_path"] = "/etc/passwd"

    response = client.post("/api/gc/analyze", json=payload, buffered=True)

    assert response.status_code == 403
    assert response.get_json()["reason_code"] == "managed_path_forbidden"
    assert stub_runner["runner"].calls == []


def test_download_still_streams_the_raw_log(client, stub_runner):
    response = client.post("/api/gc/download", json=_payload(), buffered=True)

    assert response.status_code == 200
    assert response.data.decode("utf-8") == UNIFIED_GC
    assert "attachment" in response.headers.get("Content-Disposition", "")


def test_gc_access_is_audited(client, stub_runner):
    from models.db import get_db

    assert client.post("/api/gc/download", json=_payload(), buffered=True).status_code == 200
    assert client.post("/api/gc/analyze", json=_payload(), buffered=True).status_code == 200

    with get_db().connection() as conn:
        actions = [row["action"] for row in conn.execute(
            "select action from audit_logs order by id")]

    assert actions.count("gc_download") == 2, actions


def test_gc_temp_files_never_land_in_the_working_directory(client, stub_runner, tmp_path, monkeypatch):
    """Without TEMP/TMP/TMPDIR, tempfile.gettempdir() falls back to the CWD.

    A deployment that launches the server with a scrubbed environment then
    leaves ``gc_dl_*`` directories in the repository root whenever a response
    is cut short before ``call_on_close`` runs. The scratch location must come
    from the configured output tree, not from the ambient temp resolution.
    """
    from backend.config import Config

    scratch_root = tmp_path / "profiler"
    monkeypatch.setattr(Config, "OUTPUT_DIR", str(scratch_root), raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    assert client.post("/api/gc/analyze", json=_payload(), buffered=True).status_code == 200
    assert client.post("/api/gc/download", json=_payload(), buffered=True).status_code == 200

    leftovers = [p.name for p in tmp_path.iterdir() if p.is_dir()]
    assert leftovers == ["profiler"], leftovers
    assert not list(scratch_root.rglob("gc-*")), "both endpoints must delete their copy once the response is done"


def test_download_cleans_up_even_when_the_body_is_never_consumed(client, stub_runner, tmp_path, monkeypatch):
    """A client that disconnects mid-download must not leave the scratch directory behind."""
    from backend.config import Config

    scratch_root = tmp_path / "profiler"
    monkeypatch.setattr(Config, "OUTPUT_DIR", str(scratch_root), raising=False)

    response = client.post("/api/gc/download", json=_payload(), buffered=False)
    assert response.status_code == 200
    response.close()

    assert not list(scratch_root.rglob("gc-*"))


@pytest.mark.parametrize("endpoint", ["info", "preview", "download", "analyze"])
def test_gc_namespace_denial_before_runner(client, stub_runner, monkeypatch, endpoint):
    monkeypatch.setattr(server_module.AuthorizationService, "can_access_namespace",
                        lambda *args: False)
    response = client.post("/api/gc/" + endpoint, json=_payload(), buffered=True)
    assert response.status_code == 403
    assert "runner" not in stub_runner


@pytest.mark.parametrize("endpoint", ["info", "preview", "download", "analyze"])
def test_gc_identity_changes_discard_results(client, stub_runner, endpoint):
    stub_runner["configure"] = lambda r: setattr(
        r.get_pod_json, "side_effect", [_pod(), _pod(uid="uid-b")])
    response = client.post("/api/gc/" + endpoint, json=_payload(), buffered=True)
    assert response.status_code == 409
    assert not response.headers.get("Content-Disposition")
    assert b"Pause Young" not in response.data


def test_info_redacts_command_line_and_binds_target(client, stub_runner):
    response = client.post("/api/gc/info", json=_payload())
    assert response.status_code == 200
    assert b"private-test-marker" not in response.data
    body = response.json
    assert body["pod_uid"] == "uid-a" and body["container_id"] == "containerd://ctr-a"
    assert body["pid"] == "42" and body["log_paths"] == ["/app/logs/gc.log"]


def test_preview_configured_path_and_bounds(client, stub_runner):
    stub_runner["content"] = "x" * 70000 + "\n" + "\n".join(str(n) for n in range(120))
    response = client.post("/api/gc/preview", json=_payload())
    assert response.status_code == 200
    body = response.json
    assert body["log_path"] == "/app/logs/gc.log"
    assert body["truncated"] and len(body["content"].splitlines()) == 100
    assert body["content"].endswith("119") and len(body["content"].encode()) <= 65536
    assert body["pod_uid"] == "uid-a" and body["container_id"] == "containerd://ctr-a"
    assert stub_runner["runner"].calls == []


def test_preview_denies_non_configured_path(client, stub_runner):
    response = client.post("/api/gc/preview", json={**_payload(), "log_path": "/tmp/not-gc.log"})
    assert response.status_code == 403
    assert not any("tail -c" in cmd for cmd in stub_runner["runner"].commands)


def test_stale_pid_rejected_before_log_read(client, stub_runner):
    response = client.post("/api/gc/download", json={**_payload(), "pid": "43"})
    assert response.status_code == 409
    assert stub_runner["runner"].calls == []


def test_non_gc_xlog_not_treated_as_gc_file(client, stub_runner):
    stub_runner["configure"] = lambda r: setattr(r, "cmdline", "java\0-Xlog:class+load:file=/app/logs/class.log\0")
    response = client.post("/api/gc/info", json=_payload())
    assert response.status_code == 200
    assert not response.json["gc_enabled"] and response.json["log_paths"] == []


def test_gc_ambiguous_jvm_not_guessed(client, stub_runner):
    stub_runner["configure"] = lambda r: setattr(r, "pid", "42 com.example.First\n43")
    response = client.post("/api/gc/info", json=_payload())
    assert response.status_code == 409


def test_same_pid_reused_rejected(client, stub_runner):
    response = client.post("/api/gc/download", json={**_payload(), "pid": "42", "start_ticks": "1"})
    assert response.status_code == 409
    assert stub_runner["runner"].calls == []


def test_analysis_rejects_oversize_before_copy(client, stub_runner):
    stub_runner["configure"] = lambda r: setattr(r, "size", 33 * 1024 * 1024)
    response = client.post("/api/gc/analyze", json=_payload())
    assert response.status_code == 413
    assert stub_runner["runner"].calls == []


def test_jdk8_path_with_spaces_and_quotes_is_preserved(client, stub_runner):
    path = "/app/logs/gc's log.log"
    stub_runner["configure"] = lambda r: setattr(r, "cmdline", "java\0-Xloggc:" + path + "\0-XX:+PrintGCDetails\0")
    response = client.post("/api/gc/info", json=_payload())
    assert response.status_code == 200 and response.json["log_paths"] == [path]
    assert response.json["start_ticks"] == "12345"


def test_gc_disabled_selector_not_read(client, stub_runner):
    stub_runner["configure"] = lambda r: setattr(r, "cmdline", "java\0-Xlog:gc=off:file=/app/logs/gc.log\0")
    assert client.post("/api/gc/info", json=_payload()).json["log_paths"] == []


def test_gc_preview_command_runs_real_shell_bounded(tmp_path, client, stub_runner):
    import subprocess
    path = tmp_path / "gc 'quoted'.log"
    path.write_text("\n".join("x" * 1000 for _ in range(200)) + "\nlast", encoding="utf-8")

    def configure(r):
        original = r.exec_pod
        r.cmdline = "java\0-Xloggc:" + str(path) + "\0"

        def run(ns, pod, ctr, cmd, timeout=30):
            if "tail -c" in cmd:
                result = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=timeout)
                return result.returncode, result.stdout, result.stderr
            return original(ns, pod, ctr, cmd, timeout)
        r.exec_pod = run
    stub_runner["configure"] = configure
    response = client.post("/api/gc/preview", json={**_payload(), "log_path": str(path)})
    assert response.status_code == 200
    assert response.json["content"].endswith("last") and response.json["truncated"]
    assert len(response.json["content"].encode()) <= 65536


@pytest.mark.parametrize("mismatch", ["pod", "container", "instance"])
def test_gc_evidence_cannot_attach_to_wrong_owned_session(client, stub_runner, mismatch):
    from services.agent_harness.contracts import DiagnosisScope
    from services.agent_harness.session_store import AgentSessionStore
    store = AgentSessionStore(database=server_module.db)
    scope = DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders",
                           pod_name="other" if mismatch == "pod" else "orders-1",
                           container_name="sidecar" if mismatch == "container" else "app",
                           runtime_target={"start_ticks": "1"} if mismatch == "instance" else {})
    session = store.create_session(1, "diagnosis", scope, "GC")
    response = client.post("/api/gc/analyze", json={**_payload(), "session_id": session["id"]})
    assert response.status_code == 200 and response.json["status"] == "success"
    assert "evidence_record_warning" in response.json and "evidence_id" not in response.json


def test_gc_evidence_matches_session_target_but_not_governed_run(client, stub_runner):
    from services.agent_harness.contracts import DiagnosisScope
    from services.agent_harness.session_store import AgentSessionStore
    store = AgentSessionStore(database=server_module.db)
    scope = DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders",
                           pod_name="orders-1", container_name="app", pod_uid="uid-a",
                           runtime_target={"java_pid": 42, "start_ticks": 12345})
    session = store.create_session(1, "diagnosis", scope, "GC")
    response = client.post("/api/gc/analyze", json={**_payload(), "session_id": session["id"]})
    assert response.status_code == 200 and response.json["status"] == "success"
    assert response.json.get("evidence_id") and response.json["governed"] is False
    assert not server_module.db.fetch_one("SELECT id FROM task_logs WHERE id=?", (response.json["run_id"],))


def test_gc_revocation_during_copy_discards_file(client, stub_runner, monkeypatch, tmp_path):
    from backend.config import Config
    allowed = True
    monkeypatch.setattr(Config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(server_module.AuthorizationService, "can_access_namespace", lambda *args: allowed)

    def configure(runner):
        original = runner.cp_from_pod

        def copy(*args):
            nonlocal allowed
            result = original(*args)
            allowed = False
            return result
        runner.cp_from_pod = copy
    stub_runner["configure"] = configure
    response = client.post("/api/gc/download", json=_payload(), buffered=True)
    assert response.status_code == 403
    assert not response.headers.get("Content-Disposition")
    assert not list((tmp_path / "output").rglob("gc-*.log"))


def test_gc_process_replacement_during_preview_drops_content(client, stub_runner):
    def configure(runner):
        original = runner.exec_pod

        def execute(*args, **kwargs):
            result = original(*args, **kwargs)
            if "tail -c" in args[3]:
                runner.start_ticks = "67890"
            return result
        runner.exec_pod = execute
    stub_runner["configure"] = configure
    response = client.post("/api/gc/preview", json=_payload())
    assert response.status_code == 409
    assert b"Pause Young" not in response.data


def test_gc_multiple_jvms_use_owned_connection_selected_pid(client, stub_runner):
    server_module.db.insert("connections", dict(id="gc-connection", owner_user_id=1, cluster_name="prod",
                                                namespace="orders", pod_name="orders-1", container_name="app", java_pid=43))

    def configure(runner):
        runner.pid = "43"
        original = runner.exec_pod

        def execute(*args, **kwargs):
            if args[3].startswith("jps "):
                return 0, "42 com.example.First\n43 com.example.Selected\n", ""
            return original(*args, **kwargs)
        runner.exec_pod = execute
    stub_runner["configure"] = configure
    response = client.post("/api/gc/info", json={**_payload(), "connection_id": "gc-connection"})
    assert response.status_code == 200
    assert response.json["pid"] == "43" and response.json["connection_id"] == "gc-connection"


def test_gc_no_fallback_unconfigured_file_scan(client, stub_runner):
    stub_runner["configure"] = lambda r: setattr(r, "cmdline", "java\0com.example.OrdersApplication\0")
    info = client.post("/api/gc/info", json=_payload())
    assert info.status_code == 200 and not info.json["gc_enabled"]
    assert not any("ls " in command for command in stub_runner["runner"].commands)
