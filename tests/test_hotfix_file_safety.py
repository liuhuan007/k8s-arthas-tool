import hashlib
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, jsonify

from api import agent as agent_api
from api import hotfix
from services import hotfix_service as hotfix_service_module
from services.hotfix_service import HotfixService


CONNECTION_ID = "prod/orders/orders-1"
TIMESTAMP = "20261128000000"
ARTIFACT_ID = f"{CONNECTION_ID}/{TIMESTAMP}/Foo.class"
VALID_CLASS = b"\xca\xfe\xba\xbe\x00\x00\x00\x34"
TAMPERED_CLASS = b"\xca\xfe\xba\xbe\x00\x00\x00\x35"
VALID_SHA256 = hashlib.sha256(VALID_CLASS).hexdigest()
MAX_ARTIFACT_SIZE = 16 * 1024 * 1024


class _FixedDateTime:
    @classmethod
    def now(cls):
        return datetime(2026, 11, 28, 0, 0, 0)


@pytest.fixture
def service(tmp_path, monkeypatch):
    output_base = tmp_path / "data" / "hotfix"
    output_base.mkdir(parents=True)
    instance = HotfixService(str(output_base))
    monkeypatch.setattr(hotfix_service_module, "datetime", _FixedDateTime)
    monkeypatch.setattr(instance, "_revision_id", lambda: TIMESTAMP)
    return instance


def _artifact_path(service, content=VALID_CLASS):
    path = service.output_base / CONNECTION_ID / TIMESTAMP / "Foo.class"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _connection():
    return SimpleNamespace(
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-1",
            container_name="",
        ),
        http_client=SimpleNamespace(exec_once=Mock()),
    )


def _forbid_execution_side_effects(monkeypatch, service, connection):
    sha256 = Mock(side_effect=AssertionError("hash must not run"))
    run = Mock(side_effect=AssertionError("subprocess must not run"))
    monkeypatch.setattr(service, "_calculate_sha256", sha256)
    monkeypatch.setattr(subprocess, "run", run)
    return sha256, run, connection.http_client.exec_once


def _assert_rejected_without_execution(result, mocks, tmp_path, reason_code):
    assert result["ok"] is False
    assert result["reason_code"] == reason_code
    assert str(tmp_path) not in json.dumps(result, ensure_ascii=False)
    for operation in mocks:
        operation.assert_not_called()


def _directory_link(link, target):
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            pytest.skip(f"junction creation unavailable: {completed.stderr.strip()}")
    else:
        os.symlink(target, link, target_is_directory=True)


def _execute_bound_redefine(service, connection, artifact):
    bound, reason_code = service.prepare_class_artifact(
        artifact.as_posix(), CONNECTION_ID,
    )
    assert bound is not None, reason_code
    with service.bind_class_artifact(bound):
        return service.execute_redefine(
            connection, artifact.as_posix(), CONNECTION_ID, 1,
        )


def test_redefine_accepts_absolute_managed_class_and_reaches_governed_transport(service, monkeypatch):
    artifact = _artifact_path(service)
    connection = _connection()
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    connection.http_client.exec_once.return_value = {
        "state": "SUCCEEDED",
        "message": "redefine succeeded",
        "body": {"results": [{"statusCode": 0}]},
    }
    monkeypatch.setattr(subprocess, "run", run)

    result = _execute_bound_redefine(service, connection, artifact)

    assert result["ok"] is True
    assert result["sha256"] == VALID_SHA256
    assert run.call_count == 2
    connection.http_client.exec_once.assert_called_once()
    assert "redefine /tmp/arthas-hotfix/20261128000000/Foo.class" in (
        connection.http_client.exec_once.call_args.args[0]
    )


def test_redefine_rejects_unbound_valid_artifact_before_execution(service, monkeypatch, tmp_path):
    artifact = _artifact_path(service)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(
        connection, artifact.as_posix(), CONNECTION_ID, 1,
    )

    _assert_rejected_without_execution(result, mocks, tmp_path, "hotfix_artifact_unbound")


