"""Exercise the hotfix preparation boundary without changing a running JVM."""
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from api import hotfix
from services.authorization_service import AuthorizationService
from services.hotfix_service import HotfixService

CONN = "qa/orders/orders-1"
SOURCE = b"package qa; public class Demo {}"


def demo_class(method=b"run", major=52, flags=1, extra=b""):
    import struct

    def u2(n):
        return struct.pack(">H", n)

    def utf(value):
        return b"\x01" + u2(len(value)) + value

    pool = utf(b"qa/Demo") + b"\x07\x00\x01" + utf(b"java/lang/Object") + b"\x07\x00\x03"
    pool += utf(method) + utf(b"()V") + utf(b"SourceFile") + utf(b"Demo" + extra + b".java")
    return (b"\xca\xfe\xba\xbe\x00\x00" + u2(major) + u2(9) + pool + u2(flags | 0x400)
            + u2(2) + u2(4) + u2(0) + u2(0) + u2(1) + u2(0x401) + u2(5) + u2(6) + u2(0)
            + u2(1) + u2(7) + u2(0) + u2(2) + u2(8))


BYTECODE = demo_class()


def response(*rows):
    return {"state": "SUCCEEDED", "body": {"results": list(rows)}}


@pytest.fixture
def setup(tmp_path):
    service = HotfixService(str(tmp_path / "artifacts"))
    conn = Mock()
    conn.target = SimpleNamespace(namespace="orders", pod_name="orders-1", container="app", cluster_name="qa")
    conn.profiler_identity.return_value = {"pod_uid": "u", "pid": 11, "start_ticks": 10}
    conn.matches_profiler_identity.return_value = True
    return service, conn


@pytest.mark.parametrize("count", [1, 0, 2, True, None, "1"])
def test_sc_total_must_match_single_visible_class(setup, count):
    service, conn = setup
    conn.http_client.exec_once.return_value = response(
        {"type": "sc", "classInfo": {"name": "qa.Demo", "classLoaderHash": "31206beb"}},
        {"type": "row_affect", "rowCount": count}, {"type": "status", "statusCode": 0})
    if type(count) is int and count == 1:
        assert service.unique_loader(conn.http_client, "qa.Demo") == "31206beb"
    else:
        with pytest.raises(ValueError, match="匹配数量"):
            service.unique_loader(conn.http_client, "qa.Demo")


def test_jad_skips_non_source_rows_and_rejects_command_failure(setup):
    service, conn = setup
    conn.http_client.exec_once.side_effect = [
        response({"type": "status", "statusCode": 0}, {"source": SOURCE.decode()}),
        response({"source": SOURCE.decode()}, {"type": "status", "statusCode": 1}),
        response({"source": SOURCE.decode()}, {"source": SOURCE.decode()}),
    ]
    good = service.execute_jad(conn, "qa.Demo", CONN, 1)
    assert Path(good["artifact_path"]).read_bytes() == SOURCE
    for name in ("qa.Demo", "qa.Demo", "qa.*"):
        assert not service.execute_jad(conn, name, CONN, 1)["ok"]
    assert conn.http_client.exec_once.call_count == 3


