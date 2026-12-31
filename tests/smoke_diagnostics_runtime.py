"""Standalone local smoke: real server startup, auth, task routes and SQLite, no cluster."""
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from unittest.mock import patch

from werkzeug.serving import make_server


def fake_sampling_connection():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.core.connection import ArthasConnection

    target = SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="orders-1",
                             container="app", arthas_http_port=8563, arthas_jar="arthas.jar")
    conn = ArthasConnection(Mock(), target)
    conn._bound_jvm = ("qa-pod-uid", 7, 123)
    conn._jvm_identity = Mock(return_value=conn._bound_jvm)
    conn._transport_ready = Mock(return_value=True)
    conn._pf_proc = Mock()
    conn._pf_proc.poll.return_value = None
    conn.client = Mock()
    conn.client.exec_once.return_value = {"state": "SUCCEEDED", "body": {
        "results": [{"type": "profiler", "executeResult": "Profiler is not active"}]}}
    return conn


def interrupted_worker():
    """End this child interpreter while its daemon sampler is waiting for a result."""
    from services.profiler_service import ProfilerService
    service = ProfilerService()
    verified = threading.Event()

    class Sampling:
        def __init__(self, connection, progress_callback):
            self.progress = progress_callback

        def run(self, **kwargs):
            self.progress({"sampling_started": True})
            verified.set()
            threading.Event().wait(60)

    service.workflow_factory = Sampling
    conn = fake_sampling_connection()
    task_id = service.create_task("qa/orders/orders-1", user_id=1, connection=conn)
    assert service.start_task(task_id, conn)["success"]
    assert verified.wait(10)


def replay_cpu(capture, root, base, client, request):
    """Replay the isolated JVM fixture through real Flask routes and the worker. No kubectl."""
    from unittest.mock import Mock
    from urllib.error import HTTPError
    from models.db import db
    from services.profiler_service import get_profiler_service
    from services.evidence_parsers.cpu_profile import parse_collapsed_stacks

    idle, running, stopped, sample = [
        json.loads(line) for line in capture.read_text(encoding="utf-8-sig").splitlines()
    ]
    duration = sample.get("duration", 2)
    method = sample.get("method", "PilotSampler.hot")
    assert (duration, method) in {(2, "PilotSampler.hot"), (30, "HotCpuApplication.spinCpu")}
    payload = sample["collapsed"].encode()
    assert len(payload) == sample["bytes"]
    conn = fake_sampling_connection()
    conn.connection_id = "qa/replay"
    conn.connect = Mock(return_value=(True, "replay"))
    conn._pf_proc = Mock()
    conn._pf_proc.poll.return_value = None
    conn.executor.get_pod_json.return_value = {}
    conn.executor.get_pod_phase.return_value = "Running"

    def probe(ns, pod, container, command, **kwargs):
        stamp = f"{len(payload)}:123:456"
        if "sha256sum <" in command:
            stamp += "\n" + hashlib.sha256(payload).hexdigest() + "  -"
        return 0, stamp, ""

    conn.executor.exec_pod.side_effect = probe
    commands = []
    states = iter((idle, running, stopped))

    def execute(command, **kwargs):
        commands.append(command)
        if command == "profiler status":
            return next(states)
        assert command == "profiler start --event cpu" or command.startswith("profiler stop --format collapsed --file ")
        return {"state": "SUCCEEDED", "body": {"jobStatus": "TERMINATED"}}

    def copy(ns, pod, container, remote, local):
        assert commands[3].endswith(" --file " + remote)
        Path(local).write_bytes(payload)
        return 0, "", ""

    conn.client.exec_once.side_effect = execute
    conn.executor.cp_from_pod.side_effect = copy
    db.insert("connections", dict(id=conn.connection_id, owner_user_id=1,
              cluster_name="qa", namespace="orders", pod_name="orders-1"))
    service = get_profiler_service()
    with patch("server._get_connection_entry", return_value={"conn": conn, "owner_user_id": 1}), \
            patch.object(service, "task_run_root", root / "runs"):
        started = request("/api/profile/start", dict(conn_id=conn.connection_id, format="collapsed",
                          mode="profiler", event="cpu", duration=duration))
        task = started["task_id"]
        assert service.wait_for_task(task, duration + 10)
    route = "/api/profile/" + task
    assert request(route)["status"] == "completed"
    assert len(commands) == 5 and commands[::2] == ["profiler status"] * 3
    conn.executor.cp_from_pod.assert_called_once()
    assert request(route + "/download?preview=1")["text"] == sample["collapsed"][:8192]
    with client.open(base + route + "/download", timeout=10) as response:
        downloaded = response.read()
    assert downloaded == payload
    facts = parse_collapsed_stacks(downloaded.decode(), event="cpu")
    assert any(method in entry.method for entry in facts.top_self_methods)
    path = Path(db.fetch_one("SELECT output_path FROM profiler_tasks WHERE id=?", (task,))["output_path"])
    assert path.resolve().is_relative_to(root)
    path.write_bytes(payload.replace(method.encode(), b"X" * len(method), 1))
    try:
        client.open(base + route + "/download", timeout=10).close()
    except HTTPError as error:
        with error:
            assert error.code == 409, error.code
    else:
        raise AssertionError("replaced CPU profile was served")
    print("PASS offline CPU replay, HTTP start, publication, preview, download and rejection",
          facts.total_samples, "samples")