@pytest.mark.parametrize(
    "kind",
    ["outside", "traversal", "backslash", "wrong_extension"],
)
def test_redefine_rejects_unsafe_paths_before_hash_or_execution(service, monkeypatch, tmp_path, kind):
    managed = service.output_base / CONNECTION_ID / TIMESTAMP
    managed.mkdir(parents=True)
    outside = tmp_path / "outside.class"
    outside.write_bytes(VALID_CLASS)
    paths = {
        "outside": outside.as_posix(),
        "traversal": (managed / ".." / ".." / ".." / "outside.class").as_posix(),
        "backslash": f"{CONNECTION_ID}/{TIMESTAMP}\\..\\..\\outside.class",
        "wrong_extension": (managed / "Foo.java").as_posix(),
    }
    (managed / "Foo.java").write_bytes(VALID_CLASS)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, paths[kind], CONNECTION_ID, 1)

    expected = "invalid_class_artifact" if kind == "wrong_extension" else "unsafe_artifact_path"
    _assert_rejected_without_execution(result, mocks, tmp_path, expected)


@pytest.mark.parametrize(
    "connection_id",
    [
        "../prod/orders/orders-1",
        "/prod/orders/orders-1",
        "prod/../orders/orders-1",
        "prod/.. /orders/orders-1",
        "prod/. /orders/orders-1",
        "prod/./orders/orders-1",
        "prod\\orders\\orders-1",
        "prod//orders/orders-1",
        "prod/orders/\x00orders-1",
        "C:/prod/orders/orders-1",
    ],
)
def test_redefine_rejects_unsafe_connection_segments(service, monkeypatch, tmp_path, connection_id):
    artifact = _artifact_path(service)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), connection_id, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, "unsafe_artifact_path")


def test_redefine_rejects_windows_dot_segment_disguise(service, monkeypatch, tmp_path):
    escaped = service.output_base / "prod" / "orders" / "Foo.class"
    escaped.parent.mkdir(parents=True)
    escaped.write_bytes(VALID_CLASS)
    artifact = service.output_base / CONNECTION_ID / ".. " / "Foo.class"
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), CONNECTION_ID, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, "unsafe_artifact_path")


@pytest.mark.parametrize(
    "content,reason_code",
    [
        (b"NOTACLASS", "invalid_class_artifact"),
        (b"\xca\xfe", "invalid_class_artifact"),
    ],
)
def test_redefine_rejects_bad_class_magic(service, monkeypatch, tmp_path, content, reason_code):
    artifact = _artifact_path(service, content)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), CONNECTION_ID, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, reason_code)


def test_redefine_rejects_class_directory(service, monkeypatch, tmp_path):
    artifact = service.output_base / CONNECTION_ID / TIMESTAMP / "Foo.class"
    artifact.mkdir(parents=True)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), CONNECTION_ID, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, "unsafe_artifact_path")


def test_redefine_rejects_oversized_class(service, monkeypatch, tmp_path):
    artifact = _artifact_path(service)
    with artifact.open("r+b") as stream:
        stream.truncate(MAX_ARTIFACT_SIZE + 1)
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), CONNECTION_ID, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, "artifact_too_large")


def test_redefine_rejects_symlink_or_junction_component(service, monkeypatch, tmp_path):
    external = tmp_path / "external" / "prod"
    external_artifact = external / "orders" / "orders-1" / TIMESTAMP / "Foo.class"
    external_artifact.parent.mkdir(parents=True)
    external_artifact.write_bytes(VALID_CLASS)
    link = service.output_base / "prod"
    _directory_link(link, external)
    artifact = link / "orders" / "orders-1" / TIMESTAMP / "Foo.class"
    connection = _connection()
    mocks = _forbid_execution_side_effects(monkeypatch, service, connection)

    result = service.execute_redefine(connection, artifact.as_posix(), CONNECTION_ID, 1)

    _assert_rejected_without_execution(result, mocks, tmp_path, "unsafe_artifact_path")