@pytest.mark.parametrize("fault", [
    None, "ambiguous", "wrong_class", "upload_mismatch", "command_failed", "extra_class",
    "wrong_output", "corrupt_transfer", "replacement", "no_hash_tool", "bad_magic",
    "wrong_bytecode_name", "truncated_bytecode", "loader_changed",
])
def test_compile_publishes_only_verified_candidate(setup, fault):
    service, conn = setup
    source = service.upload_file(CONN, SOURCE, "Demo.java", 1)
    info = {"classInfo": {"name": "qa.Other" if fault == "wrong_class" else "qa.Demo", "classLoaderHash": "abc1"}}
    conn.http_client.exec_once.side_effect = [
        response(*([info] * (2 if fault == "ambiguous" else 1))),
        response({"type": "status", "statusCode": 1 if fault == "command_failed" else 0}),
        response({"classInfo": {"name": "qa.Demo", "classLoaderHash": "abc2" if fault == "loader_changed" else "abc1"}}),
    ]
    executor = conn.executor
    data = {"bad_magic": b"badclass", "wrong_bytecode_name": BYTECODE.replace(b"qa/Demo", b"qa/Else"),
            "truncated_bytecode": BYTECODE[:12]}.get(fault, BYTECODE)

    def execute(ns, pod, container, command, **kwargs):
        assert (ns, pod, container) == ("orders", "orders-1", "app")
        if command.startswith("find "):
            expected = command.split()[1] + "/qa/Demo.class"
            if fault == "wrong_output":
                expected = expected.replace("Demo", "Other")
            if fault == "extra_class":
                expected += "\n" + expected.replace("Demo", "Demo$1")
            return 0, expected, ""
        if command.startswith("wc "):
            return 0, str(len(data)), ""
        if command.startswith("sha256sum "):
            if fault == "no_hash_tool":
                return 127, "", "missing utility"
            original = SOURCE if command.endswith(".java") else data
            return 0, hashlib.sha256(original if fault != "upload_mismatch" else b"").hexdigest(), ""
        return 0, "", ""

    def download(ns, pod, container, remote, local):
        assert remote.endswith("/qa/Demo.class")
        Path(local).write_bytes(b"X" * len(data) if fault == "corrupt_transfer" else data)
        if fault == "replacement":
            conn.matches_profiler_identity.return_value = False
        return 0, "", ""

    executor.exec_pod.side_effect = execute
    executor.cp_to_pod.return_value = (0, "", "")
    executor.cp_from_pod.side_effect = download
    result = service.execute_mc(conn, source["file_path"], CONN, 1,
                                source_sha256=source["sha256"], expected_class_name="qa.Demo")
    if fault:
        assert not result["ok"] and result["error"] and not result.get("class_file")
        assert not list(service.output_base.rglob("*.class"))
        if fault in {"ambiguous", "wrong_class"}:
            executor.exec_pod.assert_not_called()
        if fault == "replacement":
            assert not any("rm -rf" in call.args[3] for call in executor.exec_pod.call_args_list)
        return
    assert result["ok"], result
    path, error = service.validate_class_artifact(result["class_file"], CONN)
    assert not error and path.read_bytes() == BYTECODE
    assert result["sha256"] == hashlib.sha256(BYTECODE).hexdigest()
    assert result["class_loader"] == "abc1"
    assert conn.http_client.exec_once.call_args_list[1].args[0].startswith("mc -c abc1 -d /tmp/arthas-mc-")
    assert conn.http_client.exec_once.call_count == 3
    assert result["source_sha256"] == source["sha256"] and result["java_file_path"] == source["file_path"]
    assert result["class_name"] == "qa.Demo"


def test_compile_requires_source_in_selected_connection(setup):
    service, conn = setup
    source = service.upload_file("qa/orders/other", SOURCE, "Demo.java", 1)
    assert not service.execute_mc(conn, source["file_path"], CONN, 1)["ok"]
    conn.http_client.exec_once.assert_not_called()


def test_preparation_refuses_stale_or_revoked_connection(setup, monkeypatch):
    from backend import app_context
    _, conn = setup
    monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=1, is_admin=False))
    entry = {"conn": conn, "owner_user_id": 1}
    monkeypatch.setattr(app_context, "get_connection_entry", lambda key: entry)
    monkeypatch.setattr(AuthorizationService, "can_access_cluster", lambda *_: True)
    monkeypatch.setattr(AuthorizationService, "can_access_namespace", lambda *_: False)
    assert hotfix._preparation_connection(CONN)[0] is None
    monkeypatch.setattr(AuthorizationService, "can_access_namespace", lambda *_: True)
    assert hotfix._preparation_connection(CONN)[0] is conn
    entry.clear()
    assert hotfix._preparation_connection(CONN)[0] is None


