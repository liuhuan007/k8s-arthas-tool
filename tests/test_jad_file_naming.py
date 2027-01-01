"""Behavioral contract for actual JAD artifact names and revision isolation."""
import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.hotfix_service import HotfixService


CONNECTION = "qa/orders/pod-a"


def _jad_response(source):
    return {"state": "SUCCEEDED", "body": {"results": [
        {"type": "status", "statusCode": 0}, {"source": source},
    ]}}


@pytest.mark.parametrize("class_name,filename", [
    ("com.seeyon.boot.starter.cache.JacksonRedisSerializer", "JacksonRedisSerializer.java"),
    ("com.example.UserService", "UserService.java"),
    ("org.apache.commons.lang3.StringUtils", "StringUtils.java"),
    ("SimpleClass", "SimpleClass.java"),
])
def test_jad_uses_actual_simple_class_name_and_utf8_bytes(tmp_path, class_name, filename):
    service = HotfixService(str(tmp_path))
    conn = Mock()
    source = "// 中文注释\nclass " + filename.removesuffix(".java") + " {}"
    conn.http_client.exec_once.return_value = _jad_response(source)

    result = service.execute_jad(conn, class_name, CONNECTION, 1)

    assert result["ok"], result
    artifact = Path(result["artifact_path"])
    assert artifact.name == filename and artifact.name != "jad.java"
    assert artifact.is_relative_to(tmp_path / CONNECTION)
    assert artifact.read_bytes() == source.encode("utf-8")
    assert result["sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert result["class_name"] == class_name and result["source_code"] == source
    conn.http_client.exec_once.assert_called_once_with("jad --source-only " + class_name)


def test_same_simple_name_does_not_overwrite_other_revision(tmp_path):
    service = HotfixService(str(tmp_path))
    conn = Mock()
    conn.http_client.exec_once.side_effect = [
        _jad_response("package one; class Demo {}"),
        _jad_response("package two; class Demo {}"),
    ]

    first = service.execute_jad(conn, "one.Demo", CONNECTION, 1)
    second = service.execute_jad(conn, "two.Demo", CONNECTION, 1)

    assert first["ok"] and second["ok"]
    a, b = Path(first["artifact_path"]), Path(second["artifact_path"])
    assert a.name == b.name == "Demo.java" and a != b
    assert a.read_text(encoding="utf-8") == "package one; class Demo {}"
    assert b.read_text(encoding="utf-8") == "package two; class Demo {}"
    assert not list(tmp_path.rglob("jad.java"))


@pytest.mark.parametrize("class_name", ["qa.*", "qa.Demo;version", "../Demo"])
def test_invalid_class_does_not_send_jad_or_create_artifact(tmp_path, class_name):
    service = HotfixService(str(tmp_path))
    conn = Mock()

    result = service.execute_jad(conn, class_name, CONNECTION, 1)

    assert not result["ok"] and not list(tmp_path.rglob("*.java"))
    conn.http_client.exec_once.assert_not_called()