def test_upload_accepts_class_and_preserves_chinese_cluster_names(service):
    chinese_connection = "性能环境/订单/orders-1"

    result = service.upload_file(chinese_connection, VALID_CLASS, "Foo.class", 1)

    assert result["ok"] is True
    assert result["file_type"] == "class"
    assert result["sha256"] == VALID_SHA256
    assert result["file_name"] == "Foo.class"
    assert Path(result["file_path"]) == (
        service.output_base / chinese_connection / TIMESTAMP / "Foo.class"
    )
    assert Path(result["artifact_path"]).read_bytes() == VALID_CLASS


def test_upload_accepts_java_source(service):
    result = service.upload_file(CONNECTION_ID, b"class Foo {}", "订单.java", 1)

    assert result["ok"] is True
    assert result["file_type"] == "java"
    assert Path(result["file_path"]).name == "订单.java"


@pytest.mark.parametrize(
    "filename",
    [
        "",
        "../Foo.class",
        "..\\Foo.class",
        "sub/Foo.class",
        "sub\\Foo.class",
        "..Foo.class",
        "Foo\x00.class",
        "Foo\n.java",
        "C:Foo.class",
        "a" * 252 + ".class",
        "Foo.txt",
    ],
)
def test_upload_rejects_unsafe_filenames(service, filename):
    result = service.upload_file(CONNECTION_ID, VALID_CLASS, filename, 1)

    assert result["ok"] is False
    assert result["reason_code"] == "invalid_filename"
    assert not any(service.output_base.rglob("*.class"))


@pytest.mark.parametrize(
    "connection_id",
    [
        "../prod/orders/orders-1",
        "/prod/orders/orders-1",
        "prod/../orders/orders-1",
        "prod/.. /orders/orders-1",
        "prod/. /orders/orders-1",
        "prod/./orders/orders-1",
        "prod\\orders\\orders-1",
        "prod//orders/orders-1",
        "prod/orders/\x00orders-1",
        "C:/prod/orders/orders-1",
    ],
)
def test_upload_rejects_unsafe_connection_segments(service, connection_id):
    result = service.upload_file(connection_id, VALID_CLASS, "Foo.class", 1)

    assert result["ok"] is False
    assert result["reason_code"] == "unsafe_artifact_path"
    assert not any(service.output_base.rglob("*.class"))


def test_upload_rejects_bad_class_magic(service):
    result = service.upload_file(CONNECTION_ID, b"NOTACLASS", "Foo.class", 1)

    assert result["ok"] is False
    assert result["reason_code"] == "invalid_class_artifact"
    assert not any(service.output_base.rglob("*.class"))


def test_upload_rejects_oversized_content(service):
    content = VALID_CLASS + b"\x00" * (MAX_ARTIFACT_SIZE + 1 - len(VALID_CLASS))

    result = service.upload_file(CONNECTION_ID, content, "Foo.class", 1)

    assert result["ok"] is False
    assert result["reason_code"] == "artifact_too_large"
    assert not any(service.output_base.rglob("*.class"))


def test_upload_rejects_symlink_or_junction_target(service, tmp_path):
    artifact = service.output_base / CONNECTION_ID / TIMESTAMP / "Foo.class"
    artifact.parent.mkdir(parents=True)
    external = tmp_path / "external-target"
    external.mkdir()
    marker = external / "marker"
    marker.write_bytes(b"unchanged")
    _directory_link(artifact, external)

    result = service.upload_file(CONNECTION_ID, VALID_CLASS, "Foo.class", 1)

    assert result["ok"] is False
    assert result["reason_code"] == "unsafe_artifact_path"
    assert marker.read_bytes() == b"unchanged"


