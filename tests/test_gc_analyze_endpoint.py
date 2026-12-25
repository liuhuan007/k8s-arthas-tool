#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""/api/gc/analyze 端点契约测试（B2 采集缝）。

用 stub runner 代替 kubectl：cp_from_pod 把预置 GC 日志写到目标路径。
验证解析结果以 JSON 返回、解析失败返回 corrupt 而非空事实、临时目录被清理。
"""
from __future__ import annotations

import tempfile

import pytest

import server as server_module
from server import app


UNIFIED_GC = """\
[2026-11-17T10:00:00.123+0800][info][gc           ] GC(12) Pause Young (Normal) (G1 Evacuation Pause) 1024M->512M(2048M) 12.345ms
[2026-11-17T10:00:05.456+0800][info][gc           ] GC(13) Pause Young (Normal) (G1 Evacuation Pause) 1536M->600M(2048M) 20.000ms
[2026-11-17T10:00:30.789+0800][info][gc           ] GC(14) Pause Full (G1 Compaction Pause) 2048M->1024M(2048M) 456.789ms
"""


class _StubRunner:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def cp_from_pod(self, namespace, pod, container, src, dst):
        self.calls.append((namespace, pod, src, dst))
        # kubectl cp is a byte-for-byte copy; text mode would translate
        # newlines on Windows and corrupt the fixture.
        with open(dst, "wb") as handle:
            handle.write(self.content.encode("utf-8"))
        return 0, "", ""

    def exec_pod(self, namespace, pod, container, command, timeout=30):
        if command.startswith("jps "):
            return 0, "42 com.example.OrdersApplication\n", ""
        if command.startswith("cat /proc/42/cmdline"):
            return 0, "java -Xlog:gc*:file=/app/logs/gc.log:time,tags com.example.OrdersApplication\n", ""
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
