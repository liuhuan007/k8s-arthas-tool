#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-07 / TC-08~12：失败分类码纯映射测试。

验证 8 个 ``failure_code`` 语义标签全部由 ``MappedError.code`` 映射产出，
``retryable`` 归一正确，且 ``MappedError.detail``（原始 kubectl 文本）
**绝不**进入任何返回值。
"""
from __future__ import annotations

import pytest

from backend.cli.error_mapper import ErrorCode, ErrorMapper, MappedError
from services.batch_contracts import FAILURE_CODES
from services.batch_failure import (
    UNSUPPORTED_MESSAGE, cancelled, classify, classify_kubectl,
    connection_lost, credential_invalid, forbidden, target_not_found,
    timeout, unknown, unsupported,
)
from services.batch_redaction import scan_never_leak

# 原始 kubectl / provider 错误文本（故意含敏感信息，用于验证绝不透传）
RAW_DETAIL = "Error from server: pods \"java-0\" not found --token=abcdef123456 10.1.2.3"


@pytest.mark.parametrize("stderr,rc,expected_code,expected_retryable", [
    ("pods \"java-0\" not found", 1, "target_not_found", False),
    ("namespaces \"foo\" not found", 1, "target_not_found", False),
    ("Error from server (Forbidden): pods is forbidden", 1, "forbidden", False),
    ("Unable to connect to the server: dial tcp", 1, "connection_lost", True),
    ("Error from server: connection refused", 1, "connection_lost", True),
    ("kubectl 超时 (60s)", -1, "timeout", True),
])
def test_classify_kubectl_maps_all_8_semantics(stderr, rc, expected_code,
                                               expected_retryable):
    failure = classify_kubectl(stderr, rc, stderr if rc == -1 else "")
    assert failure.failure_code == expected_code
    assert failure.failure_code in FAILURE_CODES
    assert failure.retryable is expected_retryable
    assert RAW_DETAIL.split("--")[0].strip() not in failure.failure_message
    assert scan_never_leak(failure.failure_message) == []
    assert failure.suggestion


def test_all_8_failure_codes_are_reachable_and_never_leak():
    failures = [
        target_not_found(RAW_DETAIL),
        forbidden(RAW_DETAIL),
        connection_lost(RAW_DETAIL),
        timeout(RAW_DETAIL),
        credential_invalid(RAW_DETAIL),
        cancelled(),
        unsupported(),
        unknown(RAW_DETAIL),
    ]
    assert {item.failure_code for item in failures} == set(FAILURE_CODES)
    for failure in failures:
        assert "abcdef123456" not in failure.failure_message
        assert "10.1.2.3" not in failure.failure_message
        assert scan_never_leak(failure.failure_message) == []
        assert failure.failure_code in FAILURE_CODES


def test_mapped_error_detail_is_never_exposed():
    mapped = ErrorMapper.map_kubectl_error(RAW_DETAIL, 1)
    assert mapped.detail == RAW_DETAIL  # 输入确实含敏感文本
    failure = classify(mapped)
    payload = failure.as_dict()
    assert "detail" not in payload
    assert RAW_DETAIL not in str(payload)
    assert "abcdef123456" not in str(payload)
    assert scan_never_leak(str(payload)) == []


def test_unsupported_is_explicit_and_never_silent():
    failure = unsupported()
    assert failure.failure_code == "unsupported"
    assert failure.retryable is False
    assert UNSUPPORTED_MESSAGE in failure.failure_message
    assert "筛选条件" in failure.failure_message
    assert "SSH" not in failure.failure_message  # 不引入 node 直连通道


def test_forced_non_retryable_overrides_mapped_retryable():
    # E0003 本身 retryable=False；这里再用一个 retryable=True 的 MappedError
    # 验证 forbidden/target_not_found/unsupported/cancelled/credential_invalid
    # 一律强制 false，不受 MappedError.retryable 影响。
    mapped = MappedError(
        code=ErrorCode.PERMISSION_DENIED, message="m", detail=RAW_DETAIL,
        suggestion="s", retryable=True,
    )
    assert classify(mapped).retryable is False
    for factory in (cancelled, credential_invalid, unsupported,
                    target_not_found, forbidden):
        assert factory().retryable is False


def test_retryable_codes_keep_mapped_semantics():
    assert connection_lost().retryable is True
    assert timeout().retryable is True
    assert unknown().retryable is False


def test_classify_uses_only_pure_mapping_no_new_code_system():
    """断言不存在第三套错误码常量类。"""
    import pathlib
    import services.batch_failure as module
    source = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    assert "class ErrorCode" not in source
    assert "class FailureCode" not in source
    assert "_CODE_TO_FAILURE" in source
    assert "ErrorMapper" in source
