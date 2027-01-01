"""Exercise actual bounded shell templates in an isolated local fixture."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from api import pod_files
from services import pod_file_browser as files

pytestmark = pytest.mark.skipif(os.name != "posix", reason="remote Linux shell fixture")
KEY = "qa/orders/orders-1@u7"


class Executor:
    def __init__(self):
        self.container_id = "containerd://first"
        self.commands = []
        self.blocked_mounts = []
        self.change_during_exec = False

    def get_pod_json(self, namespace, pod):
        return {"metadata": {"name": pod, "namespace": namespace, "uid": "uid1"},
                "status": {"phase": "Running", "containerStatuses": [
                    {"name": "app", "containerID": self.container_id, "restartCount": 0, "state": {"running": {}}}]},
                "spec": {"containers": [{"name": "app", "volumeMounts": self.blocked_mounts}],
                         "volumes": [{"name": "secret", "secret": {}}]}}

    def exec_pod(self, namespace, pod, container, command, timeout):
        assert (namespace, pod, container) == ("orders", "orders-1", "app")
        self.commands.append(command)
        result = subprocess.run(["sh", "-c", command], capture_output=True, timeout=timeout)
        if self.change_during_exec:
            self.container_id = "containerd://replacement"
        return result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8")


@pytest.fixture
def target(monkeypatch):
    temporary = tempfile.TemporaryDirectory(prefix="pod-fixture-")
    tmp_path = Path(temporary.name)
    root = tmp_path / "app-logs"
    root.mkdir()
    (root / "archive").mkdir()
    (root / "app.log").write_text("hello\n", encoding="utf-8")
    (root / "archive" / "old.log").write_text("old", encoding="utf-8")
    (root / "binary.bin").write_bytes(b"\x00\xff")
    (root / "password.txt").write_text("synthetic-sensitive", encoding="utf-8")
    other = tmp_path / "outside.txt"
    other.write_text("synthetic-outside", encoding="utf-8")
    (root / "outside-link").symlink_to(other)
    os.link(other, root / "outside-hardlink")
    executor = Executor()
    conn = SimpleNamespace(
        target=SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="orders-1", container="app"),
        executor=executor, _healthy=True,
    )
    entry = {"conn": conn, "owner_user_id": 7, "level": "pod"}
    user = SimpleNamespace(id=7, is_admin=False)
    monkeypatch.setattr(pod_files, "get_connection_entry", lambda key: entry if key == KEY else None)
    monkeypatch.setattr(pod_files, "current_user", user)
    monkeypatch.setattr(pod_files.AuthorizationService, "can_access_namespace", lambda *_: True)
    audit = []
    monkeypatch.setattr(pod_files.AuditService, "log_event", lambda *args: audit.append(args))
    monkeypatch.setenv("POD_FILE_BROWSER_ROOTS", str(root))
    app = Flask(__name__)
    app.secret_key = "browser-test-key"

    def call(view, payload):
        with app.test_request_context("/", method="POST", json=payload):
            response = app.make_response(view.__wrapped__())
            response.direct_passthrough = False
            return response

    yield SimpleNamespace(call=call, root=root, executor=executor, entry=entry, audit=audit, user=user)
    temporary.cleanup()


def opened(case):
    response = case.call(pod_files.roots, {"connection_id": KEY})
    assert response.status_code == 200, response.json
    assert response.cache_control.no_store
    return {"connection_id": KEY, "token": response.json["token"]}


def test_browse_preview_download_with_real_shell(target):
    context = opened(target)
    root = str(target.root)
    result = target.call(pod_files.list_files, {**context, "path": root})
    assert result.status_code == 200
    names = {row["name"] for row in result.json["entries"]}
    assert {"archive", "app.log", "binary.bin"} <= names
    assert "password.txt" not in names and "outside-link" not in names
    result = target.call(pod_files.list_files, {**context, "path": root + "/archive"})
    assert result.json["entries"][0]["name"] == "old.log"
    result = target.call(pod_files.preview, {**context, "path": root + "/app.log"})
    assert result.json["text"] == "hello\n"
    result = target.call(pod_files.download, {**context, "path": root + "/binary.bin"})
    assert result.data == b"\x00\xff" and result.headers["Content-Disposition"].startswith("attachment")
    assert result.cache_control.no_store
    assert target.call(pod_files.preview, {**context, "path": root + "/binary.bin"}).status_code == 409
    assert all("synthetic" not in json.dumps(a) for a in target.audit)


@pytest.mark.parametrize("relative", ["../outside.txt", "outside-link", "outside-hardlink", "password.txt",
                                      "../app-logs-extra/app.log", "/etc/passwd"])
def test_escape_and_sensitive_paths_denied(target, relative):
    context = opened(target)
    path = str(target.root) + "/" + relative
    result = target.call(pod_files.download, {**context, "path": path})
    assert result.status_code == 409 and "synthetic" not in result.get_data(as_text=True)


def test_replaced_container_or_revoked_owner_withholds_bytes(target):
    context = opened(target)
    target.executor.change_during_exec = True
    result = target.call(pod_files.download, {**context, "path": str(target.root / "app.log")})
    assert result.status_code == 409 and b"hello" not in result.data
    count = len(target.executor.commands)
    target.executor.change_during_exec = False
    assert target.call(pod_files.preview, {**context, "path": str(target.root / "app.log")}).status_code == 409
    assert len(target.executor.commands) == count
    target.entry["owner_user_id"] = 99
    assert target.call(pod_files.roots, {"connection_id": KEY}).status_code == 403


def test_sensitive_mount_excluded(target):
    mount = target.root / "archive"
    target.executor.blocked_mounts = [{"name": "secret", "mountPath": str(mount)}]
    context = opened(target)
    result = target.call(pod_files.list_files, {**context, "path": str(target.root)})
    assert "archive" not in {row["name"] for row in result.json["entries"]}
    assert target.call(pod_files.list_files, {**context, "path": str(mount)}).status_code == 409


def test_policy_and_token_fail_closed(target, monkeypatch):
    context = opened(target)
    path = str(target.root / "app.log")
    assert target.call(pod_files.preview, {**context, "token": "invalid", "path": path}).status_code == 409
    assert target.call(pod_files.preview, {**context, "path": path, "command": "cat /etc/passwd"}).status_code == 400
    monkeypatch.setattr(pod_files.AuthorizationService, "can_access_namespace", lambda *_: False)
    assert target.call(pod_files.preview, {**context, "path": path}).status_code == 403
    assert not target.executor.commands


def test_bounded_file(target, monkeypatch):
    monkeypatch.setattr(files, "DOWNLOAD_BYTES", 4)
    context = opened(target)
    assert target.call(pod_files.download, {**context, "path": str(target.root / "app.log")}).status_code == 409
    monkeypatch.setattr(files, "PREVIEW_BYTES", 3)
    result = target.call(pod_files.preview, {**context, "path": str(target.root / "app.log")})
    assert result.json["truncated"] and result.json["text"] == "hel"