@pytest.mark.parametrize("fault,status", [
    (None, 200), ("changed", 409), ("replaced", 409), ("revoked", 403), ("confirmation", 400),
])
def test_review_is_bound_to_bytes_and_never_executes(setup, monkeypatch, fault, status):
    from flask import Flask
    service, conn = setup
    conn.profiler_identity.return_value.update(container="app")
    result = service.upload_file(CONN, BYTECODE, "Demo.class", 1)
    monkeypatch.setattr(hotfix, "_hotfix_service", service)
    check = Mock(side_effect=[(conn, None), (None if fault == "revoked" else conn, None)])
    monkeypatch.setattr(hotfix, "_preparation_connection", check)
    payload = dict(connection_id=CONN, class_file_path=result["file_path"], artifact_sha256=result["sha256"])
    if fault == "changed":
        Path(result["file_path"]).write_bytes(BYTECODE + b"changed")
    elif fault == "replaced":
        conn.matches_profiler_identity.return_value = False
    elif fault == "confirmation":
        payload["confirmed"] = True
    app = Flask(__name__)
    with app.test_request_context("/api/hotfix/candidate", method="POST", json=payload):
        response = app.make_response(hotfix.hotfix_candidate.__wrapped__())
        assert response.status_code == status
        if not fault:
            assert response.cache_control.no_store
            assert response.json["status"] == "review_only"
            assert response.json["structure"]["status"] == "missing_original"
            assert response.json["artifact_id"] == CONN + "/" + result["timestamp"] + "/Demo.class"
            assert response.json["artifact_sha256"] == result["sha256"]
        else:
            assert "artifact_id" not in response.json
    conn.http_client.exec_once.assert_not_called()


def test_manual_report_does_not_use_timestamp_as_directory(setup):
    service, _ = setup
    record = service.generate_verification_report(CONN, "2026-12-30T12:34:56Z", "qa.Demo", "", "", "")
    assert record["ok"]
    path = Path(record["report_path"])
    assert path.parent.parent == service.output_base / CONN
    assert ":" not in path.parent.name
    assert "待核实" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("original,decision,detail", [
    (demo_class(extra=b"Original"), "declarations_match", ""),
    (BYTECODE, "blocked", "完全相同"),
    (demo_class(method=b"execute"), "blocked", "移除方法"),
    (demo_class(major=65), "blocked", "版本"),
    (demo_class(flags=0), "blocked", "修饰符"),
    (BYTECODE.replace(b"qa/Demo", b"qb/Demo"), "blocked", "完整类名"),
    (BYTECODE.replace(b"java/lang/Object", b"java/lang/Number"), "blocked", "父类"),
])
def test_review_compares_only_managed_baseline(setup, monkeypatch, original, decision, detail):
    from flask import Flask
    service, conn = setup
    conn.profiler_identity.return_value.update(container="app")
    monkeypatch.setattr(hotfix, "_hotfix_service", service)
    monkeypatch.setattr(hotfix, "_preparation_connection", lambda key: (conn, None))

    def store(content):
        result = service.upload_file(CONN, content, "Demo.class", 1)
        return {"class_file_path": result["file_path"], "artifact_sha256": result["sha256"]}

    payload = dict(connection_id=CONN, **store(BYTECODE), original=store(original))
    app = Flask(__name__)
    with app.test_request_context("/", method="POST", json=payload):
        result = app.make_response(hotfix.hotfix_candidate.__wrapped__())
        shape = result.json["structure"]
        assert shape["status"] == decision
        assert shape["method_count"] == 1 and shape["java_release"] == 8
        assert detail in str(shape["differences"])
        assert shape["original_sha256"] == payload["original"]["artifact_sha256"]
        assert result.json["status"] == ("blocked" if decision == "blocked" else "review_only")
    Path(payload["original"]["class_file_path"]).write_bytes(original + b"x")
    with app.test_request_context("/", method="POST", json=payload):
        assert app.make_response(hotfix.hotfix_candidate.__wrapped__()).status_code == 409
    conn.http_client.exec_once.assert_not_called()


@pytest.mark.parametrize("content", [BYTECODE[:8], BYTECODE[:-1], BYTECODE + b"suffix",
                                     BYTECODE[:10] + b"\xff" + BYTECODE[11:], b"not a class"])
def test_inspector_refuses_incomplete_class(content):
    from services.hotfix_structure import inspect_class
    with pytest.raises(ValueError):
        inspect_class(content)