@pytest.fixture
def api_env(service, monkeypatch, conformant_database):
    from models.db import Database
    artifact = _artifact_path(service)
    params = {
        "class_file_path": artifact.as_posix(),
        "artifact_id": ARTIFACT_ID,
        "artifact_sha256": VALID_SHA256,
    }
    step = SimpleNamespace(
        action_id="action-hotfix-1",
        plan_step_id="hotfix.redefine",
        params=params,
        risk_level="high",
        requires_confirmation=True,
        display={"name": "hotfix_redefine"},
    )
    plan = SimpleNamespace(steps=[step])
    executor = SimpleNamespace(
        _events=Mock(return_value=[]),
        _latest_plan=Mock(return_value=(plan, None)),
        execute=Mock(return_value=object()),
    )
    store = SimpleNamespace(
        _db=Database.for_path(conformant_database),
        get_session=Mock(return_value={
            "scope": {
                "cluster_name": "prod",
                "namespace": "orders",
                "pod_name": "orders-1",
            },
        }),
    )
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(hotfix.hotfix_bp)
    monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=1, is_admin=True))
    monkeypatch.setattr(hotfix._hotfix_service, "output_base", service.output_base)
    prepare = Mock(wraps=hotfix._hotfix_service.prepare_class_artifact)
    monkeypatch.setattr(hotfix._hotfix_service, "prepare_class_artifact", prepare)
    monkeypatch.setattr(agent_api, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_api, "_task8_action_executor", lambda current_store: executor)
    monkeypatch.setattr(
        agent_api,
        "_agent_action_response",
        lambda event: (jsonify({"success": True, "run_id": "run-hotfix-1"}), 200),
    )
    return {
        "app": app,
        "client": app.test_client(),
        "executor": executor,
        "params": params,
        "prepare": prepare,
    }


def _api_payload(api_env):
    return {
        "connection_id": CONNECTION_ID,
        "class_file_path": api_env["params"]["class_file_path"],
        "session_id": "session-hotfix-1",
        "action_id": "action-hotfix-1",
        "confirmed": True,
    }


def test_redefine_api_accepts_bound_managed_artifact(api_env):
    response = api_env["client"].post("/api/hotfix/redefine", json=_api_payload(api_env))

    assert response.status_code == 200
    assert response.get_json()["run_id"] == "run-hotfix-1"
    api_env["prepare"].assert_called_once()
    api_env["executor"].execute.assert_called_once_with(
        "session-hotfix-1", "action-hotfix-1", confirmed=True, user_id=1,
    )


@pytest.mark.parametrize(
    "overrides,removed",
    [
        ({}, ("artifact_id", "artifact_sha256")),
        ({}, ("artifact_id",)),
        ({}, ("artifact_sha256",)),
        ({"artifact_id": ""}, ()),
        ({"artifact_id": "/tmp/Foo.class"}, ()),
        ({"artifact_id": "prod\\orders\\orders-1\\ts\\Foo.class"}, ()),
        ({"artifact_id": "../prod/orders/orders-1/ts/Foo.class"}, ()),
        ({"artifact_id": "prod/orders/orders-1/ts/Other.class"}, ()),
        ({"artifact_sha256": "0" * 64}, ()),
        ({"artifact_sha256": "not-a-sha256"}, ()),
    ],
)
def test_redefine_api_rejects_missing_or_mismatched_artifact_binding(
    api_env, overrides, removed,
):
    for key in removed:
        api_env["params"].pop(key)
    api_env["params"].update(overrides)

    response = api_env["client"].post("/api/hotfix/redefine", json=_api_payload(api_env))

    assert response.status_code == 409
    assert response.get_json()["reason_code"] == "hotfix_action_mismatch"
    api_env["executor"].execute.assert_not_called()
    if removed:
        api_env["prepare"].assert_not_called()


def test_redefine_api_rejects_unmanaged_plan_path_before_hash_or_execution(
    api_env, service, monkeypatch, tmp_path,
):
    outside = tmp_path / "outside.class"
    outside.write_bytes(VALID_CLASS)
    api_env["params"]["class_file_path"] = outside.as_posix()
    run = Mock(side_effect=AssertionError("subprocess must not run"))
    monkeypatch.setattr(subprocess, "run", run)

    response = api_env["client"].post("/api/hotfix/redefine", json=_api_payload(api_env))

    assert response.status_code == 409
    assert response.get_json()["reason_code"] == "hotfix_action_mismatch"
    assert str(tmp_path) not in response.get_data(as_text=True)
    api_env["prepare"].assert_called_once()
    api_env["executor"].execute.assert_not_called()
    run.assert_not_called()


