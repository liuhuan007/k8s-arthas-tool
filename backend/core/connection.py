"""
Arthas 连接管理 - 整合 Agent、Port-Forward、HTTP Client

架构：
  PodConnection (基础层)
    └─ ArthasConnection (扩展层)
"""
import logging
from contextlib import contextmanager
import socket
import subprocess
import threading
from typing import Optional, Tuple, Callable

from .connection_state import ConnectionState


log = logging.getLogger(__name__)


def _await_forward(proc, port, remote, timeout=15):
    """Require our kubectl to confirm the exact IPv4 binding, then keep draining stdout."""
    if proc.stdout is None:
        return False
    expected = f"Forwarding from 127.0.0.1:{port} -> {remote}".encode("ascii")
    ready = threading.Event()
    finished = threading.Event()

    def drain():
        try:
            with proc.stdout as stream:
                for line in stream:
                    if line.strip() == expected:
                        ready.set()
                        finished.set()
        except OSError:
            log.debug("Port-forward output pipe closed")
        finally:
            finished.set()

    threading.Thread(target=drain, name=f"forward-{port}", daemon=True).start()
    return finished.wait(timeout) and ready.is_set() and proc.poll() is None


# ── Structured error helpers ───────────────────────────────────────────────

def _rbac_error(msg: str) -> dict:
    return {
        "error_code": "KUBECTL_RBAC_DENIED",
        "message": msg,
        "suggestion": "请确认当前账号具有该 Pod 的 exec 权限，或联系集群管理员配置 RBAC 规则（verbs: ['create'], resources: ['pods/exec']）。",
        "details": msg,
    }


def _java_pid_error(msg: str) -> dict:
    return {
        "error_code": "JAVA_PID_NOT_FOUND",
        "message": msg,
        "suggestion": "请确认 Pod 内已启动 Java 进程，或使用 /api/check 接口查看可用进程列表。",
        "details": msg,
    }


def _jar_missing_error(msg: str, jar_path: str = "") -> dict:
    return {
        "error_code": "ARTHAS_JAR_MISSING",
        "message": msg,
        "suggestion": "请在左侧配置正确路径，或在 Pod 内安装 Arthas: curl -Lo /app/arthas/arthas-boot.jar https://arthas.aliyun.com/arthas-boot.jar",
        "details": f"JAR path: {jar_path}" if jar_path else msg,
    }


def _agent_start_error(msg: str) -> dict:
    return {
        "error_code": "ARTHAS_START_FAILED",
        "message": msg,
        "suggestion": "请检查启动日志 /tmp/arthas_start.log，确认 JVM 参数兼容性或尝试手动启动。",
        "details": msg,
    }


def _port_forward_error(msg: str) -> dict:
    return {
        "error_code": "ARTHAS_PORT_FORWARD_FAILED",
        "message": msg,
        "suggestion": "请检查本地 kubectl 权限和网络连通性，或尝试更换本地端口范围。",
        "details": msg,
    }


def _http_timeout_error(msg: str) -> dict:
    return {
        "error_code": "ARTHAS_HTTP_TIMEOUT",
        "message": msg,
        "suggestion": "Arthas 启动后 HTTP 服务未就绪，请检查 Pod 内 /tmp/arthas_start.log 或增大超时时间重试。",
        "details": msg,
    }


def _generic_error(msg: str) -> dict:
    return {
        "error_code": "UNKNOWN_ERROR",
        "message": msg,
        "suggestion": "请检查网络连接和集群状态后重试。",
        "details": msg,
    }

# 端口分配起始值
PF_BASE_PORT = 32000
PF_MAX_PORT = 32767  # IANA dynamic/private ports upper bound