def test_inspector_reads_real_packaged_classes():
    from zipfile import ZipFile
    from services.hotfix_structure import inspect_class
    path = Path(__file__).resolve().parents[1] / "tools" / "arthas" / "arthas-boot.jar"
    with ZipFile(path) as archive:
        classes = [name for name in archive.namelist() if name.endswith(".class") and not name.startswith("META-INF/")]
        assert classes
        for name in classes:
            assert inspect_class(archive.read(name)).name + ".class" == name


@pytest.mark.parametrize("fault", [
    None, "nested", "ambiguous", "wrong_class", "wrong_hash", "changed_loader", "changed_jvm",
    "multiple_outputs", "wrong_directory", "command_failed", "changed_permission", "cancelled", "old_identity",
])
def test_runtime_backup_and_review(setup, monkeypatch, fault, conformant_database):
    from flask import Flask
    from models.db import Database
    from services import audit_service

    service, conn = setup
    identity = dict(conn.profiler_identity.return_value, container="app")
    conn.profiler_identity.return_value = identity
    candidate = service.upload_file(CONN, BYTECODE, "Demo.class", 1)
    payload = dict(connection_id=CONN, class_file_path=candidate["file_path"], artifact_sha256=candidate["sha256"])
    content = demo_class(extra=b"Original")
    if fault == "wrong_class":
        content = content.replace(b"qa/Demo", b"qa/Else")
    loader = ["abc1"]
    requested = []
    database = Database.for_path(conformant_database)
    monkeypatch.setattr(hotfix, "db", database)
    monkeypatch.setattr(audit_service, "db", database)

    def arthas(command, **kwargs):
        if command == "sc -d qa.Demo":
            item = {"classInfo": {"name": "qa.Demo", "classLoaderHash": loader[0]}}
            return response(item, item) if fault == "ambiguous" else response(item)
        assert command.startswith("dump -c abc1 -d /tmp/arthas-backup-") and command.endswith(" -l 1 qa.Demo")
        requested.append(command)
        if fault == "changed_loader":
            loader[0] = "fff"
        if fault == "changed_jvm":
            conn.matches_profiler_identity.return_value = False
        return response({"type": "status", "statusCode": 1 if fault == "command_failed" else 0})

    def execute(ns, pod, container, command, **kwargs):
        if command.startswith("find "):
            directory = command.split()[1]
            if fault == "nested":
                directory += "/jdk.internal.loader.ClassLoaders$AppClassLoader-abc1"
            if fault == "wrong_directory":
                directory += "/.."
            path = directory + "/qa/Demo.class"
            return 0, path + ("\n" + path if fault == "multiple_outputs" else ""), ""
        if command.startswith("wc "):
            return 0, str(len(content)), ""
        if command.startswith("sha256sum"):
            return 0, hashlib.sha256(content).hexdigest(), ""
        return 0, "", ""

    def download(ns, pod, container, remote, local):
        Path(local).write_bytes(content if fault != "wrong_hash" else b"x" * len(content))
        return 0, "", ""

    conn.executor.cp_from_pod.side_effect = download
    conn.executor.exec_pod.side_effect = execute
    conn.http_client.exec_once.side_effect = arthas
    monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=1))
    monkeypatch.setattr(hotfix, "_hotfix_service", service)
    monkeypatch.setattr(hotfix, "_preparation_connection",
                        lambda key: (None, "revoked") if fault == "changed_permission" and requested else (conn, None))
    app = Flask(__name__)

    def call(view, data):
        with app.test_request_context("/", method="POST", json=data):
            return app.make_response(view.__wrapped__())

    result = call(hotfix.hotfix_backup, dict(payload, confirmed=fault != "cancelled",
                  identity={} if fault == "old_identity" else identity))
    receipts = database.fetch_all("SELECT details FROM audit_logs WHERE action='hotfix_backup_saved'")
    conn.executor.cp_to_pod.assert_not_called()
    if fault not in (None, "nested"):
        assert result.status_code in (403, 409) and not receipts
        assert len(list(service.output_base.rglob("*.class"))) == 1
        if fault in ("cancelled", "old_identity", "ambiguous"):
            assert not requested
        if fault == "changed_jvm":
            assert not any("rm -rf" in c.args[3] for c in conn.executor.exec_pod.call_args_list)
        return
    assert result.status_code == 200 and result.cache_control.no_store and len(receipts) == 1
    data = dict(payload, backup_id=result.json["backup_id"], original=result.json["original"])
    assert Path(data["original"]["class_file_path"]).read_bytes() == content
    review = call(hotfix.hotfix_candidate, data)
    assert review.json["structure"]["backup_id"] == data["backup_id"]
    assert review.json["structure"]["loader"] == "abc1"
    assert review.json["structure"]["status"] == "declarations_match"
    hotfix.current_user.id = 2
    assert call(hotfix.hotfix_candidate, data).status_code == 409
    hotfix.current_user.id = 1
    loader[0] = "ff"
    assert call(hotfix.hotfix_candidate, data).status_code == 409
    loader[0] = "abc1"
    conn.profiler_identity.return_value = dict(identity, start_ticks=99)
    assert call(hotfix.hotfix_candidate, data).status_code == 409
    assert len(requested) == 1