def test_redefine_uploads_snapshot_even_if_source_is_replaced_during_transfer(
    service, monkeypatch,
):
    artifact = _artifact_path(service)
    connection = _connection()
    uploads = []

    def run(command, **kwargs):
        if command[1] == "cp" or "-i" in command:
            uploads.append(kwargs.get("input"))
        if command[1] == "exec" and "-i" not in command:
            artifact.write_bytes(TAMPERED_CLASS)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    connection.http_client.exec_once.return_value = {
        "state": "SUCCEEDED",
        "message": "redefine succeeded",
        "body": {"results": [{"statusCode": 0}]},
    }
    monkeypatch.setattr(subprocess, "run", run)

    result = _execute_bound_redefine(service, connection, artifact)

    assert result["ok"] is True
    assert result["sha256"] == VALID_SHA256
    assert uploads == [VALID_CLASS]
    assert artifact.read_bytes() == TAMPERED_CLASS
    connection.http_client.exec_once.assert_called_once()


def test_snapshot_rejects_reparse_component_swapped_after_validation(
    service, monkeypatch, tmp_path,
):
    artifact = _artifact_path(service)
    managed_component = service.output_base / "prod"
    backup_component = service.output_base / "prod-validation-backup"
    external = tmp_path / "external"
    external_artifact = external / "orders" / "orders-1" / TIMESTAMP / "Foo.class"
    external_artifact.parent.mkdir(parents=True)
    external_artifact.write_bytes(TAMPERED_CLASS)
    original_validate = service._validate_no_reparse_components
    swapped = False

    def validate_then_swap(root, relative):
        nonlocal swapped
        safe = original_validate(root, relative)
        if safe and not swapped:
            managed_component.rename(backup_component)
            _directory_link(managed_component, external)
            swapped = True
        return safe

    monkeypatch.setattr(service, "_validate_no_reparse_components", validate_then_swap)
    try:
        snapshot, reason_code = service._snapshot_class_artifact(artifact)
    finally:
        if swapped:
            if os.name == "nt":
                managed_component.rmdir()
            else:
                managed_component.unlink()
            backup_component.rename(managed_component)

    assert snapshot is None
    assert reason_code == "unsafe_artifact_path"


def test_redefine_api_consumes_bound_snapshot_after_source_replacement(
    api_env, service, monkeypatch,
):
    artifact = Path(api_env["params"]["class_file_path"])
    connection = _connection()
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    connection.http_client.exec_once.return_value = {
        "state": "SUCCEEDED",
        "message": "redefine succeeded",
        "body": {"results": [{"statusCode": 0}]},
    }
    monkeypatch.setattr(subprocess, "run", run)
    consumed = []
    uploads = []

    def record_run(command, **kwargs):
        if "-i" in command:
            uploads.append(kwargs.get("input"))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    run.side_effect = record_run

    def replace_then_consume(*args, **kwargs):
        artifact.write_bytes(TAMPERED_CLASS)
        result = service.execute_redefine(
            connection, artifact.as_posix(), CONNECTION_ID, 1,
        )
        consumed.append(result)
        return object()

    api_env["executor"].execute.side_effect = replace_then_consume

    response = api_env["client"].post("/api/hotfix/redefine", json=_api_payload(api_env))

    assert response.status_code == 200
    assert consumed[0]["ok"] is True
    assert consumed[0]["sha256"] == VALID_SHA256
    assert uploads == [VALID_CLASS]
    assert artifact.read_bytes() == TAMPERED_CLASS
    api_env["prepare"].assert_called_once()
    connection.http_client.exec_once.assert_called_once()