class PodFiles:
    def __init__(self):
        self.digest = ""
        self.corrupt = False
        self.installs = 0

    def cp_to_pod(self, namespace, pod, container, source, dest):
        assert namespace == "orders" and pod == "demo-1" and ".part-" in dest
        self.digest = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        return 0, "", ""

    def exec_pod(self, namespace, pod, container, command, timeout):
        if "sha256sum" in command:
            return 0, ("b" * 64 if self.corrupt else self.digest) + "  demo.jar", ""
        if "mv -f" in command:
            self.installs += 1
        return 0, "", ""


def run(root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(SECRET_KEY=secrets.token_hex(32), ADMIN_PASSWORD=secrets.token_hex(14),
                      DB_FILE=str(root / "db.sqlite"), CLUSTERS_FILE=str(root / "clusters.json"),
                      OUTPUT_DIR=str(root / "profiles"), AIOPS_SERVICE_REVIEW_ENABLED="0",
                      AGENT_WEBHOOK_URLS="", EVIDENCE_AUTOMATION_ENABLED="0")
    (root / "clusters.json").write_text("[]", encoding="utf-8")
    import server
    from api import task_center
    from models.db import db

    server.initialize_runtime_services()
    try:
        assert task_center._recovery_finished.wait(10), "startup reconciliation did not finish"
        assert not task_center.scheduler_problem(), task_center.scheduler_problem()
        with make_server("127.0.0.1", 0, server.app, threaded=True) as listener:
            worker = threading.Thread(target=listener.serve_forever, daemon=True)
            worker.start()
            try:
                base = f"http://127.0.0.1:{listener.server_port}"
                client = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))

                def request(path, data=None):
                    req = Request(base + path, data=json.dumps(data).encode() if data is not None else None,
                                  headers={"Content-Type": "application/json"})
                    with client.open(req, timeout=10) as response:
                        return json.load(response)

                assert request("/api/health")["status"] == "ready"
                assert request("/api/live")["status"] == "alive"
                if "--browser" in sys.argv:
                    import subprocess
                    artifact = root / "profiles" / "sample.txt"
                    large = "--large-download" in sys.argv
                    with artifact.open("wb") as stream:
                        stream.write(b"QA verified sample")
                        if large:
                            stream.truncate(32 * 1024 * 1024)
                    with artifact.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    target = dict(cluster_name="qa", namespace="orders", pod_name="orders-1")
                    db.insert("connections", dict(id="qa/orders/orders-1", owner_user_id=1, **target))
                    from services.profiler_artifacts import publish
                    db.insert("profiler_tasks", dict(id="qa-sample", user_id=1, type="threaddump",
                              connection_id="qa/orders/orders-1", status="running", **target))
                    sample = db.fetch_one("SELECT * FROM profiler_tasks WHERE id='qa-sample'")
                    publish(db, artifact.parent, sample, str(artifact), [], "sample", sample["created_at"])
                    cpu_file = artifact.parent / "qa-cpu.collapsed"
                    cpu_file.write_text("root;app.Run.hot 2\n" + "".join(f"root;m{i} 1\n" for i in range(17)), encoding="utf-8")
                    cpu_target = dict(target, pod_name="orders-2")
                    db.insert("connections", dict(id="qa/orders/orders-2", owner_user_id=1, **cpu_target))
                    db.insert("profiler_tasks", dict(id="qa-cpu", user_id=1, type="profiler", mode="profiler",
                              format="collapsed", event="cpu", duration=60, connection_id="qa/orders/orders-2",
                              status="running", created_at="2026-12-29 10:10:00", **cpu_target))
                    cpu = db.fetch_one("SELECT * FROM profiler_tasks WHERE id='qa-cpu'")
                    publish(db, artifact.parent, cpu, str(cpu_file), [], "cpu", cpu["created_at"])
                    for index, hits in enumerate((70, 35)):
                        name = f"qa-pair-{index}"
                        path = artifact.parent / (name + ".collapsed")
                        path.write_text(f"root;app.Run.hot {hits}\nroot;worker {100 - hits}", encoding="utf-8")
                        db.insert("profiler_tasks", dict(id=name, user_id=1, type="profiler", mode="profiler",
                                  format="collapsed", event="cpu", duration=60, connection_id="qa/orders/orders-2",
                                  created_at=f"2026-12-29 10:0{index * 3}:00", status="running", **cpu_target))
                        task = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (name,))
                        publish(db, artifact.parent, task, str(path), [], "cpu", f"2026-12-29 10:0{index * 3 + 1}:00")
                    project = Path(__file__).resolve().parents[1]
                    import multiprocessing
                    child = multiprocessing.get_context("spawn").Process(target=interrupted_worker)
                    child.start()
                    child.join(25)
                    assert child.exitcode == 0
                    conn = fake_sampling_connection()
                    with patch("api.profiler.get_connection_entry", return_value={"conn": conn, "owner_user_id": 1}):
                        subprocess.run(
                            ["node", "e2e-test/interaction-regression.js"], cwd=project,
                            env=dict(os.environ, QA_PORT=str(listener.server_port),
                                     QA_DOWNLOAD_SHA256=digest, QA_DOWNLOAD_SIZE=str(artifact.stat().st_size)),
                            check=True, timeout=180,
                        )
                    assert [call.args[0] for call in conn.client.exec_once.call_args_list] == ["profiler status"] * 2
                    assert db.fetch_one("SELECT status FROM profiler_tasks WHERE type='cpu'")["status"] == "failed"
                    audit = db.fetch_all(
                        "SELECT id, user_id, resource_id, action, details FROM audit_logs "
                        "WHERE action IN ('sampling_inspected', 'sampling_interrupted') ORDER BY id")
                    assert [row["action"] for row in audit] == ["sampling_inspected", "sampling_interrupted"]
                    inspected, closed = audit
                    assert inspected["user_id"] == closed["user_id"] == 1
                    assert inspected["resource_id"] == closed["resource_id"]
                    assert json.loads(closed["details"]) == {**json.loads(inspected["details"]), "receipt": inspected["id"]}
                    print("PASS interrupted sampler process, two read-only probes and one audited failure")
                assert request("/api/auth/login", {"username": "admin", "password": os.environ["ADMIN_PASSWORD"]})["ok"]
                if "--replay-cpu" in sys.argv:
                    capture = Path(sys.argv[sys.argv.index("--replay-cpu") + 1])
                    replay_cpu(capture, root, base, client, request)
                request("/api/tasks/tool-packages")
                jar = root / "demo.jar"
                jar.write_bytes(b"test-only artifact")
                pid = db.insert("tool_packages", {
                    "name": "smoke-arthas", "tool_type": "arthas", "status": "active",
                    "file_path": str(jar), "sha256": hashlib.sha256(jar.read_bytes()).hexdigest(),
                    "install_path": "/tmp/demo.jar",
                })
                target = dict(cluster_name="sandbox", namespace="orders", pod_name="demo-1", artifact_system="")
                runner = PodFiles()
                with patch.object(task_center.tool_distribution_gateway, "_runner", return_value=runner):
                    url = f"/api/tasks/tool-packages/{pid}/distribute"
                    assert request(url, target)["sha256_match"] is True
                    runner.corrupt = True
                    result = request(url, target)
                    assert not result["ok"] and result["sha256_match"] is False
                    assert runner.installs == 1
                rows = db.fetch_all("SELECT status FROM tool_package_distributions WHERE package_id=? ORDER BY id", (pid,))
                assert [row["status"] for row in rows] == ["success", "failed"]
                print("PASS startup, login, catalog, verified distribution and rejected corruption", flush=True)
            finally:
                listener.shutdown()
                worker.join()
    finally:
        server._cleanup_runtime_services()


if __name__ == "__main__":
    original = Path.cwd()
    if "--replay-cpu" in sys.argv:
        index = sys.argv.index("--replay-cpu") + 1
        sys.argv[index] = str(Path(sys.argv[index]).resolve(strict=True))
    (original / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=original / "tmp") as directory:
        try:
            os.chdir(directory)
            run(Path(directory))
        finally:
            os.chdir(original)