@pytest.fixture
def change_case(setup, monkeypatch, conformant_database):
    import json
    from flask import Flask
    from models.db import Database

    service, conn = setup
    database = Database.for_path(conformant_database)
    reviewer = database.insert("users", dict(username="other-reviewer", password_hash="disabled", role="admin"))
    identity = dict(conn.profiler_identity.return_value, container="app")
    conn.profiler_identity.return_value = identity
    conn.http_client.exec_once.return_value = response({"classInfo": {"name": "qa.Demo", "classLoaderHash": "abc1"}})
    candidate = service.upload_file(CONN, BYTECODE, "Demo.class", 1)
    original = service.upload_file(CONN, demo_class(extra=b"Original"), "Demo.class", 1)
    key = "e" * 32
    metadata = dict(identity=identity, connection_id=CONN, loader="abc1", name="qa.Demo",
                    candidate_id=Path(candidate["file_path"]).relative_to(service.output_base).as_posix(),
                    candidate_sha256=candidate["sha256"],
                    original=dict(class_file_path=original["file_path"], artifact_sha256=original["sha256"]))
    database.insert("audit_logs", dict(user_id=1, resource_type="hotfix", resource_id=key,
                                       action="hotfix_backup_saved", details=json.dumps(metadata)))
    monkeypatch.setattr(hotfix, "_hotfix_service", service)
    monkeypatch.setattr(hotfix, "_preparation_connection", lambda k: (conn, None))
    monkeypatch.setattr(hotfix, "db", database)
    app = Flask(__name__)

    def call(action=None, actor=1, admin=True, connection=CONN, **kwargs):
        monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=actor, is_admin=admin))
        data = dict(connection_id=connection)
        params = dict(query_string=data) if not action else dict(
            method="POST", json=dict(data, backup_id=key, action=action, **kwargs))
        with app.test_request_context("/", **params):
            return app.make_response(hotfix.hotfix_changes_api.__wrapped__())

    return SimpleNamespace(call=call, db=database, reviewer=reviewer, candidate=candidate, conn=conn)


def test_hotfix_review_journal_is_bound_to_owner_and_target(change_case):
    case = change_case
    call = case.call
    assert call().json["changes"][0]["actions"] == ["submit"]
    assert call(actor=case.reviewer, admin=False).json["changes"] == []
    assert call(connection="qa/orders/orders-2").json["changes"] == []
    assert call("restore", actor=case.reviewer).status_code == 403
    assert call("restore").json["class_file_path"] == case.candidate["file_path"]
    assert call("submit", reason="fix", verification="test", confirmed=True).status_code == 400
    assert call("submit", reason="fix", verification=" ").status_code == 400
    assert call("submit", reason="fix", verification="test").json["status"] == "submitted"
    assert call("submit", reason="again", verification="test").status_code == 409
    assert call("approve", comment="self").status_code == 409
    assert call("approve", actor=case.reviewer, admin=False, comment="no").status_code == 404
    assert call("approve", actor=case.reviewer, comment="checked").json["status"] == "approved"
    assert call("withdraw", comment="late").status_code == 409
    result = call()
    row = result.json["changes"][0]
    assert result.cache_control.no_store and row["reviewer"] == case.reviewer
    assert row["comment"] == "checked" and row["reason"] == "fix" and row["verification"] == "test"
    assert row["actions"] == [] and "receipt" not in row
    assert all(args.args[0] == "sc -d qa.Demo" for args in case.conn.http_client.exec_once.call_args_list)


