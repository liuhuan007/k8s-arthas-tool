"""Exercise the actual MC transfer through the already-configured connection.

The old source-string contract required a duplicate kubectl command builder and
cluster-config reread in HotfixService. The governed service instead uses the
connection's executor. These tests validate the command arguments and byte
integrity at that real boundary, with subprocess and Arthas fixture responses.
"""
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import app_context
from services.hotfix_service import HotfixService
from tests.test_hotfix_candidate import BYTECODE, response


CONNECTION = "qa/orders/orders-1"
SOURCE = "// 中文注释\npackage qa; public class Demo {}".encode("utf-8")


@pytest.mark.parametrize("fault", [None, "upload_failed", "digest_mismatch"])
def test_compile_uses_configured_connection_executor_and_exact_source_bytes(tmp_path, monkeypatch, fault):
    kubeconfig = str(tmp_path / "fixture-kubeconfig")
    load = Mock(return_value=[
        {"name": "wrong", "kubeconfig": "wrong-config", "context": "wrong-context"},
        {"name": "qa", "kubeconfig": kubeconfig, "context": "actual-context"},
    ])
    monkeypatch.setattr(app_context, "load_clusters", load)
    executor, error = app_context.make_runner("qa")
    assert executor is not None and not error
    # If compilation tries to reconstruct a runner after the connection was
    # established, fail before any unexpected command is executed.
    load.side_effect = AssertionError("do not reload cluster configuration during MC")
    conn = Mock()
    conn.executor = executor
    conn.target = SimpleNamespace(namespace="orders", pod_name="orders-1", container="app")
    conn.profiler_identity.return_value = {"pod_uid": "uid", "pid": 11, "start_ticks": 10}
    conn.matches_profiler_identity.return_value = True
    info = {"classInfo": {"name": "qa.Demo", "classLoaderHash": "abc1"}}
    conn.http_client.exec_once.side_effect = [
        response(info), response({"type": "status", "statusCode": 0}), response(info),
    ]
    uploads = []
    remote_calls = []

    def transfer(command, capture_output, timeout):
        assert capture_output and timeout == 180
        assert command[:6] == ["kubectl", "--kubeconfig", kubeconfig, "--context", "actual-context", "cp"]
        assert Path(command[6]).read_bytes() == SOURCE
        assert command[7].startswith("orders-1:/tmp/arthas-mc-") and command[7].endswith("/Demo.java")
        assert command[8:] == ["-n", "orders", "-c", "app"]
        uploads.append(command)
        return SimpleNamespace(returncode=int(fault == "upload_failed"),
                               stdout="已上传".encode("utf-8"), stderr=b"")

    def execute(ns, pod, container, command, **kwargs):
        assert (ns, pod, container) == ("orders", "orders-1", "app")
        remote_calls.append(command)
        if command.startswith("find "):
            return 0, command.split()[1] + "/qa/Demo.class", ""
        if command.startswith("wc "):
            return 0, str(len(BYTECODE)), ""
        if command.startswith("sha256sum "):
            data = SOURCE if command.endswith(".java") else BYTECODE
            if fault == "digest_mismatch" and command.endswith(".java"):
                data = b"wrong source"
            return 0, hashlib.sha256(data).hexdigest(), ""
        return 0, "", ""

    def download(ns, pod, container, remote, local):
        assert (ns, pod, container) == ("orders", "orders-1", "app")
        assert remote.endswith("/qa/Demo.class")
        Path(local).write_bytes(BYTECODE)
        return 0, "", ""

    monkeypatch.setattr("subprocess.run", transfer)
    monkeypatch.setattr(executor, "exec_pod", execute)
    monkeypatch.setattr(executor, "cp_from_pod", download)
    service = HotfixService(str(tmp_path / "managed"))
    source = service.upload_file(CONNECTION, SOURCE, "Demo.java", 1)
    result = service.execute_mc(conn, source["file_path"], CONNECTION, 1,
                                source_sha256=source["sha256"], expected_class_name="qa.Demo")

    assert load.call_count == 1 and len(uploads) == 1
    remote_dir = uploads[0][7].split(":", 1)[1].rsplit("/", 1)[0]
    assert remote_calls[-1] == "rm -rf -- " + remote_dir
    if fault:
        assert not result["ok"] and not result.get("class_file")
        assert not list(service.output_base.rglob("*.class"))
        assert conn.http_client.exec_once.call_count == 1  # SC only, never mc
    else:
        assert result["ok"], result
        assert Path(result["class_file_path"]).read_bytes() == BYTECODE
        assert result["sha256"] == hashlib.sha256(BYTECODE).hexdigest()
        command = conn.http_client.exec_once.call_args_list[1].args[0]
        assert command.startswith("mc -c abc1 -d /tmp/arthas-mc-") and command.endswith("/Demo.java")


def test_configured_executor_decodes_utf8_for_transfer_errors(tmp_path, monkeypatch):
    from backend.core.kubectl import KubectlExecutor
    file_path = tmp_path / "Demo.java"
    file_path.write_bytes(SOURCE)
    error = "容器文件传输失败"
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout=b"", stderr=error.encode("utf-8"),
    ))
    executor = KubectlExecutor("fixture-kubeconfig", "fixture-context")
    assert executor.cp_to_pod("orders", "orders-1", "app", str(file_path), "/tmp/Demo.java") == (1, "", error)