class ArthasConnection:
    """
    管理单个 Pod 的完整 Arthas 连接:
      1. Pod 连接验证（PodConnection 能力）
      2. ArthasAgentManager → 确保 Pod 内 agent 运行
      3. kubectl port-forward → 本地端口
      4. ArthasHttpClient   → HTTP API 可用
    
    注意：
      为了保持向后兼容，ArthasConnection 不直接继承 PodConnection，
      而是组合使用 PodConnection 实例。
      这样可以在不破坏现有 API 的情况下实现双层连接架构。
    """

    _port_allocator = None  # 延迟初始化：由 get_port_allocator() 设置

    def __init__(self, executor, target, state_manager=None):
        from .arthas_agent import ArthasAgentManager
        from .arthas_client import ArthasHttpClient
        from .pod_connection import PodConnection

        self.executor = executor
        self.target = target
        
        # ✅ 关键修复: 接入 ConnectionStateManager
        self.state_manager = state_manager
        self.connection_id = None  # 由外部设置
        
        # 创建底层 Pod 连接
        self.pod_conn = PodConnection(executor, target)
        
        # Arthas 相关组件
        self.agent_mgr = ArthasAgentManager(executor, target)
        self.client: Optional[ArthasHttpClient] = None
        self.http_client = None  # 兼容旧代码
        self._pf_proc: Optional[subprocess.Popen] = None
        self.local_port: int = 0
        self.java_pid: Optional[int] = None
        self._bound_jvm = None
        self._transport_lock = threading.RLock()
        self.arthas_version: Optional[str] = None  # Arthas 版本号
        self.arthas_address: Optional[str] = None   # Arthas HTTP 地址
        
        # 连接状态标记
        self._pod_connected = False  # Pod 连接是否成功
        self._arthas_ready = False   # Arthas 是否就绪
        self._on_state_change: Optional[Callable[[ConnectionState, str], None]] = None
        self._managed_by_pool = False  # 由 ConnectionPool 管理时跳过直接 state_manager 同步

    # ── Port allocation ────────────────────────────────────────────────────────

    @classmethod
    def _get_allocator(cls):
        """获取端口分配器（延迟初始化）"""
        if cls._port_allocator is None:
            from .port_allocator import get_port_allocator
            cls._port_allocator = get_port_allocator()
        return cls._port_allocator

    @classmethod
    def _alloc_port(cls) -> int:
        """分配端口，委托给 PortAllocator"""
        return cls._get_allocator().acquire()

    @classmethod
    def _release_port(cls, port: int):
        """释放端口，委托给 PortAllocator"""
        cls._get_allocator().release(port)

    # ── Port-forward helpers ───────────────────────────────────────────────────

    def _stop_port_forward(self):
        if self._pf_proc:
            proc = self._pf_proc
            self._pf_proc = None  # 先置空防止重入
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                # 超时后强制杀死
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                    log.warning("port-forward process killed after timeout")
                except Exception as e:
                    log.warning("port-forward kill failed: %s", e)
            except Exception as e:
                log.warning("port-forward terminate failed: %s", e)

    def _start_port_forward(self) -> Tuple[bool, str]:
        self._drop_transport()
        self.local_port = self._alloc_port()
        port = self.local_port
        remote = self.target.arthas_http_port

        def abort(reason):
            self._drop_transport()
            return False, f"port-forward 本地端口 {port} {reason}"

        try:
            proc = self.executor.start_port_forward(
                self.target.namespace, self.target.pod_name, port, remote)
            self._pf_proc = proc
            if proc.poll() is not None:
                if proc.stdout is not None:
                    proc.stdout.close()
                return abort("进程已退出，请检查端口占用和权限")
            if not _await_forward(proc, port, remote):
                return abort("未收到 kubectl 监听确认，请检查转发权限和端口占用")
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                if proc.poll() is not None:
                    return abort("进程已退出，拒绝复用其他监听者")
            return True, f"port-forward 就绪: 本地:{port} → Pod:{remote}"
        except (OSError, subprocess.SubprocessError, RuntimeError):
            log.warning("Failed to establish port-forward on %s", port, exc_info=True)
            return abort("启动或连接失败，请检查 kubectl 及端口占用")

    def _notify_state_change(self, state: ConnectionState, message: str):
        """Notify state change through ConnectionStateManager and callback.

        状态同步策略（避免双重写入）：
          - 独立模式（_managed_by_pool=False）：直接写入 state_manager
          - 池管理模式（_managed_by_pool=True）：只通知回调，
            ConnectionPool.update_state() 负责同步到 state_manager
        """
        # 池管理模式：跳过 state_manager，由 ConnectionPool.update_state() 统一处理
        if self._managed_by_pool:
            if self._on_state_change is not None:
                try:
                    self._on_state_change(state, message)
                except Exception as e:
                    log.debug("state change callback error: %s", e)
            return

        # 独立模式：直接写入 state_manager
        if self.state_manager and self.connection_id:
            try:
                # 获取当前状态
                current_info = self.state_manager.get_connection_state(self.connection_id)
                current_state = current_info.get("state", ConnectionState.DISCONNECTED)
                
                # 从 connection_id 解析 user_id (格式: cluster/ns/pod@u{user_id})
                user_id = None
                if "@u" in self.connection_id:
                    try:
                        user_id = int(self.connection_id.split("@u")[-1])
                    except (ValueError, IndexError):
                        pass
                
                # 通过状态管理器执行转换
                success = self.state_manager.transition_state(
                    self.connection_id,
                    current_state,
                    state,
                    message=message,
                    user_id=user_id
                )
                if not success:
                    log.warning("State transition rejected by manager: %s -> %s", 
                               current_state.value, state.value)
            except Exception as e:
                log.error("State manager transition error: %s", e, exc_info=True)
        
        # 保持向后兼容: 调用旧版回调
        if self._on_state_change is not None:
            try:
                self._on_state_change(state, message)
            except Exception as e:
                log.debug("state change callback error: %s", e)

    # ── Public API ─────────────────────────────────────────────────────────────
    
    def connect_pod(self, timeout: int = 10) -> Tuple[bool, str]:
        """
        第一步：仅建立 Pod 连接（不启动 Arthas）
        
        返回:
            (success, message)  — 失败时 message 为结构化 dict
        """
        ok, msg = self.pod_conn.connect(timeout)
        if ok:
            self._pod_connected = True
            return True, msg
        # Map Pod connection failures to structured errors
        lowered = msg.lower() if msg else ""
        if any(k in lowered for k in ("forbidden", "rbac", "permission denied", "unauthorized", "access denied")):
            return False, _rbac_error(msg)
        return False, _generic_error(msg)
    
    def connect_arthas(self, timeout: int = 30, _reinstall_retries: int = 0) -> Tuple[bool, str]:
        with self._transport_lock:
            if self._bound_jvm is not None:
                if self.ensure_jvm_transport():
                    return True, f"Arthas 已就绪 (port {self.local_port})"
                return False, _generic_error("目标 JVM 已变化或连接不可用，请重新选择目标")
            return self._attach_arthas(timeout)

    def _jvm_identity(self):
        """Pod UID + PID + kernel start ticks distinguish restarts and PID reuse."""
        try:
            pid = int(self.java_pid or 0)
            if pid <= 0:
                return None
            pod = self.executor.get_pod_json(self.target.namespace, self.target.pod_name)
            meta = pod.get("metadata", {})
            uid = meta.get("uid")
            if (not uid or meta.get("deletionTimestamp") or meta.get("name") != self.target.pod_name
                    or meta.get("namespace") != self.target.namespace
                    or pod.get("status", {}).get("phase") != "Running"):
                return None
            owner = self.agent_mgr.http_owner_identity()
            if not owner or owner[0] != pid:
                return None
            return uid, pid, owner[1]
        except Exception:
            log.warning("Unable to verify current JVM identity")
            return None

    def profiler_identity(self):
        with self._transport_lock:
            if not self._bound_jvm:
                return None
            uid, pid, started = self._bound_jvm
            return {"pod_uid": uid, "pid": pid, "start_ticks": started,
                    "container": self.target.container}

    def matches_profiler_identity(self, identity):
        with self._transport_lock:
            return bool(identity and self.profiler_identity() == identity
                        and self._jvm_identity() == self._bound_jvm)

    @contextmanager
    def pinned_sampling_transport(self, client, identity):
        """Serialize a sampling command with disconnect. Never reconnect a writer."""
        with self._transport_lock:
            if (not identity or self.client is not client or not self.matches_profiler_identity(identity)
                    or not self._pf_proc or self._pf_proc.poll() is not None):
                raise RuntimeError("sampling_transport_changed")
            yield

    @contextmanager
    def verified_profiler_client(self, identity):
        """Hold the connection stable across a read-only probe, checking both ends."""
        with self._transport_lock:
            if (not identity or self.profiler_identity() != identity
                    or not self.ensure_jvm_transport(identity["pod_uid"])):
                yield None
                return
            client = self.client
            yield client
            if (self.client is not client or self._jvm_identity() != self._bound_jvm
                    or not self._pf_proc or self._pf_proc.poll() is not None):
                raise RuntimeError("sampling_target_changed")

    def ensure_jvm_transport(self, expected_uid=None):
        """Only restore the local tunnel. Never reattach or replay commands."""
        from .arthas_client import ArthasHttpClient
        with self._transport_lock:
            if not self._bound_jvm or (expected_uid and self._bound_jvm[0] != expected_uid):
                return False
            if self._jvm_identity() != self._bound_jvm:
                self._drop_transport()
                return False
            if self._transport_ready():
                return True
            self._drop_transport()
            try:
                ok, _ = self._start_port_forward()
                if ok:
                    client = ArthasHttpClient(self.local_port)
                    if (client.ping(retries=2, delay=0.25) and self._jvm_identity() == self._bound_jvm
                            and self._pf_proc.poll() is None):
                        self.client = self.http_client = client
                        self.arthas_address = f"http://127.0.0.1:{self.local_port}"
                        self._arthas_ready = True
                        return True
            except Exception:
                log.warning("Arthas tunnel recovery failed", exc_info=True)
            self._drop_transport()
            return False

    def _drop_transport(self):
        self._stop_port_forward()
        if self.local_port:
            self._release_port(self.local_port)
        self.local_port = 0
        self.client = self.http_client = None
        self.arthas_address = ""
        self._arthas_ready = False

    def _attach_arthas(self, timeout):
        """
        第二步：启动 Arthas 诊断环境

        前提：Pod 连接已成功建立

        Args:
            timeout: 总超时时间（秒）

        返回:
            (success, message)  — 失败时 message 为结构化 dict
        """
        if not self._pod_connected:
            return False, _generic_error("Pod 连接未建立，请先调用 connect_pod()")

        if self._pf_proc or self.client:
            self._drop_transport()

        # Step 1: 确保 agent 在 Pod 内运行
        self._notify_state_change(ConnectionState.START_AGENT, "Starting Arthas agent in Pod")
        ok, agent_msg = self.agent_mgr.ensure_agent_running()
        if not ok:
            if agent_msg == "REINSTALL_NEEDED":
                self._drop_transport()
                self._notify_state_change(ConnectionState.FAILED, "Arthas port occupied")
                return False, _generic_error("Arthas 端口被占用，请核对目标 JVM 和端口后重试")
            if "JAR" in agent_msg or "jar" in agent_msg:
                self._notify_state_change(ConnectionState.NEED_JAR, agent_msg)
                err = _jar_missing_error(agent_msg, getattr(self.target, 'arthas_jar', ''))
            elif "未找到 Java" in agent_msg or "Java PID" in agent_msg or "java" in agent_msg.lower() and "未找到" in agent_msg:
                err = _java_pid_error(agent_msg)
            elif "超时" in agent_msg:
                err = _agent_start_error(agent_msg)
            else:
                err = _generic_error(agent_msg)
            self._notify_state_change(ConnectionState.FAILED, f"Agent start failed: {agent_msg}")
            return False, err
        self.java_pid = self.agent_mgr._pid
        log.info("Agent ready: %s", agent_msg)

        initial_identity = self._jvm_identity()
        if not initial_identity:
            self._notify_state_change(ConnectionState.FAILED, "无法核实目标 JVM")
            return False, _generic_error("无法核实 Pod UID、JVM PID 或进程启动时间")

        # Step 2: 建立 port-forward
        self._notify_state_change(ConnectionState.PORT_FORWARD, "Setting up kubectl port-forward")
        ok, pf_msg = self._start_port_forward()
        if not ok:
            self._notify_state_change(ConnectionState.FAILED, f"Port-forward failed: {pf_msg}")
            return False, _port_forward_error(pf_msg)
        log.info("Port-forward: %s", pf_msg)

        # Step 3: 等待 HTTP API 就绪
        self._notify_state_change(ConnectionState.PING_HTTP, "Pinging Arthas HTTP API")
        from .arthas_client import ArthasHttpClient
        client = ArthasHttpClient(self.local_port)
        if client.ping(retries=8, delay=2.0) and self._pf_proc.poll() is None:
            version = client.fetch_version()
            if self._jvm_identity() != initial_identity or self._pf_proc.poll() is not None:
                self._drop_transport()
                self._notify_state_change(ConnectionState.FAILED, "转发期间目标 JVM 已变化")
                return False, _generic_error("转发期间目标 JVM 已变化或连接中断，请重新选择目标")
            self._bound_jvm = initial_identity
            self.client = client
            self.http_client = client  # 兼容
            self.arthas_address = f"http://127.0.0.1:{self.local_port}"
            # Step 4: 获取 Arthas 版本信息
            self.arthas_version = version
            version_suffix = f"  Arthas {self.arthas_version}" if self.arthas_version else ""

            self._arthas_ready = True
            self._notify_state_change(ConnectionState.READY, f"Arthas ready (port {self.local_port})")
            return True, f"Arthas 诊断环境就绪{version_suffix} (port {self.local_port}, pid {self.java_pid})"
        else:
            self._stop_port_forward()
            self._release_port(self.local_port)
            self.local_port = 0
            self._notify_state_change(ConnectionState.RETRY_PING, "HTTP ping failed, will retry")
            self._notify_state_change(ConnectionState.FAILED, "Arthas HTTP API 未响应")
            return False, _http_timeout_error("Arthas HTTP API 未响应")
    
    def connect(
        self,
        timeout: int = 30,
        on_state_change: Optional[Callable[[ConnectionState, str], None]] = None,
    ) -> Tuple[bool, str]:
        """
        建立完整的 Arthas 连接（向后兼容）

        内部调用：connect_pod() + connect_arthas()

        Args:
            timeout: 总超时时间（秒）
            on_state_change: 可选的状态变更回调

        返回:
            (success, message)  — 失败时 message 为结构化 dict
        """
        self._on_state_change = on_state_change

        # 第一步：Pod 连接
        self._notify_state_change(ConnectionState.POD_SELECTED, "Pod selected, beginning connection")
        ok, msg = self.connect_pod(timeout=10)
        if not ok:
            self._notify_state_change(ConnectionState.FAILED, f"Pod connection failed: {msg}")
            return False, msg
        self._notify_state_change(ConnectionState.POD_CHECKED, "Pod connectivity verified")

        # 第二步：Arthas 连接
        return self.connect_arthas(timeout=timeout - 10)

    def is_alive(self) -> bool:
        with self._transport_lock:
            if self._transport_ready():
                return True
            return self.ensure_jvm_transport() if self._bound_jvm else False

    def _transport_ready(self) -> bool:
        """检查 Arthas 连接是否存活"""
        if not self._arthas_ready:
            return False
        if not self.client:
            return False
        # ✅ 关键修复: 验证 port-forward 进程存活
        if not self._pf_proc or self._pf_proc.poll() is not None:
            log.warning("is_alive: port-forward process exited")
            self._arthas_ready = False
            return False
        try:
            return self.client.ping(retries=1, delay=0) and self._pf_proc.poll() is None
        except Exception:
            return False
    
    def is_pod_alive(self) -> bool:
        """检查 Pod 连接是否存活"""
        return self.pod_conn.is_alive()

    def exec_command(self, command: str, timeout: int = 30):
        """Execute a command in the Pod via the underlying PodConnection."""
        return self.pod_conn.exec_command(command, timeout=timeout)

    def disconnect(self):
        """断开连接（同时断开 Pod 和 Arthas）"""
        self.disconnect_arthas()
        
        # 断开 Pod
        self.pod_conn.disconnect()
        self._pod_connected = False
    
    def disconnect_arthas(self):
        """仅断开 Arthas，保持 Pod 连接"""
        with self._transport_lock:
            self._drop_transport()
            self._bound_jvm = None
            self.java_pid = None
        log.info("Arthas disconnected, Pod connection kept alive")
    
    # ── 属性代理（向后兼容）────────────────────────────────────────
    
    @property
    def runtime_info(self):
        """获取运行时信息（代理到 pod_conn）"""
        return self.pod_conn.runtime_info
    
    @property
    def is_java(self) -> bool:
        """是否为 Java 应用"""
        return self.pod_conn.is_java
    
    @property
    def pod_phase(self) -> str:
        """获取 Pod 状态"""
        return self.pod_conn.pod_phase
