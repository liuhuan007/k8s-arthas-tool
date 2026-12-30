# -*- coding: utf-8 -*-
"""工具分发网关。

统一封装单 Pod 分发的「检查 → 分发 → 校验 → 记录」闭环，并提供：
- ``inspect``：仅核对目标 Pod 上是否已存在与 artifact 匹配的分发记录；
- ``ensure``：根据策略 ``manual`` / ``auto_on_missing`` / ``auto_repair`` 决定是否执行
  kubectl cp，并按目标和安装路径串行发布制品；
- ``expand_targets``：将 ``namespace`` / ``selector`` / ``pods`` 三类目标描述展开为显式
  Pod 列表，支撑 Namespace 整批与标签跨 Pod 批量分发；
- ``distribute``：编排多工具 × 多目标的分发，返回统一结果结构。

设计依据：docs/specs/04-task-center.md（F10 ToolDistributionGateway）。

本模块刻意不依赖 ``api.task_center``，避免循环导入；底层仅依赖 ``models.db``、
``services.authorization_service``、``services.audit_service`` 与 ``backend``。
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from models.db import db
from services.authorization_service import AuthorizationService
from services.audit_service import AuditService


_DEFAULT_INSTALL_PATH = '/tmp/arthas/arthas-boot.jar'
_ALLOWED_TARGET_TYPES = {'namespace', 'selector', 'pods'}
_POD_DISTRIBUTION_STRATEGY = {'manual', 'auto_on_missing', 'auto_repair'}
_ARCH_ALIASES = {'x86_64': 'x86_64', 'amd64': 'x86_64', 'aarch64': 'aarch64', 'arm64': 'aarch64'}
_PLATFORM_SYSTEMS = {
    'linux', 'linux-x64', 'linux-arm64', 'linux-musl', 'linux-arm64-musl',
}


def _json_loads(text: Any, default: Any = None) -> Any:
    if text is None:
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except Exception:
        return default


def _safe_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except Exception:
        return None


class ToolDistributionGateway:
    """进程内工具分发网关（单例使用，进程内锁保证单 worker 幂等）。"""

    def __init__(self) -> None:
        self._locks: Dict[str, threading.Lock] = {}
        self._lock_guard = threading.Lock()

    # ── 幂等锁 ────────────────────────────────────────────────────────────────
    def _lock_for(self, key: str) -> threading.Lock:
        with self._lock_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    # ── 集群配置 ──────────────────────────────────────────────────────────────
    def _cluster_config(self, cluster_name: str) -> Dict[str, str]:
        from backend.app_context import load_clusters

        clusters = load_clusters()
        cluster = next((c for c in clusters if c.get('name') == cluster_name), None)
        if not cluster:
            raise ValueError('集群不存在')
        return cluster

    def _runner(self, cluster_name: str):
        from backend import KubectlExecutor

        cluster = self._cluster_config(cluster_name)
        return KubectlExecutor(
            kubeconfig=cluster.get('kubeconfig', ''),
            context=cluster.get('context', ''),
        )

    # ── 低层工具函数（自包含，避免循环导入） ───────────────────────────────────
    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _validate_install_path(value: Any) -> str:
        path = (value or '').strip() or _DEFAULT_INSTALL_PATH
        if not path.startswith('/'):
            raise ValueError('安装路径必须是 Pod 内绝对路径')
        if '..' in Path(path).parts or '\n' in path or '\r' in path or '\x00' in path:
            raise ValueError('安装路径包含非法字符')
        blocked = (
            '/etc', '/bin', '/sbin', '/usr/bin', '/usr/sbin', '/root', '/home',
            '/proc', '/sys', '/dev', '/var', '/boot', '/lib', '/lib64',
        )
        if path in blocked or any(path.startswith(prefix + '/') for prefix in blocked):
            raise ValueError('安装路径不能位于系统敏感目录')
        return path

    @staticmethod
    def _safe_pod_path(path: str) -> str:
        return shlex.quote(ToolDistributionGateway._validate_install_path(path))

    @staticmethod
    def _artifact_rows(tool_row: Dict[str, Any]) -> List[Dict[str, Any]]:
        artifacts = tool_row.get('artifacts') or _json_loads(tool_row.get('artifacts_json'), [])
        return [artifact for artifact in artifacts if isinstance(artifact, dict)] if isinstance(artifacts, list) else []

    @staticmethod
    def _artifact_at_position(tool_row: Dict[str, Any], idx: int) -> Optional[Dict[str, Any]]:
        """Resolve an artifact by its position in the stored array.

        The index is a persisted immutable reference, so the raw positions must be
        preserved: filtering out non-dict entries would shift it onto another file.
        """
        artifacts = tool_row.get('artifacts') or _json_loads(tool_row.get('artifacts_json'), [])
        if not isinstance(artifacts, list) or not 0 <= idx < len(artifacts):
            return None
        artifact = artifacts[idx]
        return artifact if isinstance(artifact, dict) else None

    def resolve_artifact(
        self,
        tool_row: Dict[str, Any],
        artifact_id: Optional[Any] = None,
        artifact_system: str = '',
        detected_system: str = '',
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Path], str]:
        """解析要分发的本地文件与 sha256。

        ``artifact_id`` 与显式 ``artifact_system`` 是调用方的明确选择。未显式选择时，
        只接受与实测系统完全匹配的制品或 ``universal``/无系统标记的中性制品；探测未知
        时绝不按文件顺序猜测架构/libc，也不会从 glibc 回退到其他 libc 制品。无 artifacts
        的历史记录仍兼容原有 ``file_path``。
        """
        artifacts = self._artifact_rows(tool_row)

        if artifact_id is not None:
            # 兼容两种不可变 artifact 引用：数组下标（artifacts_json 顺序）或字符串 id。
            idx = _safe_int(artifact_id)
            if idx is not None:
                a = self._artifact_at_position(tool_row, idx)
                if a is not None and a.get('file_path'):
                    p = Path(a['file_path'])
                    if p.exists():
                        return a, p, self._sha256_file(p)
            target_id = str(artifact_id)
            for a in artifacts:
                if str(a.get('id')) == target_id and a.get('file_path'):
                    p = Path(a['file_path'])
                    if p.exists():
                        return a, p, self._sha256_file(p)
            return None, None, ''

        requested = (artifact_system or '').strip().lower()
        detected = (detected_system or '').strip().lower()
        if requested:
            preferred = [requested]
        elif detected in _PLATFORM_SYSTEMS:
            preferred = [detected, 'universal']
        else:
            # 未知环境只能选择架构/libc 无关的制品，不能默认 linux-x64/glibc。
            preferred = ['universal', '']
        for system in preferred:
            for a in artifacts:
                if (a.get('system') or '').strip().lower() == system and a.get('file_path'):
                    p = Path(a['file_path'])
                    if p.exists():
                        return a, p, self._sha256_file(p)
        if requested or artifacts:
            return None, None, ''

        fp = tool_row.get('file_path') or ''
        p = Path(fp) if fp else None
        if p and p.exists():
            return None, p, self._sha256_file(p)
        return None, None, ''

    # ── Pod 环境探测与文件校验（复用逻辑） ─────────────────────────────────────
    def probe_pod_env(
        self,
        runner: Any,
        namespace: str,
        pod: str,
        container: str,
    ) -> Dict[str, Any]:
        """单次 exec 探测目标 Pod 架构、libc 类型与 /tmp 可用空间（KB）。

        ``status`` 为 ``ok`` / ``unknown`` / ``failed``，``reason`` 给出稳定的诊断码。
        只有 ldd 输出明确包含 GNU libc/glibc 或 musl 证据时才识别 libc；命令失败、空输出、
        静态程序、无 ldd、矛盾输出或未知架构均不会产生可自动选品的 ``detected_system``。
        """
        cmd = (
            'uname -m 2>/dev/null || true; '
            'echo "---"; '
            '(ldd --version 2>&1 | head -n 1) || true; '
            'echo "---"; '
            'df -Pk /tmp 2>/dev/null | tail -n 1 || true'
        )
        info: Dict[str, Any] = {
            'arch': '', 'libc': 'unknown', 'detected_system': '',
            'tmp_avail_kb': None, 'status': 'failed', 'reason': 'probe_exec_failed',
        }
        try:
            rc, out, _ = runner.exec_pod(namespace, pod, container, cmd, timeout=15)
        except Exception:
            info['reason'] = 'probe_exception'
            return info
        if rc != 0:
            return info
        if not isinstance(out, str) or not out.strip():
            info['reason'] = 'probe_empty_output'
            return info

        sections = out.split('---')
        if len(sections) < 3:
            info['reason'] = 'invalid_probe_output'
            return info
        arch_line = sections[0].strip().lower()
        libc_text = sections[1].strip().lower()
        df_text = sections[2].strip()
        info['arch'] = _ARCH_ALIASES.get(arch_line, arch_line)

        libc_error = bool(re.search(
            r'\bnot found\b|\bno such file\b|\bunrecognized option\b|\bfailed\b', libc_text,
        ))
        has_glibc = not libc_error and bool(re.search(
            r'\bglibc\b|\bgnu\s+libc\b|\bgnu\s+c\s+library\b', libc_text,
        )) and bool(re.search(r'\b\d+\.\d+(?:\.\d+)?\b', libc_text))
        has_musl = not libc_error and bool(re.search(
            r'(?:^|\()\s*musl\s+libc\b', libc_text, re.MULTILINE,
        ))
        if has_glibc and has_musl:
            info['status'] = 'unknown'
            info['reason'] = 'libc_conflict'
        elif has_glibc:
            info['libc'] = 'glibc'
        elif has_musl:
            info['libc'] = 'musl'
        else:
            info['status'] = 'unknown'
            info['reason'] = 'libc_unrecognized'

        # POSIX df 在设备名很长时可能换行，从末行向前查找包含挂载点的完整记录。
        for line in reversed(df_text.splitlines()):
            parts = line.split()
            if len(parts) >= 4 and parts[3].isdigit():
                info['tmp_avail_kb'] = int(parts[3])
                break

        arch = _ARCH_ALIASES.get(arch_line)
        if arch is None:
            info['status'] = 'unknown'
            if arch_line and not any(char.isspace() for char in arch_line):
                info['reason'] = 'arch_unsupported'
            else:
                info['reason'] = 'arch_unrecognized' if arch_line else 'arch_missing'
        elif info['libc'] == 'unknown':
            # 保留具体的 libc 诊断原因，不用未知架构覆盖它。
            pass
        else:
            if arch == 'aarch64':
                info['detected_system'] = 'linux-arm64-musl' if info['libc'] == 'musl' else 'linux-arm64'
            else:
                info['detected_system'] = 'linux-musl' if info['libc'] == 'musl' else 'linux-x64'
            info['status'] = 'ok'
            info['reason'] = ''
        return info

    def _verify_pod_file(
        self,
        runner: Any,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
    ) -> Tuple[int, str, str, str, str, str]:
        """统一校验 Pod 内目标文件存在性、大小与 sha256。"""
        safe = self._safe_pod_path(install_path)
        rc, out, err = runner.exec_pod(
            namespace, pod, container,
            f'test -f {safe} || exit 1; ls -lh {safe} && sha256sum {safe} || exit 3',
            timeout=20,
        )
        pod_sha256, pod_file_size, pod_check_status = self._parse_pod_check(out, rc)
        return rc, out, err, pod_sha256, pod_file_size, pod_check_status

    # ── inspect：仅核对，不执行 ───────────────────────────────────────────────
    def inspect(
        self,
        package_id: int,
        artifact_id: Optional[Any],
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        local_sha256: str = '',
        verify_live: bool = False,
    ) -> Dict[str, Any]:
        row = db.fetch_one(
            '''
            SELECT *
            FROM tool_package_distributions
            WHERE package_id = ?
              AND COALESCE(artifact_id, -1) = COALESCE(?, -1)
              AND target_cluster = ?
              AND target_namespace = ?
              AND target_pod = ?
              AND COALESCE(target_container, '') = ?
              AND install_path = ?
              AND status = 'success'
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            ''',
            (
                package_id,
                _safe_int(artifact_id) if artifact_id is not None else None,
                cluster,
                namespace,
                pod,
                container,
                install_path,
            ),
        )
        if verify_live:
            try:
                runner = self._runner(cluster)
                rc, _, _, live_sha, live_size, live_status = self._verify_pod_file(
                    runner, namespace, pod, container, install_path,
                )
                if rc in (1, 2):
                    return {'status': 'missing', 'distribution_id': row['id'] if row else None}
                if rc != 0 or not live_sha:
                    return {'status': 'verification_failed', 'distribution_id': row['id'] if row else None}
                if local_sha256 and live_sha and live_sha != local_sha256:
                    return {
                        'status': 'version_mismatch',
                        'distribution_id': row['id'] if row else None,
                        'pod_sha256': live_sha,
                        'pod_file_size': live_size,
                        'pod_check_status': live_status,
                    }
                if local_sha256 and live_sha == local_sha256:
                    return {
                        'status': 'distributed',
                        'match': True,
                        'distribution_id': row['id'] if row else None,
                        'pod_sha256': live_sha,
                        'pod_file_size': live_size,
                        'pod_check_status': live_status,
                    }
            except Exception as exc:
                log_warning('Pod 实时校验失败: %s', exc)
                return {'status': 'verification_failed', 'distribution_id': row['id'] if row else None}
        if not row:
            return {'status': 'missing', 'distribution_id': None}
        if (
            local_sha256
            and row.get('local_sha256')
            and row.get('pod_sha256')
            and row['local_sha256'] == local_sha256 == row['pod_sha256']
        ):
            return {
                'status': 'distributed',
                'match': True,
                'distribution_id': row['id'],
                'pod_sha256': row.get('pod_sha256'),
                'pod_file_size': row.get('pod_file_size'),
                'pod_check_status': row.get('pod_check_status'),
            }
        return {
            'status': 'version_mismatch',
            'distribution_id': row['id'],
            'pod_sha256': row.get('pod_sha256'),
            'pod_file_size': row.get('pod_file_size'),
            'pod_check_status': row.get('pod_check_status'),
        }

    # ── ensure：幂等分发单 Pod ────────────────────────────────────────────────
    def ensure_single(
        self,
        *,
        tool_row: Dict[str, Any],
        cluster: str,
        namespace: str,
        pod: str,
        container: str = '',
        install_path: Optional[str] = None,
        artifact_id: Optional[Any] = None,
        artifact_system: str = '',
        strategy: str = 'auto_on_missing',
        actor: Any = None,
    ) -> Dict[str, Any]:
        package_id = int(tool_row.get('id') or 0)
        package_name = tool_row.get('name', '') or f'tool-{package_id}'
        try:
            install_path = self._validate_install_path(
                install_path or tool_row.get('install_path') or _DEFAULT_INSTALL_PATH
            )
        except ValueError as exc:
            return self._result(
                package_id, cluster, namespace, pod, container, install_path or '',
                'failed', str(exc), '', '', '', '', None, 0,
                artifact_id=artifact_id, package_name=package_name,
            )
        if tool_row.get('tool_type') == 'arthas' and not install_path.endswith('.jar'):
            return self._result(
                package_id, cluster, namespace, pod, container, install_path,
                'failed', 'Arthas 工具必须分发为 .jar 文件', '', '', '', '', None, 0,
                artifact_id=artifact_id, package_name=package_name,
            )

        if actor is not None:
            err, _code = AuthorizationService.require_namespace_access(actor, cluster, namespace)
            if err:
                return self._result(
                    package_id, cluster, namespace, pod, container, install_path,
                    'failed', err.get('error') or 'namespace access denied',
                    artifact_id=artifact_id, package_name=package_name,
                )
        requested_system = (artifact_system or '').strip().lower()
        detected_system = ''
        pod_env: Dict[str, Any] = {}
        # An immutable artifact selection fixes the file, not the destination's platform.
        if artifact_id is not None or requested_system != 'universal':
            try:
                pod_env = self.probe_pod_env(self._runner(cluster), namespace, pod, container)
                detected_system = pod_env.get('detected_system', '')
            except Exception:
                pod_env = {
                    'status': 'failed', 'reason': 'probe_exception',
                    'detected_system': '', 'tmp_avail_kb': None,
                }

        artifact, local_path, local_sha256 = self.resolve_artifact(
            tool_row, artifact_id, requested_system, detected_system=detected_system,
        )
        artifacts = self._artifact_rows(tool_row)
        has_platform_artifacts = any(
            (a.get('system') or '').strip().lower() in _PLATFORM_SYSTEMS for a in artifacts
        )
        selected_system = (artifact.get('system') or '').strip().lower() if artifact else ''
        if selected_system in _PLATFORM_SYSTEMS:
            if pod_env.get('status') != 'ok':
                return self._probe_failure_result(
                    package_id, package_name, cluster, namespace, pod, container, install_path,
                    pod_env, artifact_id,
                )
            if selected_system != detected_system:
                return self._result(
                    package_id, cluster, namespace, pod, container, install_path,
                    'failed',
                    f"制品系统 {selected_system} 与目标 Pod 实测系统 {detected_system} 不匹配，请显式选择兼容制品",
                    '', '', '', 'artifact_system_mismatch', None, 0,
                    artifact_id=artifact_id, package_name=package_name,
                    probe_status=pod_env.get('status', ''),
                    probe_reason=pod_env.get('reason', ''),
                )
        if not local_path and artifact_id is None and has_platform_artifacts:
            if pod_env.get('status') != 'ok':
                return self._probe_failure_result(
                    package_id, package_name, cluster, namespace, pod, container, install_path,
                    pod_env, artifact_id,
                )
            return self._result(
                package_id, cluster, namespace, pod, container, install_path,
                'failed',
                f"没有兼容目标 Pod 实测系统 {detected_system} 的本地工具制品，请显式选择",
                '', '', '', 'artifact_unavailable', None, 0,
                artifact_id=artifact_id, package_name=package_name,
                probe_status=pod_env.get('status', ''),
                probe_reason=pod_env.get('reason', ''),
            )
        if not local_path or not local_path.exists():
            return self._result(
                package_id, cluster, namespace, pod, container, install_path,
                'failed', f"工具文件不存在: {tool_row.get('file_path') or ''}",
                '', '', '', '', None, 0,
                artifact_id=artifact_id, package_name=package_name,
            )

        expected = str((artifact or tool_row).get('sha256') or '').strip().lower()
        if (expected and expected != local_sha256) or local_path.stat().st_size == 0:
            return self._fail_and_record(
                package_id, package_name, cluster, namespace, pod, container, install_path,
                local_sha256, '本地制品为空或 SHA256 与登记值不一致', '', artifact_id, actor)
        tmp_avail_kb = pod_env.get('tmp_avail_kb')
        file_kb = max(1, local_path.stat().st_size // 1024)
        if tmp_avail_kb is not None and tmp_avail_kb < file_kb * 2:
            return self._result(
                package_id, cluster, namespace, pod, container, install_path,
                'failed', f'目标 Pod /tmp 可用空间不足（可用 {tmp_avail_kb}KB，需要约 {file_kb * 2}KB）',
                local_sha256, '', '', 'disk_insufficient', None, 0,
                artifact_id=artifact_id, package_name=package_name,
            )

        lock_key = f"{cluster}:{namespace}:{pod}:{container}:{install_path}"
        with self._lock_for(lock_key):
            if strategy in ('auto_on_missing', 'auto_repair'):
                existing = self.inspect(
                    package_id, artifact_id, cluster, namespace, pod, container,
                    install_path, local_sha256, verify_live=True,
                )
                if existing.get('status') == 'verification_failed':
                    return self._fail_and_record(
                        package_id, package_name, cluster, namespace, pod, container, install_path,
                        local_sha256, '无法确认 Pod 内现有文件的 SHA256，已停止分发', '', artifact_id, actor)
                if existing.get('status') == 'distributed':
                    return self._result(
                        package_id, cluster, namespace, pod, container, install_path,
                        'skipped', '', local_sha256,
                        existing.get('pod_sha256', ''),
                        existing.get('pod_file_size', ''),
                        existing.get('pod_check_status', 'verified'),
                        existing.get('distribution_id'), 0,
                        artifact_id=artifact_id, package_name=package_name,
                    )
                if existing.get('status') == 'version_mismatch' and strategy == 'auto_on_missing':
                    return self._result(
                        package_id, cluster, namespace, pod, container, install_path,
                        'skipped', 'Pod 内已有不同版本文件，策略为 auto_on_missing 未覆盖',
                        local_sha256, existing.get('pod_sha256', ''),
                        existing.get('pod_file_size', ''),
                        existing.get('pod_check_status', 'version_mismatch'),
                        existing.get('distribution_id'), 0,
                        artifact_id=artifact_id, package_name=package_name,
                    )
            return self._execute_distribution(
                tool_row, package_id, package_name, cluster, namespace, pod, container,
                install_path, local_path, local_sha256, artifact_id, artifact_system,
                actor,
            )

    def _probe_failure_result(
        self,
        package_id: int,
        package_name: str,
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        pod_env: Dict[str, Any],
        artifact_id: Optional[Any],
    ) -> Dict[str, Any]:
        reason = pod_env.get('reason') or 'probe_failed'
        messages = {
            'probe_exec_failed': 'Pod 环境探测命令执行失败，无法确认 libc，已停止自动选择制品',
            'probe_empty_output': 'Pod 环境探测返回空输出，无法确认 libc，已停止自动选择制品',
            'probe_exception': 'Pod 环境探测异常，无法确认 libc，已停止自动选择制品',
            'invalid_probe_output': 'Pod 环境探测输出格式无效，无法确认 libc，已停止自动选择制品',
            'libc_unrecognized': '无法从目标 Pod 确认真实 libc，已停止自动选择制品；请显式选择 universal 制品',
            'libc_conflict': '目标 Pod 的 libc 探测输出同时包含 glibc/musl 证据，已停止自动选择制品',
            'arch_unsupported': '目标 Pod 架构不受支持，已停止自动选择制品',
            'arch_unrecognized': '无法识别目标 Pod 架构，已停止自动选择制品',
            'arch_missing': '无法确认目标 Pod 架构，已停止自动选择制品',
        }
        return self._result(
            package_id, cluster, namespace, pod, container, install_path,
            'failed', messages.get(reason, f'Pod 环境未知（{reason}），已停止自动选择制品'),
            '', '', '', reason, None, 0,
            artifact_id=artifact_id, package_name=package_name,
            probe_status=pod_env.get('status') or 'unknown',
            probe_reason=reason,
        )

    def _execute_distribution(
        self,
        tool_row: Dict[str, Any],
        package_id: int,
        package_name: str,
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        local_path: Path,
        local_sha256: str,
        artifact_id: Optional[Any],
        artifact_system: str,
        actor: Any,
    ) -> Dict[str, Any]:
        import time

        start_time = time.time()
        runner = self._runner(cluster)
        install_dir = str(Path(install_path).parent).replace('\\', '/')

        rc_mk, out_mk, err_mk = runner.exec_pod(
            namespace, pod, container,
            f'mkdir -p {self._safe_pod_path(install_dir)}', timeout=30,
        )
        if rc_mk != 0:
            return self._fail_and_record(
                package_id, package_name, cluster, namespace, pod, container, install_path,
                local_sha256, f'创建 Pod 目录失败: {err_mk or out_mk}', err_mk or '',
                artifact_id, actor,
            )

        staged = f'{install_path}.part-{uuid.uuid4().hex}'
        safe_stage = self._safe_pod_path(staged)
        safe_final = self._safe_pod_path(install_path)
        status, error_message = 'failed', ''
        pod_sha256, pod_file_size, pod_check_status = '', '', 'failed'
        try:
            # One initial transfer plus at most three checksum retries.
            for _ in range(4):
                rc, out, err = runner.cp_to_pod(namespace, pod, container, str(local_path), staged)
                if rc:
                    error_message = f'kubectl cp 失败: {err or out}'
                    break
                rc, out, err, pod_sha256, pod_file_size, pod_check_status = self._verify_pod_file(
                    runner, namespace, pod, container, staged)
                if rc or not pod_sha256:
                    error_message = 'Pod 内文件 SHA256 不可用'
                    pod_check_status = 'verification_failed'
                    break
                if pod_sha256 != local_sha256:
                    error_message = 'Pod 内文件 SHA256 与本地制品不一致'
                    pod_check_status = 'version_mismatch'
                    continue
                rc, out, err = runner.exec_pod(
                    namespace, pod, container, f'test ! -d {safe_final} && mv -f {safe_stage} {safe_final}', timeout=30)
                if rc:
                    error_message = f'安装已验证制品失败: {err or out}'
                    break
                error_message = self._prepare_distributed_file(
                    runner, namespace, pod, container, install_dir, install_path, local_path)
                if not error_message:
                    status = 'success'
                break
        except Exception as exc:
            log_warning('工具分发失败: %s', exc)
            error_message = '工具分发异常，请检查 Pod 连接'
        finally:
            if status != 'success':
                try:
                    runner.exec_pod(namespace, pod, container, f'rm -f {safe_stage}', timeout=15)
                except Exception as exc:
                    log_warning('临时制品清理失败: %s', exc)
        stderr = error_message
        duration_ms = int((time.time() - start_time) * 1000)

        distribution_id = self._record(
            package_id, package_name, cluster, namespace, pod, container, install_path,
            local_sha256, status, error_message, stderr, pod_sha256, pod_file_size,
            pod_check_status, artifact_id, actor,
        )
        return self._result(
            package_id, cluster, namespace, pod, container, install_path, status,
            error_message, local_sha256, pod_sha256, pod_file_size, pod_check_status,
            distribution_id, duration_ms, artifact_id=artifact_id, package_name=package_name,
        )

    def _prepare_distributed_file(
        self,
        runner: Any,
        namespace: str,
        pod: str,
        container: str,
        install_dir: str,
        install_path: str,
        local_path: Path,
    ) -> str:
        """分发后处理：压缩包自动解压并赋权，脚本/二进制自动 chmod +x。"""
        name_lower = local_path.name.lower()
        safe_dir = self._safe_pod_path(install_dir)
        safe_file = self._safe_pod_path(install_path)
        if name_lower.endswith(('.tar.gz', '.tgz')):
            cmd = (
                f'tar -xzf {safe_file} -C {safe_dir} '
                f'&& find {safe_dir} -maxdepth 3 -type f \\( -name "*.sh" -o -name "asprof" -o -name "profiler.sh" \\) -exec chmod +x {{}} +'
            )
            rc, out, err = runner.exec_pod(namespace, pod, container, cmd, timeout=60)
            return '' if rc == 0 else (err or out or 'tar 解压失败')
        if name_lower.endswith('.zip'):
            cmd = (
                f'unzip -oq {safe_file} -d {safe_dir} '
                f'&& find {safe_dir} -maxdepth 3 -type f \\( -name "*.sh" -o -name "asprof" \\) -exec chmod +x {{}} +'
            )
            rc, out, err = runner.exec_pod(namespace, pod, container, cmd, timeout=60)
            return '' if rc == 0 else (err or out or 'zip 解压失败')
        if not name_lower.endswith('.jar'):
            rc, out, err = runner.exec_pod(
                namespace, pod, container, f'chmod +x {safe_file}', timeout=15,
            )
            return '' if rc == 0 else (err or out or 'chmod +x 失败')
        return ''

    def cleanup_pod_path(
        self,
        *,
        cluster: str,
        namespace: str,
        pod: str,
        container: str = '',
        install_path: str,
        actor: Any = None,
    ) -> Dict[str, Any]:
        """受控清理 Pod 内已分发的工具文件（拒绝敏感系统目录）。"""
        safe_target = self._safe_pod_path(install_path)
        if actor is not None:
            err, _ = AuthorizationService.require_namespace_access(actor, cluster, namespace)
            if err:
                return {'ok': False, 'error': err.get('error') or 'namespace access denied'}
        runner = self._runner(cluster)
        rc, out, err = runner.exec_pod(
            namespace, pod, container, f'rm -rf {safe_target}', timeout=20,
        )
        return {
            'ok': rc == 0,
            'install_path': install_path,
            'error': '' if rc == 0 else (err or out or '清理失败'),
        }

    @staticmethod
    def _parse_pod_check(out: str, rc: int) -> Tuple[str, str, str]:
        pod_sha256 = ''
        pod_file_size = ''
        pod_check_status = 'unknown'
        if rc == 0 and out:
            for line in out.strip().split('\n'):
                line = line.strip()
                if not line:
                    continue
                parts = line.split()
                if re.fullmatch(r'[0-9a-fA-F]{64}', parts[0]):
                    if pod_sha256:
                        return '', pod_file_size, 'ambiguous'
                    pod_sha256 = parts[0].lower()
                    pod_check_status = 'verified'
                    continue
                if line and not line.startswith('ls '):
                    pod_file_size = line
                    if pod_check_status != 'verified':
                        pod_check_status = 'exists'
        return pod_sha256, pod_file_size, pod_check_status

    # ── 记录与失败处理 ────────────────────────────────────────────────────────
    def _record(
        self,
        package_id: int,
        package_name: str,
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        local_sha256: str,
        status: str,
        error_message: str,
        stderr: str,
        pod_sha256: str,
        pod_file_size: str,
        pod_check_status: str,
        artifact_id: Optional[Any],
        actor: Any,
    ) -> Optional[int]:
        user_id = getattr(actor, 'id', None) if actor is not None else None
        try:
            distribution_id = db.insert('tool_package_distributions', {
                'package_id': package_id,
                'artifact_id': _safe_int(artifact_id) if artifact_id is not None else None,
                'user_id': user_id,
                'target_cluster': cluster,
                'target_namespace': namespace,
                'target_pod': pod,
                'target_container': container,
                'install_path': install_path,
                'local_sha256': local_sha256,
                'pod_sha256': pod_sha256,
                'pod_file_size': pod_file_size,
                'pod_check_status': pod_check_status,
                'status': status,
                'error_message': error_message,
                'stderr': stderr,
            })
            target_str = f"{cluster}/{namespace}/{pod}"
            try:
                AuditService.log_tool_package_distributed(
                    user_id or 0, package_id, package_name,
                    target_str, install_path, status,
                )
            except Exception as exc:  # pragma: no cover - 审计失败不应阻断分发
                log_warning('审计记录失败: %s', exc)
            return distribution_id
        except Exception as exc:
            log_warning('记录分发历史失败: %s', exc)
            return None

    def _fail_and_record(
        self,
        package_id: int,
        package_name: str,
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        local_sha256: str,
        error_message: str,
        stderr: str,
        artifact_id: Optional[Any],
        actor: Any,
    ) -> Dict[str, Any]:
        self._record(
            package_id, package_name, cluster, namespace, pod, container, install_path,
            local_sha256, 'failed', error_message, stderr, '', '', 'failed',
            artifact_id, actor,
        )
        return self._result(
            package_id, cluster, namespace, pod, container, install_path, 'failed',
            error_message, local_sha256, '', '', 'failed', None, 0,
            artifact_id=artifact_id, package_name=package_name,
        )

    @staticmethod
    def _result(
        package_id: int,
        cluster: str,
        namespace: str,
        pod: str,
        container: str,
        install_path: str,
        status: str,
        error_message: str,
        local_sha256: str = '',
        pod_sha256: str = '',
        pod_file_size: str = '',
        pod_check_status: str = '',
        distribution_id: Optional[int] = None,
        duration_ms: int = 0,
        artifact_id: Optional[Any] = None,
        package_name: str = '',
        probe_status: str = '',
        probe_reason: str = '',
    ) -> Dict[str, Any]:
        return {
            'package_id': package_id,
            'package_name': package_name,
            'artifact_id': _safe_int(artifact_id) if artifact_id is not None else None,
            'target': {
                'cluster_name': cluster,
                'namespace': namespace,
                'pod_name': pod,
                'container_name': container,
            },
            'install_path': install_path,
            'local_sha256': local_sha256,
            'pod_sha256': pod_sha256,
            'pod_file_size': pod_file_size,
            'pod_check_status': pod_check_status,
            'sha256_match': (local_sha256 == pod_sha256) if (local_sha256 and pod_sha256) else None,
            'status': status,
            'error_message': error_message,
            'distribution_id': distribution_id,
            'duration_ms': duration_ms,
            'probe_status': probe_status,
            'probe_reason': probe_reason,
        }

    # ── 目标展开 ──────────────────────────────────────────────────────────────
    def expand_targets(
        self,
        *,
        target_type: str,
        cluster: str,
        namespace: str = '',
        label_selector: str = '',
        pods: Optional[List[Dict[str, Any]]] = None,
        actor: Any = None,
    ) -> List[Dict[str, Any]]:
        if target_type not in _ALLOWED_TARGET_TYPES:
            raise ValueError(f'不支持的 target_type: {target_type}')

        if actor is not None:
            err, _code = AuthorizationService.require_cluster_access(actor, cluster)
            if err:
                raise PermissionError(err.get('error') or 'cluster access denied')

        if target_type == 'pods':
            expanded = []
            for p in pods or []:
                expanded.append({
                    'cluster_name': p.get('cluster_name') or p.get('cluster') or cluster,
                    'namespace': (p.get('namespace') or 'default'),
                    'pod_name': p.get('pod_name') or p.get('pod') or '',
                    'container_name': p.get('container_name') or p.get('container') or '',
                })
            if not expanded:
                raise ValueError('未提供任何目标 Pod')
            return expanded

        runner = self._runner(cluster)

        if target_type == 'namespace':
            ns = namespace or 'default'
            if actor is not None:
                err, _code = AuthorizationService.require_namespace_access(actor, cluster, ns)
                if err:
                    raise PermissionError(err.get('error') or 'namespace access denied')
            args = ['-n', ns, 'get', 'pods']
            if label_selector:
                args += ['-l', label_selector]
            args += ['-o', 'json']
            rc, out, _ = runner._run(args, timeout=20)
            return self._pods_from_json(out, rc, cluster, ns)

        # target_type == 'selector'：跨 Namespace 按标签筛选
        args = ['-A'] if (not namespace or namespace == 'all') else ['-n', namespace]
        if not label_selector:
            raise ValueError('selector 模式必须提供 label_selector')
        args += ['get', 'pods', '-l', label_selector, '-o', 'json']
        rc, out, _ = runner._run(args, timeout=20)
        return self._pods_from_json(out, rc, cluster, namespace or '')

    @staticmethod
    def _pods_from_json(out: str, rc: int, cluster: str, fallback_namespace: str) -> List[Dict[str, Any]]:
        if rc != 0 or not out:
            return []
        try:
            items = json.loads(out).get('items', [])
        except Exception:
            return []
        result = []
        for item in items:
            if not isinstance(item, dict):
                continue
            meta = item.get('metadata') or {}
            name = meta.get('name') or ''
            if not name:
                continue
            ns = meta.get('namespace') or fallback_namespace or 'default'
            containers = ((item.get('spec') or {}).get('containers')) or []
            container = containers[0].get('name') if containers else ''
            result.append({
                'cluster_name': cluster,
                'namespace': ns,
                'pod_name': name,
                'container_name': container,
            })
        return result

    # ── 编排：多工具 × 多目标 ─────────────────────────────────────────────────
    def distribute(
        self,
        *,
        tool_rows: Dict[int, Dict[str, Any]],
        targets: List[Dict[str, Any]],
        artifact_id: Optional[Any] = None,
        install_path: Optional[str] = None,
        artifact_system: str = '',
        strategy: str = 'auto_on_missing',
        actor: Any = None,
    ) -> List[Dict[str, Any]]:
        if strategy not in _POD_DISTRIBUTION_STRATEGY:
            strategy = 'auto_on_missing'
        results: List[Dict[str, Any]] = []
        for package_id, tool_row in tool_rows.items():
            for target in targets:
                results.append(self.ensure_single(
                    tool_row=tool_row,
                    cluster=target['cluster_name'],
                    namespace=target['namespace'],
                    pod=target['pod_name'],
                    container=target.get('container_name', ''),
                    install_path=install_path,
                    artifact_id=artifact_id,
                    artifact_system=artifact_system,
                    strategy=strategy,
                    actor=actor,
                ))
        return results


def log_warning(message: str, *args: Any) -> None:
    import logging
    logging.getLogger(__name__).warning(message, *args)


# 进程内单例，确保跨请求共享幂等锁。
tool_distribution_gateway = ToolDistributionGateway()
