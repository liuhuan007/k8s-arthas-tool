#!/usr/bin/env python3
"""Secure file-backed storage for task execution logs."""

import json
import os
import re
import tempfile
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Iterable, Optional


DEFAULT_RUN_LOG_ROOT = Path('data/task-logs')
MAX_STREAM_PREVIEW_BYTES = 2000
MAX_LOG_PREVIEW_BYTES = 4096
MAX_LOG_TEXT_BYTES = 2 * 1024 * 1024
MAX_RESULT_JSON_BYTES = 16 * 1024
_MAX_ARTIFACT_REFS = 50
_MAX_ARTIFACT_FIELD_BYTES = 512
_RUN_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_WRITE_LOCK = threading.RLock()
_ARTIFACT_FIELDS = (
    'id', 'name', 'relative_path', 'local_path', 'content_type', 'file_size',
    'size', 'sha256', 'type', 'kind',
)


def _bounded_text(value: Any, max_bytes: int) -> tuple[str, bool]:
    text = '' if value is None else str(value)
    encoded = text.encode('utf-8')
    if len(encoded) <= max_bytes:
        return text, False
    preview = encoded[:max_bytes].decode('utf-8', errors='ignore')
    return preview, True


def _json_size(value: Dict[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def _artifact_refs(artifacts: Optional[Iterable[Dict[str, Any]]]) -> list[Dict[str, Any]]:
    refs = []
    for artifact in artifacts or []:
        if not isinstance(artifact, dict):
            continue
        ref = {}
        for field in _ARTIFACT_FIELDS:
            value = artifact.get(field)
            if value is None or value == '':
                continue
            if isinstance(value, str):
                value = _bounded_text(value, _MAX_ARTIFACT_FIELD_BYTES)[0]
            ref[field] = value
        if ref:
            refs.append(ref)
        if len(refs) >= _MAX_ARTIFACT_REFS:
            break
    return refs


class RunLogStore:
    """Atomically stores one contained ``execution.log`` per run."""

    def __init__(self, root: os.PathLike[str] | str = DEFAULT_RUN_LOG_ROOT):
        self.root = Path(root)

    @staticmethod
    def validate_run_id(run_id: Any) -> str:
        value = str(run_id or '')
        if value in {'.', '..'} or not _RUN_ID_PATTERN.fullmatch(value):
            raise ValueError('invalid run_id')
        return value

    def _resolved_root(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root.resolve(strict=True)

    @staticmethod
    def _require_contained(path: Path, root: Path, label: str) -> Path:
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f'{label} escape rejected') from exc
        return path

    def _run_directory(self, run_id: Any) -> tuple[str, Path, Path]:
        safe_run_id = self.validate_run_id(run_id)
        root = self._resolved_root()
        run_dir = (self.root / safe_run_id).resolve(strict=False)
        self._require_contained(run_dir, root, 'run_id')
        run_dir.mkdir(parents=False, exist_ok=True)
        run_dir = run_dir.resolve(strict=True)
        self._require_contained(run_dir, root, 'run_id')
        if not run_dir.is_dir():
            raise ValueError('run_id path is not a directory')
        return safe_run_id, root, run_dir

    def resolve_log_path(self, log_path: Any) -> Path:
        raw = str(log_path or '').replace('\\', '/')
        posix_path = PurePosixPath(raw)
        windows_path = PureWindowsPath(raw)
        if not raw or posix_path.is_absolute() or windows_path.is_absolute():
            raise ValueError('invalid log_path')
        parts = posix_path.parts
        if len(parts) != 2 or parts[1] != 'execution.log' or any(part in {'.', '..'} for part in parts):
            raise ValueError('invalid log_path')
        run_id = self.validate_run_id(parts[0])
        root = self._resolved_root()
        candidate = (self.root / run_id / 'execution.log').resolve(strict=False)
        return self._require_contained(candidate, root, 'log_path')

    @staticmethod
    def _format_entry(run_id: str, command: Any, stdout: Any, stderr: Any) -> str:
        return (
            f'run_id: {run_id}\n'
            f'[command]\n{str(command or "")}\n'
            f'[stdout]\n{str(stdout or "")}\n'
            f'[stderr]\n{str(stderr or "")}\n'
        )

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', newline='\n',
                prefix='.execution.', suffix='.tmp', dir=path.parent, delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    def write_execution_log(
        self,
        run_id: Any,
        *,
        command: Any = '',
        stdout: Any = '',
        stderr: Any = '',
        append: bool = False,
    ) -> str:
        with _WRITE_LOCK:
            safe_run_id, _, run_dir = self._run_directory(run_id)
            log_path = (run_dir / 'execution.log').resolve(strict=False)
            root = self._resolved_root()
            self._require_contained(log_path, root, 'log_path')
            entry = self._format_entry(safe_run_id, command, stdout, stderr)
            if append and log_path.exists():
                entry = log_path.read_text(encoding='utf-8', errors='replace') + '\n' + entry
            self._atomic_write(log_path, entry)
        return f'{safe_run_id}/execution.log'

    def read_preview(self, log_path: Any, max_bytes: int = MAX_LOG_PREVIEW_BYTES) -> Dict[str, Any]:
        if max_bytes <= 0:
            raise ValueError('max_bytes must be positive')
        resolved = self.resolve_log_path(log_path)
        if not resolved.is_file():
            raise FileNotFoundError(str(resolved))
        with resolved.open('rb') as handle:
            data = handle.read(max_bytes + 1)
        truncated = len(data) > max_bytes
        preview = data[:max_bytes].decode('utf-8', errors='replace')
        return {'text': preview, 'truncated': truncated, 'max_bytes': max_bytes}

    def read_text(self, log_path: Any, max_bytes: int = MAX_LOG_TEXT_BYTES) -> str:
        resolved = self.resolve_log_path(log_path)
        if not resolved.is_file():
            raise FileNotFoundError(str(resolved))
        with resolved.open('rb') as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('execution log exceeds text read limit')
        return data.decode('utf-8', errors='replace')


def build_result_payload(
    store: RunLogStore,
    run_id: Any,
    *,
    status: Any = '',
    command: Any = '',
    stdout: Any = '',
    stderr: Any = '',
    exit_code: Any = None,
    artifacts: Optional[Iterable[Dict[str, Any]]] = None,
    message: Any = '',
    append_log: bool = False,
    include_output_preview: bool = True,
) -> Dict[str, Any]:
    log_path = store.write_execution_log(
        run_id,
        command=command,
        stdout=stdout,
        stderr=stderr,
        append=append_log,
    )
    stdout_preview, stdout_truncated = _bounded_text(stdout, MAX_STREAM_PREVIEW_BYTES)
    stderr_preview, stderr_truncated = _bounded_text(stderr, MAX_STREAM_PREVIEW_BYTES)
    message_preview, message_truncated = _bounded_text(message, MAX_STREAM_PREVIEW_BYTES)
    if not include_output_preview:
        payload = {
            'status': str(status or ''),
            'message': message_preview,
            'exit_code': exit_code,
            'artifact_refs': _artifact_refs(artifacts),
            'log_ref': {'path': log_path},
        }
        if _json_size(payload) > MAX_RESULT_JSON_BYTES:
            raise ValueError('result_json summary exceeds size limit')
        return payload
    log_preview = store.read_preview(log_path, MAX_LOG_PREVIEW_BYTES)
    summary = {
        'status': str(status or ''),
        'stdout': stdout_preview,
        'stdout_truncated': stdout_truncated,
        'stderr': stderr_preview,
        'stderr_truncated': stderr_truncated,
    }
    if message_preview:
        summary['message'] = message_preview
        summary['message_truncated'] = message_truncated
    payload = {
        'summary': summary,
        'exit_code': exit_code,
        'artifact_refs': _artifact_refs(artifacts),
        'log_ref': {
            'path': log_path,
            'preview': log_preview['text'],
            'preview_truncated': log_preview['truncated'],
        },
    }
    while payload['artifact_refs'] and _json_size(payload) > MAX_RESULT_JSON_BYTES:
        payload['artifact_refs'].pop()
    if _json_size(payload) > MAX_RESULT_JSON_BYTES:
        payload['log_ref']['preview'] = _bounded_text(
            payload['log_ref']['preview'], MAX_STREAM_PREVIEW_BYTES,
        )[0]
        payload['log_ref']['preview_truncated'] = True
    if _json_size(payload) > MAX_RESULT_JSON_BYTES:
        raise ValueError('result_json summary exceeds size limit')
    return payload