@pytest.mark.parametrize("fault", ["loader", "jvm", "artifact"])
def test_hotfix_changed_target_cannot_be_approved(change_case, fault):
    case = change_case
    assert case.call("submit", reason="fix", verification="test").status_code == 200
    if fault == "loader":
        case.conn.http_client.exec_once.return_value = response({"classInfo": {"name": "qa.Demo", "classLoaderHash": "bb"}})
    elif fault == "jvm":
        case.conn.profiler_identity.return_value = dict(case.conn.profiler_identity.return_value, start_ticks=20)
    else:
        Path(case.candidate["file_path"]).write_bytes(BYTECODE + b"x")
    assert case.call("approve", actor=case.reviewer, comment="checked").status_code == 409
    assert case.call("restore").status_code == 409
    assert case.call("reject", actor=case.reviewer, comment="target changed").status_code == 200
    assert case.call().json["changes"][0]["status"] == "rejected"


def test_hotfix_concurrent_decisions_are_exclusive(change_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from services import hotfix_changes
    case = change_case
    assert case.call("submit", reason="fix", verification="test").status_code == 200
    item = hotfix_changes.changes(case.db, CONN, 1, True)[0]
    barrier = Barrier(2)

    def decide(action):
        barrier.wait(timeout=10)
        try:
            return hotfix_changes.append_decision(case.db, item, case.reviewer, action, {"comment": "review"},
                                                  {"ip_address": None, "user_agent": None})["status"]
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, ["approve", "reject"]))
    assert results.count("conflict") == 1
    assert case.call().json["changes"][0]["status"] in results


@pytest.mark.parametrize("key,label", [
    ("pod_uid", "Pod UID"), ("container", "容器"), ("pid", "PID"), ("start_ticks", "进程启动时刻"),
])
def test_restore_explains_stale_identity_before_access(change_case, key, label):
    case = change_case
    case.conn.profiler_identity.return_value[key] = "changed"
    response = case.call("restore")
    assert response.status_code == 409 and label in response.json["error"]
    case.conn.matches_profiler_identity.assert_not_called()
    case.conn.http_client.exec_once.assert_not_called()


def test_reviewed_rollback_requires_verification_and_second_reviewer(change_case):
    case = change_case
    call = case.call
    assert call("submit", reason="fix", verification="orders").status_code == 200
    assert call("approve", actor=case.reviewer, comment="checked").status_code == 200
    assert call("verify", comment="too early").status_code == 409
    assert call("sync", run_id="client-supplied").status_code == 400
    assert call("_dispatch").status_code == 400
    # Inject the recorded execution milestone. Full evidence matching is covered by the confirmation suite.
    case.db.insert("audit_logs", dict(user_id=1, resource_type="hotfix_change", resource_id="e" * 32,
                                      action="hotfix_change_applied", details='{"run_id":"qa-1"}'))
    assert call("regression", comment="latency doubled").json["status"] == "regressed"
    assert call("request_rollback", comment="restore version A").json["status"] == "rollback_requested"
    assert call("approve_rollback", comment="self").status_code == 409
    assert call("approve_rollback", actor=case.reviewer, comment="approved").json["status"] == "rollback_approved"
    item = call().json["changes"][0]
    assert item["can_confirm"] and item["reviewer"] == case.reviewer
    assert item["timeline"][-2]["comment"] == "restore version A"
    assert call("verify_rollback", comment="early").status_code == 409
    assert call("request_rollback", comment="duplicate").status_code == 409


