"""
Kubectl 封装 - 底层 kubectl 操作
"""
import json
import os
import re
import subprocess
import logging
import threading
from typing import List, Dict, Tuple, Optional
from dataclasses import dataclass

log = logging.getLogger(__name__)
_KUBECTL_MAX_PARALLEL = max(1, int(os.getenv("K8S_ARTHAS_KUBECTL_MAX_PARALLEL", "8")))
_kubectl_semaphore = threading.BoundedSemaphore(_KUBECTL_MAX_PARALLEL)


class KubectlExecutor:
    """封装所有 kubectl 操作。不包含业务逻辑。"""

    def __init__(self, kubeconfig: str, context: str = ""):
        self.kubeconfig = kubeconfig
        self.context = context

    # ── internal ──────────────────────────────────────────────────────────────

    def _base_cmd(self) -> list:
        cmd = ["kubectl"]
        if self.kubeconfig:
            cmd += ["--kubeconfig", self.kubeconfig]
        if self.context:
            cmd += ["--context", self.context]
        return cmd

    def _run(self, args: List, timeout: int = 30) -> Tuple[int, str, str]:
        cmd = self._base_cmd() + args
        log.debug("kubectl: %s", " ".join(cmd))
        acquired = _kubectl_semaphore.acquire(timeout=min(max(timeout, 1), 10))
        if not acquired:
            return -1, "", f"kubectl 并发过高，请稍后重试 (limit={_KUBECTL_MAX_PARALLEL})"
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout)
            # Pod 终端输出统一为 UTF-8；Windows 下 text=True 会使用系统默认编码（GBK）导致中文乱码
            stdout = r.stdout.decode('utf-8', errors='replace') if r.stdout else ''
            stderr = r.stderr.decode('utf-8', errors='replace') if r.stderr else ''
            return r.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            return -1, "", f"kubectl 超时 ({timeout}s)"
        except FileNotFoundError:
            return -1, "", "kubectl 未找到，请确认已安装并在 PATH 中"
        finally:
            _kubectl_semaphore.release()

    # ── cluster queries ────────────────────────────────────────────────────────

    def get_namespaces(self) -> List[str]:
        rc, out, _ = self._run(
            ["get", "ns", "-o", "jsonpath={.items[*].metadata.name}"], timeout=15)
        return out.strip().split() if rc == 0 and out.strip() else []

    def get_pods(self, namespace: str) -> List[Dict]:
        rc, out, _ = self._run(
            ["-n", namespace, "get", "pods", "-o", "json"], timeout=20)
        if rc != 0:
            return []
        try:
            items = json.loads(out).get("items", [])
            return [{
                "name":       i["metadata"]["name"],
                "phase":      i.get("status", {}).get("phase", "?"),
                "containers": [c["name"] for c in i.get("spec", {}).get("containers", [])],
                "ready":      any(
                    c.get("type") == "Ready" and c.get("status") == "True"
                    for c in i.get("status", {}).get("conditions", [])
                ),
            } for i in items]
        except Exception:
            return []

    def get_contexts(self) -> List[str]:
        rc, out, _ = self._run(["config", "get-contexts", "-o", "name"])
        return [x.strip() for x in out.strip().splitlines() if x.strip()] if rc == 0 else []

    def get_current_context(self) -> str:
        rc, out, _ = self._run(["config", "current-context"])
        return out.strip() if rc == 0 else ""

    def get_pod_phase(self, namespace: str, pod: str) -> str:
        rc, out, _ = self._run(
            ["-n", namespace, "get", "pod", pod,
             "-o", "jsonpath={.status.phase}"], timeout=10)
        return out.strip() if rc == 0 else ""

    def get_pod_json(self, namespace: str, pod: str) -> Optional[dict]:
        rc, out, _ = self._run(
            ["-n", namespace, "get", "pod", pod, "-o", "json"], timeout=15)
        try:
            return json.loads(out) if rc == 0 else None
        except Exception:
            return None

    def get_service_query(self, namespace: str, service: str, port: int, path: str) -> str:
        """GET a Prometheus instant query via the selected Kubernetes Service proxy."""
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        if (not self.context or not re.fullmatch(label, namespace) or not re.fullmatch(label, service)
                or not 1 <= port <= 65535 or not path.startswith("/api/v1/query?")):
            raise ValueError("invalid metrics service target")
        endpoint = f"/api/v1/namespaces/{namespace}/services/http:{service}:{port}/proxy"
        rc, output, _ = self._run(["--request-timeout=8s", "get", "--raw", endpoint + path], timeout=10)
        if rc:
            raise OSError("metrics service proxy unavailable")
        return output

    def cluster_info(self) -> Tuple[bool, str]:
        rc, out, err = self._run(
            ["cluster-info", "--request-timeout=5s"], timeout=10)
        return rc == 0, (out or err).strip()[:400]

    # ── pod exec ──────────────────────────────────────────────────────────────

    def exec_pod(self, namespace: str, pod: str, container: str,
                 shell_cmd: str, timeout: int = 30) -> Tuple[int, str, str]:
        args = ["-n", namespace, "exec", pod]
        if container:
            args += ["-c", container]
        args += ["--", "sh", "-c", shell_cmd]
        return self._run(args, timeout=timeout)

    # ── port-forward ──────────────────────────────────────────────────────────

    def start_port_forward(self, namespace: str, pod: str,
                           local_port: int, remote_port: int) -> subprocess.Popen:
        cmd = self._base_cmd() + [
            "-n", namespace, "port-forward", "--address", "127.0.0.1", pod,
            f"{local_port}:{remote_port}",
        ]
        log.info("port-forward: %s", " ".join(cmd))
        return subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    # ── file transfer ─────────────────────────────────────────────────────────

    def cp_to_pod(self, namespace: str, pod: str, container: str,
                  local_path: str, pod_path: str, timeout: int = 180) -> Tuple[int, str, str]:
        """上传本地文件到 Pod。"""
        import os as _os
        import subprocess as _sp

        if not pod or not local_path or not pod_path:
            return -1, "", "pod、local_path 和 pod_path 不能为空"
        if not _os.path.exists(local_path):
            return -1, "", f"本地文件不存在: {local_path}"

        cmd = self._base_cmd() + ["cp", local_path, f"{pod}:{pod_path}", "-n", namespace]
        if container:
            cmd += ["-c", container]
        log.info("kubectl cp to pod: %s", " ".join(cmd))
        try:
            r = _sp.run(cmd, capture_output=True, timeout=timeout)
            stdout = r.stdout.decode('utf-8', errors='replace') if r.stdout else ''
            stderr = r.stderr.decode('utf-8', errors='replace') if r.stderr else ''
            return r.returncode, stdout, stderr
        except _sp.TimeoutExpired:
            return -1, "", f"kubectl cp 上传超时 ({timeout}s)"
        except FileNotFoundError:
            return -1, "", "kubectl 未找到，请确认已安装并在 PATH 中"

    def cp_from_pod(self, namespace: str, pod: str, container: str,
                    pod_path: str, local_path: str) -> Tuple[int, str, str]:
        from backend.pod_transfer import download_from_pod
        return download_from_pod(self._base_cmd(), namespace, pod, container, pod_path, local_path)

    def get_events(self, namespace: str, pod: str, *, strict: bool = False) -> List[Dict]:
        rc, out, _ = self._run([
            "-n", namespace, "get", "events",
            "--field-selector", f"involvedObject.name={pod}",
            "--sort-by=.lastTimestamp", "-o", "json",
        ], timeout=15)
        if rc != 0:
            if strict:
                raise OSError("Pod events unavailable")
            return []
        try:
            events = []
            for item in json.loads(out).get("items", []):
                events.append({
                    "involvedObject": item.get("involvedObject") or {},
                    "type":       item.get("type", ""),
                    "reason":     item.get("reason", ""),
                    "message":    item.get("message", ""),
                    "count":      item.get("count", 1),
                    "last_time":  item.get("lastTimestamp", ""),
                    "source":     item.get("source", {}).get("component", ""),
                })
            return list(reversed(events))
        except Exception:
            if strict:
                raise OSError("Invalid Pod events response") from None
            return []

    def get_logs(self, namespace: str, pod: str, container: str = "",
                 tail: int = 200, since: str = "", *, strict: bool = False) -> str:
        args = ["-n", namespace, "logs", pod, f"--tail={tail}"]
        if container:
            args += ["-c", container]
        if since:
            args += [f"--since={since}"]
        rc, out, err = self._run(args, timeout=30)
        if strict and rc != 0:
            raise OSError("container logs unavailable")
        return out if rc == 0 else f"# Error: {err}"

    # ── Pod metrics (for monitoring) ─────────────────────────────────────────────

    def get_pod_metrics(self, namespace: str, pod: str) -> Optional[Dict]:
        """kubectl top pod（需要 metrics-server）"""
        rc, out, err = self._run(
            ["-n", namespace, "top", "pod", pod, "--no-headers"],
            timeout=15)
        if rc != 0:
            return None
        # 格式: NAME  CPU(cores)  MEMORY(bytes)
        parts = out.split()
        if len(parts) < 3:
            return None
        return {"cpu_raw": parts[1], "memory_raw": parts[2]}

    def get_pod_events(self, namespace: str, pod: str) -> List[Dict]:
        """获取 Pod 事件（兼容 pod_monitor 调用）"""
        return self.get_events(namespace, pod, strict=True)
