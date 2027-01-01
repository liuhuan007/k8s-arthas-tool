#!/usr/bin/env python3
"""
Pod Monitor Backend
通过 kubectl 采集 Pod 完整监控信息：
  - Pod 基本信息（metadata / spec / status）
  - 容器资源用量（kubectl top, /proc/meminfo, /sys/fs/cgroup）
  - 容器内进程（ps aux）
  - 网络信息（/proc/net/dev）
  - 磁盘信息（df -h）
  - Pod Events（kubectl describe 解析）
  - 容器日志（kubectl logs）
  - 实时指标历史（内存中环形缓冲）
"""

import subprocess, json, re, time, threading
import os
import math
import logging
from datetime import datetime, timezone
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Callable, Optional, Dict, Deque, List

# ── 时序指标缓冲（最近 60 个采样点）────────────────────────────────────────────
_metrics_history = {}  # type: Dict[str, Deque]  # key="{cluster}/{ns}/{pod}" -> deque of snapshots
_metrics_lock = threading.Lock()
MAX_HISTORY = 60   # 保留最近 60 个点
POLL_INTERVAL = 15  # 秒
_KUBECTL_MAX_PARALLEL = max(1, int(os.getenv("K8S_ARTHAS_KUBECTL_MAX_PARALLEL", "8")))
_kubectl_semaphore = threading.BoundedSemaphore(_KUBECTL_MAX_PARALLEL)


class KubectlRunner:
    def __init__(self, kubeconfig: str = "", context: str = ""):
        self.kubeconfig = kubeconfig
        self.context = context

    def _base(self):
        cmd = ["kubectl"]
        if self.kubeconfig:
            cmd += ["--kubeconfig", self.kubeconfig]
        if self.context:
            cmd += ["--context", self.context]
        return cmd

    def run(self, *args, ns: str = "", timeout: int = 20, input_data: str = None):
        cmd = self._base()
        if ns:
            cmd += ["-n", ns]
        cmd += list(args)
        acquired = _kubectl_semaphore.acquire(timeout=min(max(timeout, 1), 10))
        if not acquired:
            return -1, "", f"kubectl 并发过高，请稍后重试 (limit={_KUBECTL_MAX_PARALLEL})"
        try:
            r = subprocess.run(
                cmd, capture_output=True,
                timeout=timeout,
                input=input_data.encode('utf-8') if input_data else None
            )
            # Pod 终端输出统一为 UTF-8；Windows 下 text=True 会使用系统默认编码（GBK）导致中文乱码
            stdout = r.stdout.decode('utf-8', errors='replace').strip() if r.stdout else ''
            stderr = r.stderr.decode('utf-8', errors='replace').strip() if r.stderr else ''
            return r.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            return -1, "", f"超时({timeout}s)"
        except FileNotFoundError:
            return -1, "", "kubectl 未找到"
        finally:
            _kubectl_semaphore.release()

    def exec_pod(self, ns: str, pod: str, container: str, cmd_str: str, timeout: int = 10):
        args = ["exec", pod, "-n", ns]
        if container:
            args += ["-c", container]
        args += ["--", "sh", "-c", cmd_str]
        return self.run(*args, timeout=timeout)

    def cp_from_pod(self, ns: str, pod: str, container: str,
                    pod_path: str, local_path: str):
        from backend.pod_transfer import download_from_pod
        return download_from_pod(self._base(), ns, pod, container, pod_path, local_path)

    def get_pod_json(self, ns: str, pod: str):  # type: (str, str) -> Optional[dict]
        rc, out, err = self.run("get", "pod", pod, "-o", "json", ns=ns)
        if rc != 0:
            return None
        try:
            return json.loads(out)
        except Exception:
            return None

    def get_pod_metrics(self, ns: str, pod: str):  # type: (str, str) -> Optional[dict]
        """kubectl top pod（需要 metrics-server）"""
        rc, out, err = self.run("top", "pod", pod, "--no-headers", ns=ns, timeout=15)
        if rc != 0:
            return None
        # 格式: NAME  CPU(cores)  MEMORY(bytes)
        parts = out.split()
        if len(parts) < 3:
            return None
        return {"cpu_raw": parts[1], "memory_raw": parts[2]}

    def get_pod_events(self, ns: str, pod: str):  # type: (str, str) -> list
        rc, out, err = self.run(
            "get", "events",
            "--field-selector", f"involvedObject.name={pod}",
            "--sort-by=.lastTimestamp",
            "-o", "json",
            ns=ns, timeout=15
        )
        if rc != 0:
            return []
        try:
            data = json.loads(out)
            events = []
            for item in data.get("items", []):
                metadata = item.get("metadata") or {}
                involved = item.get("involvedObject") or {}
                event_uid = metadata.get("uid") or item.get("uid", "")
                event_type = item.get("type") or item.get("eventType", "")
                events.append({
                    "type": event_type,
                    "event_type": event_type,
                    "reason": item.get("reason", ""),
                    "message": item.get("message", ""),
                    "uid": event_uid,
                    "event_uid": event_uid,
                    "count": item.get("count", 1),
                    "first_time": item.get("firstTimestamp", ""),
                    "last_time": item.get("lastTimestamp", ""),
                    "source": item.get("source", {}).get("component", ""),
                    "involvedObject": involved,
                    "involved_object": involved,
                })
            return list(reversed(events))  # 最新在前
        except Exception:
            return []

    def get_logs(self, ns: str, pod: str, container: str = "",
                 tail: int = 100, since: str = "") -> str:
        args = ["logs", pod, "-n", ns, f"--tail={tail}"]
        if container:
            args += ["-c", container]
        if since:
            args += [f"--since={since}"]
        rc, out, err = self.run(*args, timeout=30)
        return out if rc == 0 else err

    def get_previous_logs(self, ns: str, pod: str, container: str = "", tail: int = 50) -> str:
        args = ["logs", pod, "-n", ns, "--previous", f"--tail={tail}"]
        if container:
            args += ["-c", container]
        rc, out, err = self.run(*args, timeout=20)
        return out if rc == 0 else ""