@pytest.mark.parametrize("fault", [None, "cancel", "wrong_digest", "jvm_changed", "arthas_failed", "expired", "missing_report"])
def test_reviewed_hotfix_prepare_confirm_and_real_adapter(change_case, monkeypatch, tmp_path, fault):
    from contextlib import nullcontext
    import json
    from flask import Flask
    from api import agent as agent_api, task_center
    from services.agent_harness.session_store import AgentSessionStore

    case = change_case
    assert case.call("submit", reason="fix", verification="test").status_code == 200
    app = Flask(__name__)
    store = AgentSessionStore(database=case.db)
    monkeypatch.setattr(agent_api, "db", case.db)
    monkeypatch.setattr(agent_api, "get_agent_session_store", lambda **kw: store)
    monkeypatch.setattr(agent_api, "_agent_scope_resolver", lambda: SimpleNamespace(resolve=lambda scope, actor: scope))
    monkeypatch.setattr(task_center, "db", case.db)
    monkeypatch.setattr(task_center, "_RUN_LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(task_center, "_audit_task_run", lambda *args: None)
    conn = case.conn
    conn.pinned_sampling_transport.side_effect = lambda *_: nullcontext()
    class_calls = []
    expected_bytes = [BYTECODE]

    def arthas(command, **kwargs):
        if command.startswith("sc -d "):
            return response({"classInfo": {"name": "qa.Demo", "classLoaderHash": "abc1"}})
        assert command.startswith("redefine -c abc1 /tmp/arthas-redefine-")
        class_calls.append(command)
        status = {"type": "status", "statusCode": 1 if fault == "arthas_failed" else 0}
        if fault == "missing_report":
            return response(status)
        return response({"type": "redefine", "redefinitionCount": 1, "redefinedClasses": ["qa.Demo"]}, status)
    conn.http_client.exec_once.side_effect = arthas

    def upload(ns, pod, container, local, remote):
        assert (ns, pod, container) == ("orders", "orders-1", "app")
        assert Path(local).read_bytes() == expected_bytes[0]
        return 0, "", ""
    conn.executor.cp_to_pod.side_effect = upload

    def exec_pod(ns, pod, container, command, **kwargs):
        if command.startswith("sha256sum"):
            digest = hashlib.sha256(expected_bytes[0]).hexdigest()
            return 0, ("a" * 64 if fault == "wrong_digest" else digest), ""
        return 0, "", ""
    conn.executor.exec_pod.side_effect = exec_pod
    key = {"connection_id": CONN, "backup_id": "e" * 32}

    def call(view, payload, actor=1):
        monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=actor, is_admin=True))
        with app.test_request_context("/", method="POST", json=payload):
            return app.make_response(view.__wrapped__())
    assert call(hotfix.hotfix_prepare, key).status_code == 409
    assert case.call("approve", actor=case.reviewer, comment="checked").status_code == 200
    assert call(hotfix.hotfix_prepare, key, case.reviewer).status_code == 409
    prepared = call(hotfix.hotfix_prepare, key)
    assert prepared.status_code == 200, prepared.json
    pending = prepared.json
    assert pending["sha256"] == hashlib.sha256(BYTECODE).hexdigest()
    assert case.db.count("task_logs") == 0 and not class_calls
    payload = {**key, "session_id": pending["session_id"], "action_id": pending["action_id"],
               "class_file_path": pending["class_file_path"], "confirmed": False}
    assert call(hotfix.hotfix_redefine, payload).status_code == 409
    if fault == "cancel":
        assert not class_calls and case.db.count("task_logs") == 0
        return
    if fault == "jvm_changed":
        conn.profiler_identity.return_value = dict(conn.profiler_identity.return_value, start_ticks=99)
    if fault == "expired":
        row = case.db.fetch_one("SELECT id,payload_json FROM agent_events WHERE event_type='confirmation'")
        data = json.loads(row["payload_json"])
        data["expires_at"] = "2000-01-01T00:00:00+00:00"
        case.db.update("agent_events", {"payload_json": json.dumps(data)}, "id=?", (row["id"],))
    payload["confirmed"] = True
    result = call(hotfix.hotfix_redefine, payload)
    if fault == "expired":
        assert result.status_code == 409 and not class_calls and case.db.count("task_logs") == 0
        assert case.call().json["changes"][0]["status"] == "approved"
        assert call(hotfix.hotfix_prepare, key).status_code == 200
        return
    if fault == "jvm_changed":
        assert result.status_code == 409 and not class_calls and case.db.count("task_logs") == 0
        return
    assert case.db.count("task_logs") == 1, result.json
    run = case.db.fetch_one("SELECT * FROM task_logs")
    assert run["execution_type"] == "hotfix"
    assert json.loads(run["params_json"])["tool_params"]["artifact_sha256"] == pending["sha256"]
    if fault:
        assert run["status"] == "failed" and result.status_code == 409
        assert case.call("sync").status_code == 409
        assert len(class_calls) == (1 if fault in ("arthas_failed", "missing_report") else 0)
    else:
        assert result.status_code == 200, result.json
        assert run["status"] == "success"
        assert result.json["run_id"] == run["id"] and len(class_calls) == 1
        event = result.json["event"]
        assert {key: event[key] for key in ("event_type", "status", "session_id", "action_id", "plan_step_id", "run_id")} == {
            "event_type": "evidence", "status": "completed", "session_id": pending["session_id"],
            "action_id": pending["action_id"], "plan_step_id": "hotfix.redefine", "run_id": run["id"],
        }
        assert case.call("sync").json == {
            "ok": True, "backup_id": key["backup_id"], "status": "applied", "run_id": run["id"],
        }
    assert call(hotfix.hotfix_redefine, payload).status_code == 409
    assert case.db.count("task_logs") == 1
    if fault is None:
        assert case.call("regression", comment="test failed").json["status"] == "regressed"
        assert case.call("request_rollback", comment="restore original").json["status"] == "rollback_requested"
        assert case.call("approve_rollback", actor=case.reviewer, comment="checked").json["status"] == "rollback_approved"
        expected_bytes[0] = demo_class(extra=b"Original")
        rollback = call(hotfix.hotfix_prepare, key)
        assert rollback.status_code == 200 and rollback.json["rollback"]
        assert rollback.json["sha256"] == hashlib.sha256(expected_bytes[0]).hexdigest()
        rolled = call(hotfix.hotfix_redefine, {
            **key, "session_id": rollback.json["session_id"],
            "action_id": rollback.json["action_id"],
            "class_file_path": rollback.json["class_file_path"], "confirmed": True,
        })
        assert rolled.status_code == 200, rolled.json
        assert case.call("sync").json == {
            "ok": True, "backup_id": key["backup_id"], "status": "rolled_back", "run_id": rolled.json["run_id"],
        }
        assert len(class_calls) == case.db.count("task_logs") == 2


