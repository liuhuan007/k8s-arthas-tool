"""
Arthas Agent 管理 - Pod 内 Arthas 启动/检测
"""
import json
import logging
import shlex
import time
from typing import Tuple, Optional

log = logging.getLogger(__name__)

# 默认配置
ARTHAS_DEFAULT_JAR = "/app/arthas/arthas-boot.jar"
ARTHAS_HTTP_PORT = 8563
ARTHAS_TELNET_PORT = 3658


class ArthasAgentManager:
    """
    负责在 Pod 内启动 / 检测 Arthas agent。
    仅与 Pod 内部交互，不感知本地端口。
    """

    def __init__(self, executor, target):
        self.ex = executor
        self.t = target
        self._pid: Optional[int] = None

    def _exec(self, cmd: str, timeout: int = 30):
        return self.ex.exec_pod(
            self.t.namespace, self.t.pod_name, self.t.container, cmd, timeout)

    # ── Java PID discovery ────────────────────────────────────────────────────

    def find_java_pid(self, force: bool = False) -> Optional[int]:
        """Reuse a pinned Java PID or require exactly one unambiguous candidate."""
        if self._pid and not force:
            rc, name, _ = self._exec(f"cat /proc/{int(self._pid)}/comm", timeout=3)
            if rc == 0 and name.strip().startswith("java"):
                return self._pid
            log.warning("Selected Java PID %d is unavailable", self._pid)
            return None

        rc, out, _ = self._exec(
            "jps -l 2>/dev/null || ps -eo pid,comm 2>/dev/null | awk '$2 == \"java\"'")
        if rc != 0 or not out.strip():
            return None

        skip_keywords = ["arthas", "arthas-boot", "Jps", "jps"]
        candidates = set()
        for line in out.strip().splitlines():
            parts = line.strip().split(None, 1)
            if not parts or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            desc = parts[1].lower() if len(parts) > 1 else ""
            if any(k.lower() in desc for k in skip_keywords):
                continue
            candidates.add(pid)
        if len(candidates) != 1:
            return None
        self._pid = candidates.pop()
        return self._pid

    # ── Arthas agent check / start ────────────────────────────────────────────

    def http_owner_pid(self) -> Optional[int]:
        owner = self.http_owner_identity()
        return owner[0] if owner else None

    def http_owner_identity(self) -> Optional[Tuple[int, int]]:
        """Read listener ownership and process start ticks in the same kubectl exec."""
        port_hex = f"{int(self.t.arthas_http_port):04X}"
        cmd = (
            "for inode in $(awk '$4 == \"0A\" && $2 ~ /:" + port_hex +
            "$/ {print $10}' /proc/net/tcp /proc/net/tcp6 2>/dev/null); do "
            "for p in /proc/[0-9]*; do "
            "read -r name < \"$p/comm\" || continue; "
            "case \"$name\" in java*) ;; *) continue;; esac; "
            "if ls -l \"$p/fd\" 2>/dev/null | grep -Fq \"socket:[$inode]\"; then "
            "cat \"$p/stat\" || exit 1; fi; "
            "done; done; true"
        )
        rc, out, _ = self._exec(cmd, timeout=8)
        if rc:
            return None
        owners = set()
        for line in out.splitlines():
            # /proc/PID/stat field 2 can contain whitespace and closing parentheses.
            head, sep, tail = line.rpartition(")")
            pid, opening, _ = head.partition(" (")
            fields = tail.split()
            if (not sep or not opening or not pid.isdigit() or int(pid) <= 0
                    or len(fields) < 20 or not fields[19].isdigit() or int(fields[19]) <= 0):
                return None
            owners.add((int(pid), int(fields[19])))
        return owners.pop() if len(owners) == 1 else None

    def _http_reachable(self) -> bool:
        """Check the same version command as the port-forward client."""
        payload = json.dumps({"action": "exec", "command": "version"})
        rc, out, _ = self._exec(
            f"curl -sf --max-time 3 -H 'Content-Type: application/json' -d {shlex.quote(payload)} "
            f"http://127.0.0.1:{int(self.t.arthas_http_port)}/api", timeout=6)
        if rc:
            return False
        try:
            from .arthas_client import command_result
            return command_result(json.loads(out)).get("state") == "SUCCEEDED"
        except (ValueError, TypeError):
            return False

    def _attach_in_progress(self) -> bool:
        """A launcher may belong to another session. Never terminate it on a failed ping."""
        rc, out, _ = self._exec(
            r"""for p in /proc/[0-9]*; do
                read -r name < "$p/comm" || continue
                case "$name" in java*) ;; *) continue;; esac
                if tr '\000' '\n' < "$p/cmdline" 2>/dev/null | grep -Eq '(^|/)arthas-boot(.*)\.jar$'; then
                    echo busy; break
                fi
            done""", timeout=8)
        return rc != 0 or bool(out.strip())

    def _resolve_jar(self) -> bool:
        """确认 JAR 路径可用；找不到时按优先级探测备选路径"""
        rc, _, _ = self._exec(f"test -f {shlex.quote(self.t.arthas_jar)}", timeout=5)
        if rc == 0:
            return True
        for fallback in [
            "/app/arthas/arthas-boot.jar",
            "/opt/arthas/arthas-boot.jar",
            "/arthas/arthas-boot.jar",
            "/home/admin/arthas-boot.jar",
            "/root/arthas/arthas-boot.jar",
        ]:
            rc2, _, _ = self._exec(f"test -f '{fallback}'", timeout=5)
            if rc2 == 0:
                log.info("Auto-detected Arthas JAR: %s", fallback)
                self.t.arthas_jar = fallback
                return True
        log.warning("未找到 Arthas JAR: %s，请使用工具链分发", self.t.arthas_jar)
        return False

    def _detect_mcp_support(self, http_port: int) -> str:
        """检测当前 Arthas 是否支持 MCP，如果支持则返回启动参数"""
        # 简单策略：始终尝试启用 MCP 端点
        # Arthas < 4.1.8 会忽略未知 -D 参数，不会影响启动
        # Arthas >= 4.1.8 会自动在 HTTP 端口上暴露 /mcp 路径
        return f" -Darthas.mcpEndpoint=/mcp"

    def _check_mcp_available(self, http_port: int) -> bool:
        """检查 Pod 内 Arthas MCP 端点是否可用"""
        rc, out, _ = self._exec(
            f"curl -sf --max-time 3 http://127.0.0.1:{http_port}/mcp "
            f"-o /dev/null -w '%{{http_code}}' 2>/dev/null",
            timeout=6,
        )
        return rc == 0 and out.strip() in ("200", "400", "404")

    def ensure_agent_running(self) -> Tuple[bool, str]:
        """确保 Arthas agent 在 Pod 内运行"""
        port = self.t.arthas_http_port

        # 情况 A: HTTP 已响应 — Arthas agent 在运行
        # 注意：Arthas boot 进程启动后会 attach 到目标 JVM，然后 boot 进程退出。
        # 此时 HTTP API 由 JVM 内的 Arthas agent 线程提供，不再有独立的 arthas-boot 进程。
        # 所以找不到 arthas-boot PID 是正常的，不应视为 zombie。
        if self._http_reachable():
            log.info("[Agent Reuse] HTTP reachable on port %s, Arthas agent is alive", port)
            owner = self.http_owner_pid()
            if not owner or (self._pid and owner != self._pid):
                return False, "Arthas 监听进程与所选 JVM 不一致或无法核实"
            self._pid = owner
            return True, f"Arthas 已在运行，直接复用 (port {port}, pid {self._pid})"

        if self.http_owner_pid() or self._attach_in_progress():
            return False, "检测到已有 Arthas 监听或挂载进程，请核实状态后再试"

        # 情况 C: 找目标 Java PID
        pid = self.find_java_pid()
        if not pid:
            return False, "未找到唯一 Java 进程，请确认 JVM 已启动并明确选择 PID"

        # 情况 D: 确认 JAR
        if not self._resolve_jar():
            return False, (
                f"Arthas JAR 不存在: {self.t.arthas_jar}\n"
                "请在左侧配置正确路径，或在 Pod 内安装 Arthas:\n"
                "  curl -Lo /app/arthas/arthas-boot.jar "
                "https://arthas.aliyun.com/arthas-boot.jar"
            )

        # 情况 E: 启动
        # 检查是否支持 MCP（Arthas 4.1.8+），通过探测是否有 mcpEndpoint 配置项
        mcp_config = self._detect_mcp_support(port)
        start_cmd = (
            f"nohup java"
            f" -Xmx128m -Xms64m"  # ✅ 关键修复: 限制 Arthas 内存,防止 OOM
            f" -XX:+UseSerialGC"  # 使用轻量级 GC
            f" -Darthas.httpPort={port}"
            f" -Darthas.telnetPort={self.t.arthas_telnet_port}"
            f" -Darthas.ip=127.0.0.1"
            f"{mcp_config}"
            f" -jar {shlex.quote(self.t.arthas_jar)}"
            f" {pid}"
            f" > /tmp/arthas_start.log 2>&1 </dev/null &"
            f" echo started_pid=$!"
        )
        log.info("[Arthas Start] 执行启动命令: %s", start_cmd)
        rc_s, out_s, err_s = self._exec(start_cmd, timeout=15)
        if rc_s:
            return False, f"Arthas 启动命令失败 (rc={rc_s})"

        # 轮询等待 HTTP 就绪（max 40s）
        log.info("[Arthas Start] 开始轮询 HTTP 就绪...")
        for i in range(40):
            time.sleep(1)
            if self._http_reachable():
                if self.http_owner_pid() != pid:
                    return False, "无法确认监听进程属于所选 JVM"
                log.info("[Arthas Start] HTTP 就绪,耗时 %ds", i+1)
                # ✅ 关键修复: 保存 java_pid
                self._pid = pid
                msg = f"Arthas 启动成功 (target PID={pid}, 耗时 {i+1}s)"
                return True, msg
            if (i + 1) % 10 == 0:
                log.info("[Arthas Start] 等待中... %ds/40s", i+1)

        _, log_tail, _ = self._exec(
            "tail -25 /tmp/arthas_start.log 2>/dev/null", timeout=5)
        log.error("[Arthas Start] 启动超时,日志:\n%s", log_tail[:600])
        return False, (
            f"Arthas 启动超时（40s）\n"
            f"JAR: {self.t.arthas_jar}  target PID: {pid}\n"
            f"启动日志:\n{log_tail[:600]}"
        )