# ── Pod 信息解析 ────────────────────────────────────────────────────────────────

def parse_pod_info(pod_json: dict) -> dict:
    """从 kubectl get pod -o json 解析完整 Pod 信息"""
    meta = pod_json.get("metadata", {})
    spec = pod_json.get("spec", {})
    status = pod_json.get("status", {})

    # 计算年龄
    creation = meta.get("creationTimestamp", "")
    age_str = ""
    age_seconds = 0
    if creation:
        try:
            from datetime import datetime, timezone
            created = datetime.fromisoformat(creation.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            delta = now - created
            age_seconds = int(delta.total_seconds())
            age_str = format_duration(age_seconds)
        except Exception:
            pass

    # 容器状态
    container_statuses = {cs["name"]: cs for cs in status.get("containerStatuses", [])}
    init_container_statuses = {cs["name"]: cs for cs in status.get("initContainerStatuses", [])}

    containers = []
    for c in spec.get("containers", []):
        cs = container_statuses.get(c["name"], {})
        state_info = cs.get("state", {})
        state_key = list(state_info.keys())[0] if state_info else "waiting"
        state_detail = state_info.get(state_key, {})

        # 资源限制
        resources = c.get("resources", {})
        limits = resources.get("limits", {})
        requests = resources.get("requests", {})

        containers.append({
            "name": c["name"],
            "image": c.get("image", ""),
            "image_pull_policy": c.get("imagePullPolicy", ""),
            "state": state_key,
            "state_reason": state_detail.get("reason", ""),
            "state_message": state_detail.get("message", ""),
            "last_state": cs.get("lastState", {}),
            "ready": cs.get("ready", False),
            "restart_count": cs.get("restartCount", 0),
            "started": cs.get("started", False),
            "container_id": cs.get("containerID", ""),
            "ports": c.get("ports", []),
            "env": [{"name": e.get("name"), "value": e.get("value", e.get("valueFrom", {}))}
                    for e in c.get("env", [])[:20]],
            "volume_mounts": c.get("volumeMounts", []),
            "limits_cpu": limits.get("cpu", ""),
            "limits_mem": limits.get("memory", ""),
            "requests_cpu": requests.get("cpu", ""),
            "requests_mem": requests.get("memory", ""),
            "liveness_probe": bool(c.get("livenessProbe")),
            "readiness_probe": bool(c.get("readinessProbe")),
        })

    # 条件
    conditions = []
    for cond in status.get("conditions", []):
        conditions.append({
            "type": cond.get("type", ""),
            "status": cond.get("status", ""),
            "reason": cond.get("reason", ""),
            "last_transition": cond.get("lastTransitionTime", ""),
        })

    # 卷
    volumes = []
    for v in spec.get("volumes", []):
        vtype = "unknown"
        for t in ["configMap", "secret", "persistentVolumeClaim", "emptyDir",
                  "hostPath", "projected", "downwardAPI"]:
            if t in v:
                vtype = t
                break
        volumes.append({"name": v["name"], "type": vtype})

    return {
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "uid": meta.get("uid", ""),
        "labels": meta.get("labels", {}),
        "annotations": {k: v for k, v in meta.get("annotations", {}).items()
                        if "kubectl.kubernetes.io" not in k},
        "creation_timestamp": creation,
        "age": age_str,
        "age_seconds": age_seconds,
        "node_name": spec.get("nodeName", ""),
        "service_account": spec.get("serviceAccountName", ""),
        "restart_policy": spec.get("restartPolicy", ""),
        "phase": status.get("phase", ""),
        "pod_ip": status.get("podIP", ""),
        "host_ip": status.get("hostIP", ""),
        "qos_class": status.get("qosClass", ""),
        "containers": containers,
        "conditions": conditions,
        "volumes": volumes,
        "node_selector": spec.get("nodeSelector", {}),
        "tolerations": spec.get("tolerations", []),
        "service_account_name": spec.get("serviceAccountName", ""),
    }


def parse_top_metrics(raw: str) -> dict:
    """解析 kubectl top pod --no-headers 输出"""
    if not raw:
        return {}
    parts = raw.split()
    if len(parts) not in (2, 3):
        return {}
    cpu, memory = parts[-2:]
    result = {"cpu_raw": cpu, "memory_raw": memory}
    cpu_m = _quantity(cpu, _CPU_UNITS)
    mem_bytes = _quantity(memory, _MEM_UNITS)
    if cpu_m is not None:
        result["cpu_millicores"] = cpu_m
    if mem_bytes is not None:
        result["memory_bytes"] = int(mem_bytes)
    return result


_CPU_UNITS = {"m": 1, "u": 0.001, "n": 0.000001, "": 1000}
_MEM_UNITS = {**{u + "i": 1024**i for i, u in enumerate("KMGTPE", 1)},
              **{u: 1000**i for i, u in enumerate("kMGTPE", 1)}, "K": 1000, "": 1}


def _quantity(raw, units):
    text = str(raw).strip()
    for suffix, scale in units.items():
        if text.endswith(suffix):
            try:
                value = float(text.removesuffix(suffix)) * scale
            except ValueError:
                return None
            return value if math.isfinite(value) and value >= 0 else None


def _pod_usage(top, pod_json):
    """Only compare Pod totals with limits covering the whole Pod."""
    spec = pod_json.get("spec", {})
    containers = spec.get("containers", []) + [
        item for item in spec.get("initContainers", []) if item.get("restartPolicy") == "Always"
    ]
    result = dict(top)
    for resource, field, units in (("cpu", "cpu_millicores", _CPU_UNITS),
                                   ("memory", "memory_bytes", _MEM_UNITS)):
        if field not in top:
            continue
        limit = spec.get("resources", {}).get("limits", {}).get(resource)
        limits = [_quantity(limit, units)] if limit is not None else [
            _quantity(c.get("resources", {}).get("limits", {}).get(resource), units)
            for c in containers
        ]
        if limits and all(limits):
            total = sum(limits)
            result["cpu_limit_millicores" if resource == "cpu" else "memory_limit_bytes"] = total
            result[resource + "_percent"] = 100 * top[field] / total
    return result


def _poll_point(runner, ns, pod, container="", *, pod_json=None):
    raw = runner.get_pod_metrics(ns, pod)
    top = parse_top_metrics(raw["cpu_raw"] + " " + raw["memory_raw"]) if raw else {}
    obj = pod_json if pod_json is not None else runner.get_pod_json(ns, pod) or {}
    meta = obj.get("metadata", {})
    status = obj.get("status", {})
    # This series feeds both alert rules and pilot resource checks. Only Pod totals are valid.
    return {
        "ts": datetime.now().astimezone().isoformat(),
        "cpu_m": top.get("cpu_millicores"), "mem_bytes": top.get("memory_bytes"),
        "cpu_raw": top.get("cpu_raw", ""), "mem_raw": top.get("memory_raw", ""),
        "top_metrics": _pod_usage(top, obj),
        "owner_references": meta.get("ownerReferences", []),
        "pod_info": {
            "uid": meta.get("uid", ""), "name": pod, "namespace": ns,
            "phase": status.get("phase", ""),
            "containers": [
                {k: c[k] for k in ("name", "ready", "restartCount", "containerID") if k in c}
                for c in status.get("containerStatuses", [])
            ],
        },
    }


def _nonnegative_counter(value: str) -> Optional[int]:
    """An inaccessible or malformed counter is unknown, never a zero."""
    if not re.fullmatch(r"[0-9]+", value.strip()):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_cpu_stat(text: str) -> dict:
    """Normalize cgroup v1 ns and v2 usec to the existing ns API contract."""
    counters = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, raw = parts
        if key not in {"nr_periods", "nr_throttled", "throttled_time", "throttled_usec"}:
            continue
        value = _nonnegative_counter(raw)
        if value is None:
            continue
        if key == "throttled_usec":
            key, value = "throttled_time", value * 1000
        counters.setdefault("cpu_" + key, set()).add(value)
    # Do not silently choose between conflicting readings of the same counter.
    return {key: next(iter(values)) for key, values in counters.items() if len(values) == 1}


def collect_container_metrics(runner: KubectlRunner, ns: str, pod: str, container: str) -> dict:
    """在容器内执行命令采集精细指标（并发 3 次 exec，减少总耗时）"""
    import concurrent.futures
    result = {}

    # 通过 /proc 文件系统获取进程列表（通用方案，兼容所有 Linux 容器）
    # /proc 是内核标准接口，不依赖 ps 命令的格式
    proc_script = (
        "echo '===PROC==='; "
        "for pid in /proc/[0-9]*/; do "
        "p=$(basename $pid); "
        "if [ -f /proc/$p/status ]; then "
        "name=$(awk '/^Name:/{print $2}' /proc/$p/status 2>/dev/null); "
        "state=$(awk '/^State:/{print $2}' /proc/$p/status 2>/dev/null); "
        "ppid=$(awk '/^PPid:/{print $2}' /proc/$p/status 2>/dev/null); "
        "threads=$(awk '/^Threads:/{print $2}' /proc/$p/status 2>/dev/null); "
        "cmd=$(cat /proc/$p/cmdline 2>/dev/null | tr '\\0' ' ' | head -c 120); "
        "if [ -z \"$cmd\" ]; then cmd=$name; fi; "
        "utime=; stime=; "
        "if stat_line=$(cat /proc/$p/stat 2>/dev/null) && [ -n \"$stat_line\" ]; then "
        # Fields 14/15 are positions 12/13 after the final parenthesized comm.
        "stat_fields=${stat_line##*\") \"}; "
        "if [ \"$stat_fields\" != \"$stat_line\" ]; then "
        "utime=$(printf '%s\\n' \"$stat_fields\" | awk '{print $12}'); "
        "stime=$(printf '%s\\n' \"$stat_fields\" | awk '{print $13}'); "
        "fi; fi; "
        "echo \"$p|$name|$state|$ppid|$threads|$utime|$stime|$cmd\"; "
        "fi; done"
    )

    def _exec1():
        """内存 + CPU + 磁盘 + FD"""
        rc, out, err = runner.exec_pod(ns, pod, container,
            "echo '===MEM==='; "
            "cat /sys/fs/cgroup/memory/memory.usage_in_bytes 2>/dev/null "
            "|| cat /sys/fs/cgroup/memory.current 2>/dev/null || true; "
            "echo '===MEMLIMIT==='; "
            "cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null "
            "|| cat /sys/fs/cgroup/memory.max 2>/dev/null || true; "
            "echo '===CPUSTAT==='; "
            "cat /sys/fs/cgroup/cpu/cpu.stat 2>/dev/null "
            "|| cat /sys/fs/cgroup/cpu,cpuacct/cpu.stat 2>/dev/null "
            "|| cat /sys/fs/cgroup/cpuacct,cpu/cpu.stat 2>/dev/null "
            "|| cat /sys/fs/cgroup/cpu.stat 2>/dev/null || true; "
            "echo '===DISK==='; "
            "df -hP 2>/dev/null | grep -v '^Filesystem' || true; "
            "echo '===DISKROOT==='; "
            "if root_df=$(df -hP / 2>/dev/null); then printf '%s\\n' \"$root_df\" | tail -1; fi; "
            "echo '===FD==='; "
            "if fds=$(ls -1 /proc/1/fd 2>/dev/null); then "
            "if [ -n \"$fds\" ]; then printf '%s\\n' \"$fds\" | wc -l; else echo 0; fi; fi",
            timeout=10)
        if rc != 0:
            import logging as _log
            _log.getLogger(__name__).warning(
                "collect_container_metrics: exec1 (mem+cpu+disk) failed rc=%d err=%s pod=%s/%s",
                rc, err[:200] if err else '', ns, pod)
        return rc, out

    def _exec2():
        """进程列表 + 网络"""
        rc, out, err = runner.exec_pod(ns, pod, container,
            f"{proc_script}; echo '===NET==='; cat /proc/net/dev 2>/dev/null || true",
            timeout=15)
        if rc != 0:
            import logging as _log
            _log.getLogger(__name__).warning(
                "collect_container_metrics: exec2 (ps+net) failed rc=%d err=%s pod=%s/%s",
                rc, err[:200] if err else '', ns, pod)
        return rc, out

    def _exec3():
        """挂载详情"""
        rc, out, _ = runner.exec_pod(ns, pod, container,
            "if [ -r /proc/self/mountinfo ]; then cat /proc/self/mountinfo; else mount 2>/dev/null; fi || echo ''",
            timeout=8)
        return rc, out

    # 并发执行 3 次 exec
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f1 = ex.submit(_exec1)
        f2 = ex.submit(_exec2)
        f3 = ex.submit(_exec3)
        rc1, out1 = f1.result()
        rc2, out2 = f2.result()
        rc3, out3 = f3.result()

    # ── 兜底：如果 exec2 (ps+net) 失败，尝试单独采集 ───────────────────────
    if rc2 != 0:
        import logging as _log
        _log.getLogger(__name__).info("exec2 fallback: trying /proc and /proc/net")
        # 通过 /proc 获取进程列表
        rc_ps, out_ps, _ = runner.exec_pod(ns, pod, container,
            f"{proc_script}; echo '===NET==='; cat /proc/net/dev 2>/dev/null || echo ''",
            timeout=15)
        if rc_ps == 0 and out_ps.strip():
            out2 = out_ps
            rc2 = 0

    # ── 解析第一次 exec：内存 + CPU + 磁盘 + FD ───────────────────────────
    if rc1 == 0 and out1:
        sections = out1.split('===MEM===')
        body = sections[-1] if len(sections) > 1 else out1

        # 内存 usage
        mem_parts = body.split('===MEMLIMIT===')
        mem_usage_str = mem_parts[0].strip().splitlines()
        if mem_usage_str:
            val = mem_usage_str[0].strip()
            if val.isdigit():
                result["cgroup_mem_usage_bytes"] = int(val)

        # 内存 limit
        if len(mem_parts) > 1:
            limit_parts = mem_parts[1].split('===CPUSTAT===')
            mem_limit_str = limit_parts[0].strip().splitlines()
            if mem_limit_str:
                val = mem_limit_str[0].strip()
                if val == "max":
                    result["cgroup_mem_limit_unbounded"] = True  # this cgroup, not its ancestors
                else:
                    limit = _nonnegative_counter(val)
                    if limit is not None and limit < 2**60:
                        result["cgroup_mem_limit_bytes"] = limit

            # CPU stat
            if len(limit_parts) > 1:
                cpu_parts = limit_parts[1].split('===DISK===')
                result.update(_parse_cpu_stat(cpu_parts[0]))

                # 磁盘（所有挂载点）
                if len(cpu_parts) > 1:
                    disk_parts = cpu_parts[1].split('===DISKROOT===')
                    disk_text = disk_parts[0]
                    diskroot_text = disk_parts[1] if len(disk_parts) > 1 else ''

                    # 多挂载点列表（从右往左解析，兼容 NFS 长路径/含空格）
                    disk_mounts = []
                    df_lines = disk_text.strip().splitlines()
                    for dl in df_lines:
                        dp = dl.split()
                        if len(dp) >= 6:
                            try:
                                mount = dp[-1]
                                use_pct = dp[-2]
                                avail = dp[-3]
                                used = dp[-4]
                                size = dp[-5]
                                filesystem = ' '.join(dp[:-5])
                                pct_val = int(use_pct.replace('%', ''))
                            except (ValueError, TypeError, IndexError):
                                continue
                            disk_mounts.append({
                                "filesystem": filesystem,
                                "size": size,
                                "used": used,
                                "avail": avail,
                                "use_pct": use_pct,
                                "use_pct_val": pct_val,
                                "mount": mount,
                                "fs_type": "",
                                "mount_source": "",
                                "mount_options": "",
                            })
                    result["disk_mounts"] = disk_mounts

                    # 根分区摘要（兼容旧字段）
                    fd_parts = diskroot_text.split('===FD===')
                    root_text = fd_parts[0]
                    fd_text = fd_parts[1] if len(fd_parts) > 1 else ''

                    if root_text.strip():
                        parts = root_text.strip().splitlines()[-1].split()
                        if len(parts) >= 6 and parts[-1] == "/" and re.fullmatch(r"[0-9]+%", parts[-2]):
                            result["disk_total"] = parts[-5]
                            result["disk_used"] = parts[-4]
                            result["disk_avail"] = parts[-3]
                            result["disk_use_pct"] = parts[-2]
                    if "disk_use_pct" not in result:
                        root_m = next((m for m in disk_mounts if m["mount"] == "/"), None)
                        if root_m is not None:
                            result["disk_total"] = root_m["size"]
                            result["disk_used"] = root_m["used"]
                            result["disk_avail"] = root_m["avail"]
                            result["disk_use_pct"] = root_m["use_pct"]

                    # FD
                    if fd_text.strip():
                        fd_val = fd_text.strip().splitlines()[0].strip()
                        count = _nonnegative_counter(fd_val)
                        if count is not None:
                            result["open_fds"] = count

    # ── 解析第二次 exec：进程列表 + 网络 ───────────────────────────────────
    if rc2 == 0 and out2:
        # 统一行尾符
        out2 = out2.replace('\r\n', '\n').replace('\r', '\n')

        # 分离进程数据和网络数据
        proc_section = ''
        net_section = ''
        if '===PROC===' in out2:
            proc_net_parts = out2.split('===NET===')
            proc_section = proc_net_parts[0].replace('===PROC===', '').strip()
            net_section = proc_net_parts[-1].strip() if len(proc_net_parts) > 1 else ''
        elif '===NET===' in out2:
            net_section = out2.split('===NET===')[-1].strip()

        # 解析 /proc 格式进程数据: pid|name|state|ppid|threads|utime|stime|cmd
        processes = []
        if proc_section:
            for line in proc_section.splitlines():
                line = line.strip()
                if not line or '|' not in line:
                    continue
                parts = line.split('|', 7)
                if len(parts) < 8:
                    continue
                pid, name, state, ppid, threads, utime, stime, cmd = parts
                # CPU ticks are cumulative, not an instantaneous usage rate.
                user_ticks, system_ticks = _nonnegative_counter(utime), _nonnegative_counter(stime)
                cpu_ticks = user_ticks + system_ticks if user_ticks is not None and system_ticks is not None else None
                thread_count = _nonnegative_counter(threads)
                processes.append({
                    "pid": pid,
                    "name": name,
                    "stat": state,
                    "ppid": ppid,
                    "threads": str(thread_count) if thread_count is not None else None,
                    "cpu_ticks": cpu_ticks,
                    "cmd": cmd[:120] if cmd else name,
                })
            # 按 CPU tick 数降序排列
            processes.sort(key=lambda p: (p['cpu_ticks'] is not None, p['cpu_ticks'] or 0), reverse=True)

        result["processes"] = processes
        if not processes:
            result["processes_error"] = f"进程数据为空 (proc_len={len(proc_section)})"

        # 存储网络原始数据供后续解析
        if net_section:
            result["_net_raw"] = net_section
    else:
        result["processes"] = []
        result["processes_error"] = f"容器内命令执行失败 (rc={rc2})" if rc2 != 0 else "无输出"

    # 网络（使用已提取的 _net_raw）
    net_output = result.pop('_net_raw', '')
    if net_output:
        net_ifaces = []
        for line in net_output.splitlines()[2:]:  # 跳过前两行标题
            line = line.strip()
            if not line or "lo:" in line:
                continue
            parts = line.split()
            if len(parts) >= 10:
                iface = parts[0].rstrip(":")
                try:
                    net_ifaces.append({
                        "iface": iface,
                        "rx_bytes": int(parts[1]),
                        "rx_packets": int(parts[2]),
                        "rx_errors": int(parts[3]),
                        "tx_bytes": int(parts[9]),
                        "tx_packets": int(parts[10]),
                        "tx_errors": int(parts[11]),
                    })
                except Exception:
                    pass
        result["network"] = net_ifaces

    # ── 解析第三次 exec：挂载详情 ──────────────────────────────────────────
    if result.get("disk_mounts") and rc3 == 0 and out3 and out3.strip():
        mount_details = {}
        for ml in out3.strip().splitlines():
            ml = ml.strip()
            if not ml:
                continue
            # mountinfo 格式: 36 35 0:40 / /code rw,relatime - nfs4 10.0.0.1:/data /code rw,noacl
            mi_match = re.match(
                r'^\d+\s+\d+\s+\d+:\d+\s+\S+\s+(\S+)\s+(\S+)\s+.*?-\s+(\S+)\s+(\S+)\s+(.*)',
                ml
            )
            if mi_match:
                mnt_point = mi_match.group(1)
                mount_details[mnt_point] = {
                    "fs_type": mi_match.group(3),
                    "source": mi_match.group(4),
                    "options": mi_match.group(2),
                }
                continue
            # mount 命令格式: source on /mnt type nfs (rw,addr=10.0.0.1)
            mt_match = re.match(r'^(\S+)\s+on\s+(\S+)\s+type\s+(\S+)\s+\((.+)\)', ml)
            if mt_match:
                mnt_point = mt_match.group(2)
                mount_details[mnt_point] = {
                    "fs_type": mt_match.group(3),
                    "source": mt_match.group(1),
                    "options": mt_match.group(4),
                }

        # 将挂载详情合并到 disk_mounts
        for dm in result["disk_mounts"]:
            detail = mount_details.get(dm["mount"])
            if detail:
                dm["fs_type"] = detail.get("fs_type", "")
                dm["mount_source"] = detail.get("source", "")
                dm["mount_options"] = detail.get("options", "")

    return result


def format_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds//60}m{seconds%60}s"
    if seconds < 86400:
        h = seconds // 3600
        m = (seconds % 3600) // 60
        return f"{h}h{m}m"
    d = seconds // 86400
    h = (seconds % 86400) // 3600
    return f"{d}d{h}h"


def bytes_to_human(b: int) -> str:
    if b < 1024:
        return f"{b}B"
    if b < 1024**2:
        return f"{b/1024:.1f}Ki"
    if b < 1024**3:
        return f"{b/1024**2:.1f}Mi"
    return f"{b/1024**3:.2f}Gi"


# ── 综合采集入口 ────────────────────────────────────────────────────────────────

def current_events(events, uid):
    return [event for event in events if (event.get("involvedObject") or {}).get("uid") == uid]


def collect_pod_snapshot(runner: KubectlRunner, ns: str, pod: str,
                         container: str = "", *, pod_json=None) -> dict:
    """
    完整采集 Pod 监控快照，返回标准化数据结构
    用于首次加载 + 定期轮询
    优化：并发执行 kubectl 调用，合并容器内 exec 命令
    """
    import concurrent.futures
    # Keep the collection timestamp timezone-aware, including cached responses.
    ts = datetime.now().astimezone().isoformat()

    # 1. Pod JSON（必须先获取，确定 target_container）
    if pod_json is None:
        pod_json = runner.get_pod_json(ns, pod)
    if pod_json is None:
        return {"error": "Pod 不存在或无法访问", "timestamp": ts}

    pod_info = parse_pod_info(pod_json)

    # 确定要监控的容器
    target_container = container
    if not target_container and pod_info["containers"]:
        target_container = pod_info["containers"][0]["name"]

    # 2. 并发采集 top metrics / 容器内部指标 / 事件
    top_metrics = {}
    container_metrics = {}
    events = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        future_top = executor.submit(runner.get_pod_metrics, ns, pod)
        future_events = executor.submit(runner.get_pod_events, ns, pod)

        # 容器内部指标仅 Running 状态才采集
        future_metrics = None
        if pod_info["phase"] == "Running":
            future_metrics = executor.submit(
                collect_container_metrics, runner, ns, pod, target_container)

        top_raw = future_top.result()
        if top_raw:
            top_metrics = parse_top_metrics(top_raw["cpu_raw"] + " " + top_raw["memory_raw"])

            top_metrics = _pod_usage(top_metrics, pod_json)
        events_error = ""
        try:
            events = future_events.result()
        except OSError:
            events_error = "事件读取失败，请检查集群连接与事件读取权限后刷新"
        uid = pod_json.get("metadata", {}).get("uid")
        if uid:
            events = current_events(events, uid)

        if future_metrics:
            container_metrics = future_metrics.result()

    return {
        "timestamp": ts,
        "pod_info": pod_info,
        "pod_json": pod_json,
        "top_metrics": top_metrics,
        "container_metrics": container_metrics,
        "processes": container_metrics.get("processes", []),  # 顶层兼容：前端 renderProcs 优先读 snap.processes
        "processes_error": container_metrics.get("processes_error", "" if container_metrics.get("processes") else ("Pod 未 Running，跳过容器内采集" if pod_info.get("phase") != "Running" else "")),
        "events": events[:20],
        "events_error": events_error,
        "target_container": target_container,
    }


# ── 后台轮询（存入历史缓冲）──────────────────────────────────────────────────────

_poll_threads = {}  # type: Dict[str, threading.Thread]  # key -> thread
_poll_stop = {}     # type: Dict[str, threading.Event]  # key -> stop event
_poll_lock = threading.Lock()
_poll_log = logging.getLogger(__name__)


@dataclass
class _Subscription:
    identity: Optional[tuple]
    guard: Optional[Callable[[], dict]]
    expires: float

    def matches(self, uid, container_id):
        return ((not uid or bool(self.identity and uid == self.identity[0]))
                and (not container_id or bool(self.identity and container_id == self.identity[2])))


_poll_subscribers = {}
_POLL_LEASE_SECONDS = 90


def renew_metrics_polling(cluster, ns, pod, subscriber, *, uid="", container_id=""):
    """Heartbeat from a visible history tab. Never start a worker on a late read."""
    key = f"{cluster}/{ns}/{pod}"
    with _poll_lock:
        subscribers = _poll_subscribers.get(key, {})
        member = subscribers.get(subscriber)
        if (not member or _poll_stop[key].is_set() or member.expires <= time.monotonic()
                or not member.matches(uid, container_id)):
            return False
        member.expires = _subscriber_deadline(subscriber)
        return True


def _subscriber_deadline(subscriber):
    return time.monotonic() + _POLL_LEASE_SECONDS if subscriber and subscriber[1] else float("inf")


def _instance_set(obj):
    return (obj["metadata"]["uid"], frozenset(
        (c.get("name"), c.get("containerID"), c.get("restartCount"))
        for c in obj.get("status", {}).get("containerStatuses", [])
    ))


def start_metrics_polling(runner: KubectlRunner, cluster: str, ns: str, pod: str,
                          container: str = "", *, guard=None, identity=None, subscriber=None):
    key = f"{cluster}/{ns}/{pod}"
    stop_event = threading.Event()
    membership = _Subscription(identity, guard, _subscriber_deadline(subscriber))

    def checked_pod():
        # A shared sample needs one live, authorized subscriber. Never hold the lock during kubectl.
        while True:
            with _poll_lock:
                if stop_event.is_set() or _poll_stop.get(key) is not stop_event:
                    return None
                members = _poll_subscribers[key]
                now = time.monotonic()
                for owner in [owner for owner, m in members.items() if m.expires <= now]:
                    del members[owner]
                if not members:
                    stop_event.set()
                    return None
                owner, member = next(iter(members.items()))
            try:
                obj = member.guard() if member.guard else None
            except Exception:
                with _poll_lock:
                    if members.get(owner) is member:
                        del members[owner]
                continue
            with _poll_lock:
                if members.get(owner) is member:
                    return obj

    def _poll():
        try:
            while not stop_event.is_set():
                obj = checked_pod()
                if stop_event.is_set():
                    break
                try:
                    point = _poll_point(runner, ns, pod, pod_json=obj)
                except Exception:
                    _poll_log.warning("metrics collection failed: %s", key)
                else:
                    after = checked_pod()
                    with _poll_lock:
                        if stop_event.is_set() or _poll_stop.get(key) is not stop_event:
                            break
                        # Skip samples crossing a restart, but keep the normal polling interval.
                        if not obj or not after or _instance_set(obj) == _instance_set(after):
                            with _metrics_lock:
                                _metrics_history.setdefault(key, deque(maxlen=MAX_HISTORY)).append(point)
                stop_event.wait(POLL_INTERVAL)
        except Exception:
            _poll_log.warning("metrics polling stopped, target check failed: %s", key)
        finally:
            with _poll_lock:
                if _poll_stop.get(key) is stop_event:
                    _poll_threads.pop(key, None)
                    _poll_stop.pop(key, None)
                    _poll_subscribers.pop(key, None)

    with _poll_lock:
        old = _poll_stop.get(key)
        if old and not old.is_set():
            members = _poll_subscribers[key]
            existing = next(iter(members.values())).identity if members else None
            if existing == identity or (existing and identity and existing[0] == identity[0]):
                members[subscriber] = membership
                return False
            old.set()
        thread = threading.Thread(target=_poll, daemon=True, name=f"poll-{key}")
        _poll_stop[key] = stop_event
        _poll_threads[key] = thread
        _poll_subscribers[key] = {subscriber: membership}
        try:
            thread.start()
        except Exception:
            _poll_stop.pop(key)
            _poll_threads.pop(key)
            _poll_subscribers.pop(key)
            raise
    return True


def stop_metrics_polling(cluster: str, ns: str, pod: str, *, uid="", container_id="", subscriber=None):
    key = f"{cluster}/{ns}/{pod}"
    with _poll_lock:
        members = _poll_subscribers.get(key, {})
        if subscriber is not None or uid or container_id:
            if subscriber not in members or not members[subscriber].matches(uid, container_id):
                return
            del members[subscriber]
            if members:
                return
        stop_event = _poll_stop.get(key)
        thread = _poll_threads.get(key)
        if stop_event:
            stop_event.set()
    if thread and thread.is_alive():
        thread.join(timeout=2)


def stop_all_metrics_polling():
    with _poll_lock:
        events = list(_poll_stop.values())
        threads = list(_poll_threads.values())
        for stop_event in events:
            stop_event.set()
    for thread in threads:
        if thread and thread.is_alive():
            thread.join(timeout=2)


def get_metrics_history(cluster: str, ns: str, pod: str, *, uid=None, container_id=""):
    key = f"{cluster}/{ns}/{pod}"
    with _metrics_lock:
        return [{k: point.get(k) for k in ("ts", "cpu_m", "mem_bytes", "cpu_raw", "mem_raw")}
                for point in _metrics_history.get(key, [])
                if (uid is None or point.get("pod_info", {}).get("uid") == uid)
                and (not container_id or any(c.get("containerID") == container_id
                                             for c in point.get("pod_info", {}).get("containers", [])))]