@pytest.mark.parametrize("fault", [None, "wrong_digest", "wrong_class", "missing_digest"])
def test_compile_route_binds_source_revision_before_remote_work(setup, monkeypatch, fault):
    from flask import Flask

    service, conn = setup
    source = service.upload_file(CONN, SOURCE, "Demo.java", 1)
    monkeypatch.setattr(hotfix, "_hotfix_service", service)
    monkeypatch.setattr(hotfix, "_preparation_connection", lambda _: (conn, None))
    monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=1))
    monkeypatch.setattr(hotfix.AuditService, "log_event", Mock())
    monkeypatch.setattr(service, "_receive_class", Mock(return_value=BYTECODE))
    conn.http_client.exec_once.return_value = response({"classInfo": {"name": "qa.Demo", "classLoaderHash": "abc1"}})
    payload = {"connection_id": CONN, "java_file_path": source["file_path"], "source_sha256": source["sha256"],
               "expected_class_name": "qa.Demo"}
    if fault == "wrong_digest":
        payload["source_sha256"] = "0" * 64
    elif fault == "wrong_class":
        payload["expected_class_name"] = "elsewhere.Demo"
    elif fault == "missing_digest":
        del payload["source_sha256"]
    app = Flask(__name__)
    with app.test_request_context("/", method="POST", json=payload):
        result = app.make_response(hotfix.hotfix_compile.__wrapped__())
    if fault:
        assert result.status_code == 400 and not result.json.get("class_file")
        conn.http_client.exec_once.assert_not_called()
        service._receive_class.assert_not_called()
    else:
        assert result.status_code == 200, result.json
        assert result.json["class_name"] == "qa.Demo"
        assert result.json["source_sha256"] == source["sha256"]
        assert result.json["java_file_path"] == source["file_path"]
        service._receive_class.assert_called_once()
