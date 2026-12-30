"""
性能分析工作流 - 支持 profiler/jfr/threaddump/heapdump
"""
import hashlib
import json
import logging
import re
import secrets
import shlex
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from backend.core.arthas_executor import ArthasCommandExecutor
from backend.core.arthas_client import command_result

log = logging.getLogger(__name__)


def _command_finished(response):
    if response.get("state") != "SUCCEEDED":
        return False
    body = response.get("body", {})
    return (isinstance(body, dict) and not body.get("timeExpired")
            and body.get("jobStatus") in (None, "TERMINATED"))


def _start_rejected(response):
    """A failed transport alone cannot exclude a pending start on the JVM."""
    body = response.get("body")
    if (response.get("state") != "FAILED" or not isinstance(body, dict)
            or body.get("jobStatus") != "TERMINATED" or body.get("timeExpired")):
        return False
    return any(isinstance(row, dict) and row.get("type") == "status"
               and re.fullmatch(r"-?[1-9]\d*", str(row.get("statusCode")))
               for row in body.get("results") or [])


def profiler_state(response):
    """Only explicit status text can establish idleness. Transport success is insufficient."""
    response = command_result(response)
    if not _command_finished(response):
        return "unknown"
    body = response.get("body", {})
    results = body.get("results", [])
    values = [response.get("message")]
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict) or item.get("action") not in (None, "status"):
            return "unknown"
        if item.get("type") != "status":
            values.extend(item.get(key) for key in ("executeResult", "profilerOutput", "profilerStatus", "output", "message", "value"))
    states = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip().lower().rstrip(".")
        if re.fullmatch(r"(?:(?:profiler|profiling) (?:is )?)?(?:not active|inactive|not running|not started)", text):
            states.add("idle")
        elif re.fullmatch(r"(?:profiler|profiling) (?:is )?running(?: .*)?", text):
            states.add("running")
        elif text not in {"success", "succeeded", "ok"}:
            states.add("unknown")
    return states.pop() if len(states) == 1 else "unknown"


class ProfilerWorkflow:
    """
    性能分析任务编排，支持 4 种模式:
    mode='profiler'  — async-profiler (profiler start/stop)
    mode='jfr'       — JDK Flight Recorder (jfr start/stop)
    mode='threaddump' — 线程 Dump
    mode='heapdump'   — Heap Dump
    """

    def __init__(self, conn, progress_callback=None):
        self.conn = conn
        self.logs: List[Dict] = []
        self.result = {"status": "running", "local_file": "", "message": ""}
        self._cancelled = False
        self.progress_callback = progress_callback
        self._sampling_identity = None
        self.before_profiler_start = None
        self.remote_sampling_pending = False

    def cancel(self):
        self._cancelled = True

    def _log(self, msg: str, level: str = "info", **extra):
        now = datetime.now()
        entry = {
            "time": now.strftime("%H:%M:%S"),
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "level": level,
            "message": msg,
        }
        if extra:
            entry.update(extra)
        self.logs.append(entry)
        log.info("[%s] %s", level, msg)
        if self.progress_callback:
            self.progress_callback(entry)

    def snapshot(self) -> dict:
        return {
            "status": self.result["status"],
            "logs": list(self.logs),
            "result": dict(self.result),
        }

    def _response_text(self, resp: dict) -> str:
        return json.dumps(resp or {}, ensure_ascii=False)

    def _profiler_is_running(self, resp: dict) -> bool:
        return profiler_state(resp) == "running"

    def run(self, duration: int, fmt: str, output_dir: str,
            mode: str = 'profiler', event: str = 'cpu',
            jfr_name: str = 'arthas-jfr', jfr_settings: str = 'default',
            jfr_file: str = '', heap_file: str = '',
            heap_live: bool = True, **_) -> dict:
        """统一入口"""
        t = self.conn.target
        ex = self.conn.executor

        # 从 Pod 的 ownerReferences 获取 Deployment 名称
        # Pod → ReplicaSet → Deployment，ReplicaSet 名格式: {deployment}-{hash}
        app_name = t.pod_name
        try:
            pod_json = ex.get_pod_json(t.namespace, t.pod_name)
            if pod_json:
                owners = pod_json.get('metadata', {}).get('ownerReferences', [])
                for ref in owners:
                    if ref.get('kind') == 'ReplicaSet':
                        rs_name = ref.get('name', '')
                        # ReplicaSet 名: {deployment-name}-{6位hash}，去掉最后的 hash 部分
                        parts = rs_name.rsplit('-', 1)
                        if len(parts) == 2 and parts[1].isalnum():
                            app_name = parts[0]
                        else:
                            app_name = rs_name
                        break
        except Exception:
            pass

        sub_dir = (Path(output_dir) / t.cluster_name / t.namespace / app_name).resolve()
        if not sub_dir.is_relative_to(Path(output_dir).resolve()):
            return self._fail("采样输出目录超出任务范围")
        sub_dir.mkdir(parents=True, exist_ok=True)
        output_dir = str(sub_dir)
        ts = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(6)

        self._log(f"目标: {t.namespace}/{t.pod_name}  模式={mode}  格式={fmt}  事件={event}  时长={duration}s", "dim")

        # ① Pod 状态检查
        self._log("① 检查 Pod 状态...")
        phase = ex.get_pod_phase(t.namespace, t.pod_name)
        if phase != "Running":
            return self._fail(f"Pod 状态异常: {phase or '无法获取'}")
        self._log("Pod Running ✓", "success")

        # ② Arthas 连接
        self._log("② 连接 Arthas HTTP API...")
        ok, msg = self.conn.connect()
        if not ok:
            return self._fail(msg)
        self._log(msg + " ✓", "success")
        client = self.conn.client
        self._sampling_identity = self.conn.profiler_identity()

        # ③ 根据 mode 分发
        if not self._sampling_identity:
            return self._fail("无法核实目标 JVM，未启动采集")
        if mode == 'threaddump':
            result = self._run_threaddump(ex, t, client, output_dir, ts)
            if result.get("status") == "completed" and not self.conn.matches_profiler_identity(self._sampling_identity):
                return self._fail("线程采集期间 JVM 已变化，取消发布")
            return result
        elif mode == 'heapdump':
            return self._run_heapdump(ex, t, client, output_dir, ts, heap_file, heap_live)
        elif mode == 'jfr':
            return self._run_jfr(ex, t, client, output_dir, ts,
                                  duration, jfr_name, jfr_settings, jfr_file)
        else:
            return self._run_profiler(ex, t, client, output_dir, ts,
                                      duration, fmt, event)

    # ─────────────────────────────────────────────────────────────────────────
    # async-profiler 采样
    # ─────────────────────────────────────────────────────────────────────────
    def _run_profiler(self, ex, t, client, output_dir, ts,
                      duration, fmt, event) -> dict:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", event) or not re.fullmatch(r"[a-zA-Z0-9]+", fmt):
            return self._fail("采样事件或输出格式无效")
        ext = 'html' if fmt in ('html', 'flamegraph') else fmt
        pod_out = f"/tmp/arthas-profiler-{event}-{ts}.{ext}"

        self._log(f"③ async-profiler 采样  事件={event}  格式={fmt}  时长={duration}s", "dim")

        # A running sampler may belong to another client outside this service.
        try:
            status_resp = command_result(client.exec_once("profiler status", timeout_ms=5000))
            state = profiler_state(status_resp)
            if state == "unknown":
                return self._fail("无法核实 profiler 状态")
            if state == "running":
                return self._fail("sampling_busy")
        except Exception:
            return self._fail("无法核实 profiler 状态")
        if self._cancelled:
            return self._fail("采样已取消")

        if ext == "collapsed":
            rc, _, _ = ex.exec_pod(t.namespace, t.pod_name, t.container,
                                   "command -v sha256sum >/dev/null", timeout=10)
            if rc:
                return self._fail("无法确认容器支持 sha256sum，未启动采样")

        # ③ profiler start
        self._log("③ 启动 async-profiler...")
        try:
            start_cmd = f"profiler start --event {event}"
            if self.before_profiler_start is not None:
                self.before_profiler_start()
            with self.conn.pinned_sampling_transport(client, self._sampling_identity):
                if self._cancelled:
                    return self._fail("采样已取消")
                submitted = time.monotonic()
                deadline = submitted + duration
                timing = {"requested_ms": duration * 1000}
                self.result["sampling_timing"] = timing
                self.remote_sampling_pending = True
                start_resp = command_result(client.exec_once(start_cmd, timeout_ms=15000))
                if _start_rejected(start_resp):
                    # A terminal command rejection plus an idle probe rules out a late start.
                    self.remote_sampling_pending = profiler_state(
                        client.exec_once("profiler status", timeout_ms=5000)) != "idle"
            start_raw = self._response_text(start_resp)
            if not _command_finished(start_resp):
                return self._fail(f"profiler start 失败: {json.dumps(start_resp)[:200]}")
            timing["start_ack_ms"] = round((time.monotonic() - submitted) * 1000)
            self._log(f"   start 响应: {start_raw[:200]}", "dim",
                      sampling_acknowledged=True, sampling_identity=self._sampling_identity)

            time.sleep(1)
            verify_resp = command_result(client.exec_once("profiler status", timeout_ms=10000))
            verify_raw = self._response_text(verify_resp)
            self._log(f"   status 响应: {verify_raw[:200]}", "dim")
            if verify_resp.get("state") != "SUCCEEDED" or not self._profiler_is_running(verify_resp):
                return self._fail(f"profiler 未进入运行状态: {verify_raw[:300]}")
        except Exception as e:
            return self._fail(f"profiler start 异常: {e}")

        self._log(f"async-profiler [{event}] 采样已启动 ✓", "success")
        self.result["start_time"] = datetime.now().isoformat()

        # ④ 倒计时（真正进入采样倒计时时标记 sampling_started）
        self._log(f"④ 采样中，共 {duration} 秒...", sampling_started=True,
                  sampling_identity=self._sampling_identity)
        for i in range(duration):
            if self._cancelled:
                self._log("⚠ 采样被中止，保存当前数据...", "warn")
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1, remaining))
            if (i + 1) % 10 == 0:
                self._log(f"   进度 {i+1}/{duration}s", "dim")

        # ⑤ profiler stop
        self._log(f"⑤ 停止采样，导出 {fmt}...")
        stop_cmd = f"profiler stop --format {fmt} --file {pod_out}"
        checking = time.monotonic()
        with self.conn.pinned_sampling_transport(client, self._sampling_identity):
            sending = time.monotonic()
            timing["stop_check_ms"] = round((sending - checking) * 1000)
            timing["stop_submit_ms"] = round((sending - submitted) * 1000)
            stop_resp = command_result(client.exec_once(stop_cmd, timeout_ms=60000))
            if _command_finished(stop_resp):
                if profiler_state(client.exec_once("profiler status", timeout_ms=5000)) != "idle":
                    return self._fail("无法确认采样停止，请核实原 JVM")
                self.remote_sampling_pending = False
                timing["idle_confirmed_ms"] = round((time.monotonic() - submitted) * 1000)
        log.info("Profiler command timing (ms since start submission, check is duration): %s", timing)
        stop_raw = json.dumps(stop_resp, ensure_ascii=False)
        self._log(f"   stop 响应: {stop_raw}", "dim")

        state = stop_resp.get("state", "")
        if not _command_finished(stop_resp):
            return self._fail(f"profiler stop 失败 (state={state}): {stop_raw[:400]}")

        for item in stop_resp.get("body", {}).get("results", []):
            if item.get("outputFile") and item["outputFile"] != pod_out:
                return self._fail("采样返回文件与本次任务不符")

        return self._verify_and_download(ex, t, output_dir, ts, pod_out, ext)

    # ─────────────────────────────────────────────────────────────────────────
    # JDK Flight Recorder
    # ─────────────────────────────────────────────────────────────────────────
    def _run_jfr(self, ex, t, client, output_dir, ts,
                  duration, jfr_name, jfr_settings, jfr_file) -> dict:
        # 使用前端传入的 jfr_file（如有），否则自动生成
        if not jfr_file:
            jfr_file = f"/tmp/{jfr_name}-{t.pod_name[:30]}-{ts}.jfr"

        self._log("③ 启动 JDK JFR 录制（Arthas jfr 命令）", "dim")
        self._log("   注意: 需要 JDK 8u262+ 或 JDK 11+", "warn")
        self._log(f"   录制名={jfr_name}  设置={jfr_settings}  时长={duration}s", "dim")
        self._log(f"   输出文件={jfr_file}", "dim")

        # Arthas jfr start 参数说明:
        #   -n 录制名称, -s 设置(default/profile), -d 时长(秒), -f 输出文件
        # 注意: 使用 -d 而非 --duration，Arthas 使用短参数格式
        start_cmd = (
            f"jfr start"
            f" -n {jfr_name}"
            f" -s {jfr_settings}"
            f" -d {duration}s"
            f" -f {jfr_file}"
        )
        if self._cancelled:
            return self._fail("采样已取消")
        start_resp = command_result(client.exec_once(start_cmd, timeout_ms=15000))
        start_raw = json.dumps(start_resp, ensure_ascii=False)
        self._log(f"   jfr start 响应: {start_raw[:300]}", "dim")

        state = start_resp.get("state", "")
        body = json.dumps(start_resp.get("body", {}), ensure_ascii=False)
        if state not in ("SUCCEEDED", "succeeded"):
            if "not supported" in body.lower() or "jdk 11" in body.lower() or "unrecognized option" in body.lower():
                return self._fail("JDK JFR 需要 JDK 8u262+ 或 JDK 11+，当前 JDK 不支持。请改用 async-profiler 模式")
            return self._fail(f"jfr start 失败: {start_raw[:300]}")

        # Arthas jobId identifies a command, not a JDK recording. A shared name
        # or the list of other active recordings cannot establish ownership.
        recording_ids = set()
        for item in (start_resp.get("body") or {}).get("results", []):
            if isinstance(item, dict):
                match = re.fullmatch(r"Started recording\s+([1-9]\d*)\.?",
                                     str(item.get("jfrOutput", "")).strip(), re.I)
                if match:
                    recording_ids.add(match.group(1))
        if len(recording_ids) != 1:
            return self._fail("无法核实本次 JFR 录制编号，请等待定时结束，未发送停止命令")
        recording_id = recording_ids.pop()
        self._log(f"JFR 录制已启动 ✓  recording_id={recording_id}", "success")
        self.result["jfr_file"] = jfr_file
        self.result["start_time"] = datetime.now().isoformat()

        # ④ 倒计时等待录制完成
        self._log(f"④ JFR 录制中，共 {duration} 秒...")
        for i in range(duration):
            if self._cancelled:
                self._log("⚠ 手动中止，发送 jfr stop...", "warn")
                break
            time.sleep(1)
            if (i + 1) % 10 == 0:
                self._log(f"   进度 {i+1}/{duration}s", "dim")

        # Normal completion uses the JVM timer set by -d.
        if self._cancelled:
            if client is not self.conn.client or not self.conn.matches_profiler_identity(self._sampling_identity):
                return self._fail("JVM 已变化，未发送 JFR 停止命令")
            stopped = command_result(client.exec_once(
                f"jfr stop -r {recording_id} -f {jfr_file}", timeout_ms=30000))
            if stopped.get("state") != "SUCCEEDED":
                return self._fail("未能确认 JFR 停止，请核实录制状态")
            return self._fail("采样已取消")
        time.sleep(3)  # 等待 JVM 完成文件写入

        # A different recording's most recent file is never evidence for this task.
        for _ in range(20):
            if self._remote_file_stamp(ex, t, jfr_file):
                break
            time.sleep(1)
        else:
            return self._fail("本次 JFR 文件未就绪")
        return self._verify_and_download(ex, t, output_dir, ts, jfr_file, "jfr")

    # ─────────────────────────────────────────────────────────────────────────
    # Thread Dump
    # ─────────────────────────────────────────────────────────────────────────
    def _run_threaddump(self, ex, t, client, output_dir, ts) -> dict:
        self._log("③ 导出完整线程 Dump（thread -n 9999，含堆栈）...")
        resp = command_result(client.exec_once("thread -n 9999", timeout_ms=60000))

        if resp.get("state") not in ("SUCCEEDED", "succeeded"):
            return self._fail("thread -n 9999 失败")
        if self._cancelled:
            return self._fail("线程转储已取消")

        # 检测死锁
        blocking_info = ""
        try:
            block_resp = client.exec_once("thread -b", timeout_ms=15000)
            block_raw = json.dumps(block_resp, ensure_ascii=False)
            if "blockingThread" in block_raw or "deadlock" in block_raw.lower():
                blocking_info = block_raw
                self._log("   检测到阻塞线索，需结合线程等待关系判断", "warn")
            else:
                self._log("   未获得额外阻塞线索", "dim")
        except Exception as e:
            self._log(f"   thread -b 跳过: {e}", "dim")

        # 解析线程数据
        threads_data = []
        try:
            for r in resp.get("body", {}).get("results", []):
                if not isinstance(r, dict):
                    continue
                candidates = r.get("busyThreads") or r.get("threads") or r.get("threadInfoList") or []
                if candidates and isinstance(candidates, list):
                    for item in candidates:
                        if not isinstance(item, dict):
                            continue
                        info = item.get("threadInfo")
                        thread = {**item, **info} if isinstance(info, dict) else dict(item)
                        thread.pop("threadInfo", None)
                        if not thread.get("name") and not thread.get("threadName"):
                            continue
                        thread.setdefault("name", thread.get("threadName"))
                        thread.setdefault("id", thread.get("threadId"))
                        thread.setdefault("state", thread.get("threadState"))
                        thread["stackTrace"] = [frame for frame in thread.get("stackTrace") or []
                                                if isinstance(frame, dict)]
                        threads_data.append(thread)
                    if threads_data:
                        break
        except Exception as e:
            self._log(f"   解析异常: {e}", "warn")

        self._log(f"   解析到 {len(threads_data)} 个线程", "dim")

        # 转成 jstack 风格文本
        text_lines = [
            f"Full thread dump — {t.namespace}/{t.pod_name}",
            f"时间: {ts[:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:]}",
            f"线程数: {len(threads_data)}",
            "=" * 70,
            "",
        ]
        for th in threads_data:
            name = th.get("name", "unknown")
            daemon = " daemon" if th.get("daemon") else ""
            prio = th.get("priority", 5)
            tid = th.get("id", 0)
            state = th.get("state", "")
            cpu = th.get("cpu", "")
            cpu_s = f" cpu={cpu}%" if cpu else ""
            group = th.get("group", "")

            text_lines.append(f'"{name}"{daemon} prio={prio} Id={tid}{cpu_s}')
            if group:
                text_lines.append(f'   group="{group}"')
            text_lines.append(f"   java.lang.Thread.State: {state}")
            if th.get("interrupted"):
                text_lines.append("   (interrupted)")

            for frame in th.get("stackTrace", []):
                cls = frame.get("className", "")
                meth = frame.get("methodName", "")
                fn = frame.get("fileName", "")
                ln = frame.get("lineNumber", -1)
                if ln == -2:
                    text_lines.append(f"\tat {cls}.{meth}(Native Method)")
                elif fn:
                    text_lines.append(f"\tat {cls}.{meth}({fn}:{ln})")
                else:
                    text_lines.append(f"\tat {cls}.{meth}(Unknown Source)")

            for lk in (th.get("lockedMonitors") or []):
                text_lines.append(f"\t- locked <{lk.get('identityHashCode','?')}> ({lk.get('className','?')})")

            text_lines.append("")

        if blocking_info:
            text_lines += ["", "=" * 70, "⚠ 阻塞/死锁检测结果 (thread -b):", "=" * 70, "", blocking_info]

        if not threads_data:
            self._log("   未解析到结构化线程数据，使用原始响应", "warn")
            text_lines.append(json.dumps(resp, ensure_ascii=False))

        thread_text = "\n".join(text_lines)

        # 统计
        thread_count = len(threads_data) if threads_data else 0
        blocked_count = sum(1 for th in threads_data if th.get("state") == "BLOCKED") if threads_data else 0
        waiting_count = sum(1 for th in threads_data if th.get("state") in ("WAITING", "TIMED_WAITING")) if threads_data else 0
        running_count = sum(1 for th in threads_data if th.get("state") == "RUNNABLE") if threads_data else 0

        # 死锁检测基于等待图（lockedMonitors / lockOwnerId / lockName 身份哈希），
        # 不再用 "deadlock" 子串计数——那会把 thread -b 附录里提到该词的 dump
        # 误判为死锁，也会漏掉渲染文本中不含该词的真实环。
        # 延迟导入：backend/core 不在模块导入期依赖 services 层。
        thread_facts = None
        if threads_data:
            try:
                from services.evidence_parsers import analyze_thread_dump
                thread_facts = analyze_thread_dump(threads_data)
                deadlock_count = thread_facts.deadlock_count
                if thread_facts.unresolved_wait_edges:
                    self._log(
                        f"   ⚠ {thread_facts.unresolved_wait_edges} 条等待边无法解析到持锁者，"
                        f"死锁检测可能存在漏报",
                        "warn",
                    )
            except Exception as e:
                self._log(f"   死锁检测跳过（结构化解析失败）: {e}", "warn")
                deadlock_count = 0
        else:
            deadlock_count = 0

        # 生成 HTML
        import html
        html_content = _build_threaddump_html(
            pod_name=t.pod_name,
            namespace=t.namespace,
            ts=ts,
            thread_count=thread_count,
            running_count=running_count,
            waiting_count=waiting_count,
            blocked_count=blocked_count,
            deadlock_count=deadlock_count,
            threads_data=threads_data,
            raw_html=html.escape(thread_text),
            json_threads=json.dumps(threads_data, ensure_ascii=False).replace("<", r"\u003c"),
        )

        local_file = str(Path(output_dir) / f"threaddump-{t.pod_name}-{ts}.html")
        Path(local_file).write_text(html_content, encoding="utf-8")
        size_kb = Path(local_file).stat().st_size / 1024

        # 结构化线程数据的原始副本，供 services 层解析与跨 dump 聚合使用；
        # HTML 只面向人，机器可读事实在这里。
        if threads_data:
            json_file = str(Path(output_dir) / f"threaddump-{t.pod_name}-{ts}.json")
            Path(json_file).write_text(
                json.dumps(
                    {
                        "threads": threads_data,
                        "facts": thread_facts.to_dict() if thread_facts else None,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            self.result["threads_json_file"] = json_file
        if thread_facts is not None:
            self.result["thread_facts"] = thread_facts.to_dict()

        self._log(f"🎉 线程 Dump 完成！{local_file}  ({size_kb:.1f} KB)", "success")
        self._log(f"   含 {thread_count} 个线程  BLOCKED={blocked_count}  WAITING={waiting_count}", "dim")
        self.result.update({
            "status": "completed",
            "local_file": local_file,
            "message": f"完成，{thread_count} 线程 / {size_kb:.1f} KB",
        })
        return self.result

    # ─────────────────────────────────────────────────────────────────────────
    # Heap Dump
    # ─────────────────────────────────────────────────────────────────────────
    def _run_heapdump(self, ex, t, client, output_dir, ts, heap_file, heap_live) -> dict:
        if not heap_file:
            heap_file = f"/tmp/heap-{t.pod_name}-{ts}.hprof"

        live_flag = "--live" if heap_live else ""
        self._log(f"③ 导出 Heap Dump → {heap_file} (live={heap_live})", "dim")
        self._log("   ⚠ 警告: Heap Dump 会触发 Full GC 并暂停 JVM，大堆可能需要数分钟！", "warn")

        cmd = f"heapdump {live_flag} {heap_file}".strip()
        resp = command_result(client.exec_once(cmd, timeout_ms=300000))
        raw = json.dumps(resp, ensure_ascii=False)
        self._log(f"   heapdump 响应: {raw[:200]}", "dim")

        state = resp.get("state", "")
        if state not in ("SUCCEEDED", "succeeded"):
            return self._fail(f"heapdump 失败: {raw[:300]}")

        return self._verify_and_download(ex, t, output_dir, ts, heap_file, "hprof")

    # ─────────────────────────────────────────────────────────────────────────
    # 公共: 验证并下载
    # ─────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _remote_file_stamp(ex, target, path, *, expected_digest=None):
        quoted = shlex.quote(path)
        cmd = f"test -f {quoted} && test ! -L {quoted} && stat -c '%s:%i:%Y' {quoted}"
        if expected_digest:
            cmd += f" && sha256sum < {quoted}"
        rc, out, _ = ex.exec_pod(target.namespace, target.pod_name, target.container, cmd,
                                 timeout=20 if expected_digest else 10)
        if rc:
            log.warning("Remote stat unavailable (rc=%s)", rc)
        stamp = out.strip()
        if expected_digest:
            stamp, _, checksum = stamp.partition("\n")
            if checksum.split() != [expected_digest, "-"]:
                return None
        if rc or not re.fullmatch(r"[1-9]\d*:\d+:\d+", stamp):
            return None
        return stamp

    def _verify_and_download(self, ex, t, output_dir, ts, pod_path, ext) -> dict:
        if ext == 'jfr':
            self.result["jfr_file_used"] = pod_path
        stamp = self._remote_file_stamp(ex, t, pod_path)
        if not stamp:
            return self._fail("本次采样文件缺失、为空或无法确认归属")
        size = int(stamp.split(":")[0])
        self._log(f"下载本次采样文件，预计 {size} 字节", "dim")
        filename = f"arthas-profiler-{t.pod_name[:100]}-{ts}.{ext}"
        destination = Path(output_dir) / filename
        if destination.exists():
            return self._fail("采样文件名冲突")
        with tempfile.TemporaryDirectory(dir=output_dir, prefix=".transfer-") as staging:
            partial = Path(staging) / filename
            rc, _, _ = ex.cp_from_pod(t.namespace, t.pod_name, t.container, pod_path, str(partial))
            if rc or not partial.is_file() or partial.stat().st_size != size:
                return self._fail("采样文件传输不完整")
            digest = None
            if ext == "collapsed":
                with partial.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if self._remote_file_stamp(ex, t, pod_path, expected_digest=digest) != stamp:
                return self._fail("采样文件传输校验失败，未发布结果")
            if digest:
                self.result["source_sha256"] = digest
            if not self.conn.matches_profiler_identity(self._sampling_identity):
                return self._fail("采样目标已变化，取消发布")
            partial.replace(destination)
        local_file = str(destination)
        size_kb = size / 1024
        self._log(f"🎉 完成！{local_file}  ({size_kb:.1f} KB)", "success")
        self.result.update({
            "status": "completed",
            "local_file": local_file,
            "message": f"完成，{size_kb:.1f} KB",
        })
        return self.result

    def _fail(self, msg: str) -> dict:
        self._log(f"✗ {msg}", "error")
        self.result.update({"status": "failed", "message": msg})
        return self.result


# ═══════════════════════════════════════════════════════════════════════════════
# Thread Dump HTML 模板
# ═══════════════════════════════════════════════════════════════════════════════

def _build_threaddump_html(
    pod_name: str,
    namespace: str,
    ts: str,
    thread_count: int,
    running_count: int,
    waiting_count: int,
    blocked_count: int,
    deadlock_count: int,
    threads_data: list,
    raw_html: str,
    json_threads: str,
) -> str:
    """生成线程 Dump 的 HTML 报告"""
    import html as _html

    ts_fmt = f"{ts[:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:]}"
    deadlock_badge = (
        f"<div class=\"stat\" style=\"border-color:#f7768e\">"
        f"<b style=\"color:#f7768e\">{deadlock_count}</b>DEADLOCK</div>"
        if deadlock_count else ""
    )

    p_name_esc = _html.escape(pod_name)
    ns_esc = _html.escape(namespace)

    btn_all = f'<button class="tbtn on" onclick="filt(&apos;all&apos;,this)">All ({thread_count})</button>'
    btn_r = f'<button class="tbtn" onclick="filt(&apos;r&apos;,this)">🟢 RUNNABLE ({running_count})</button>'
    btn_w = f'<button class="tbtn" onclick="filt(&apos;w&apos;,this)">🟠 WAITING ({waiting_count})</button>'
    btn_b = f'<button class="tbtn" onclick="filt(&apos;b&apos;,this)">🔴 BLOCKED ({blocked_count})</button>'
    summary = f"共 {thread_count} 个线程 · RUNNABLE={running_count} · WAITING(含TIMED)={waiting_count} · BLOCKED={blocked_count}"

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<title>Thread Dump — {p_name_esc}</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#1a1b26;color:#a9b1d6;font-family:'JetBrains Mono','Fira Code','Consolas',monospace;font-size:13px;line-height:1.6}}
.header{{background:#16161e;border-bottom:1px solid #292e42;padding:14px 20px;position:sticky;top:0;z-index:100}}
.h-title{{font-size:15px;font-weight:700;color:#c0caf5;margin-bottom:6px}}
.h-meta{{font-size:11px;color:#565f89;margin-bottom:8px}}
.stats{{display:flex;gap:10px;flex-wrap:wrap}}
.stat{{background:#1a1b26;border:1px solid #292e42;border-radius:5px;padding:4px 12px;font-size:11px;color:#9aa5ce}}
.stat b{{font-size:15px;display:block}}
.stat.s-run b{{color:#9ece6a}}.stat.s-blk b{{color:#f7768e}}.stat.s-wai b{{color:#ff9e64}}.stat.s-all b{{color:#7aa2f7}}
.toolbar{{background:#16161e;border-bottom:1px solid #292e42;padding:7px 20px;display:flex;gap:7px;align-items:center;flex-wrap:wrap;position:sticky;top:61px;z-index:99}}
.tbtn{{background:#24283b;border:1px solid #292e42;border-radius:4px;color:#9aa5ce;padding:3px 10px;font-size:11px;cursor:pointer;font-family:inherit;transition:all .12s}}
.tbtn:hover{{background:#292e42;color:#c0caf5}}.tbtn.on{{background:#2d3f6c;border-color:#7aa2f7;color:#7aa2f7}}
#qsearch{{background:#1a1b26;border:1px solid #3b4261;border-radius:4px;color:#a9b1d6;padding:3px 10px;font-size:11px;font-family:inherit;width:220px;outline:none}}
#qsearch:focus{{border-color:#7aa2f7}}
.mcnt{{font-size:11px;color:#565f89;min-width:80px}}
.tog{{font-size:11px;color:#565f89;cursor:pointer;text-decoration:underline;padding:0 3px}}.tog:hover{{color:#9aa5ce}}
.content{{padding:12px 20px 60px}}
.tb{{margin-bottom:1px;border-radius:3px;border-left:3px solid #292e42}}
.tb.r{{border-left-color:#9ece6a}}.tb.b{{border-left-color:#f7768e;background:rgba(247,118,142,.03)}}
.tb.w{{border-left-color:#ff9e64;background:rgba(255,158,100,.02)}}.tb.tw{{border-left-color:#e0af68}}
.tb.hid{{display:none}}
.th{{cursor:pointer;padding:4px 8px;border-radius:2px;display:flex;align-items:baseline;gap:6px;font-size:12px;user-select:none}}
.th:hover{{background:rgba(255,255,255,.04)}}
.th-name{{color:#c0caf5;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:420px}}
.th-id{{color:#565f89;font-size:11px;white-space:nowrap}}
.th-cpu{{color:#9ece6a;font-size:10px;background:rgba(158,206,106,.1);border-radius:3px;padding:0 5px}}
.th-dt{{color:#ff9e64;font-size:10px}}
.th-state{{margin-left:auto;font-size:10px;border-radius:3px;padding:1px 6px;font-weight:600;flex-shrink:0}}
.th-state.r{{color:#9ece6a;background:rgba(158,206,106,.1)}}.th-state.b{{color:#f7768e;background:rgba(247,118,142,.1)}}
.th-state.w,.th-state.tw{{color:#ff9e64;background:rgba(255,158,100,.1)}}.th-state.o{{color:#9aa5ce;background:rgba(154,165,206,.1)}}
.th-arrow{{color:#565f89;font-size:9px;transition:transform .12s;flex-shrink:0;width:12px}}
.tb.open .th-arrow{{transform:rotate(90deg)}}
.tbody{{display:none;padding:0 8px 6px 16px;font-size:12px}}.tb.open .tbody{{display:block}}
.tm{{color:#565f89;font-size:11px;padding:2px 0}}
.tf{{color:#565f89;padding:1px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.tf .pkg{{color:#3b4261}}.tf .cls{{color:#7dcfff}}.tf .mth{{color:#73daca}}.tf .loc{{color:#e0af68}}.tf .nat{{color:#ff9e64}}
.lw{{color:#f7768e;font-size:11px;padding:2px 0}}
.sum{{background:#24283b;border-radius:4px;padding:6px 12px;font-size:11px;color:#565f89;margin-bottom:8px}}
pre.raw{{white-space:pre-wrap;word-break:break-all;padding:8px;font-size:11px;color:#565f89;display:none;line-height:1.5}}
</style></head><body>
<div class="header">
  <div class="h-title">🧵 Thread Dump &nbsp;<span style="font-weight:400;color:#565f89;font-size:12px">— {p_name_esc}</span></div>
  <div class="h-meta">Namespace: {ns_esc} &nbsp;·&nbsp; Time: {ts_fmt} &nbsp;·&nbsp; Command: thread -n 9999</div>
  <div class="stats">
    <div class="stat s-all"><b>{thread_count}</b>Total</div>
    <div class="stat s-run"><b>{running_count}</b>RUNNABLE</div>
    <div class="stat s-wai"><b>{waiting_count}</b>WAITING</div>
    <div class="stat s-blk"><b>{blocked_count}</b>BLOCKED</div>
    {deadlock_badge}
  </div>
</div>
<div class="toolbar">
  {btn_all}
  {btn_r}
  {btn_w}
  {btn_b}
  <span style="margin-left:auto"></span>
  <input id="qsearch" placeholder="Filter thread / class..." oninput="qsrch(this.value)">
  <span class="mcnt" id="mcnt"></span>
  <button class="tbtn" onclick="togRaw()" id="rawBtn">Raw Text</button>
  <span class="tog" onclick="togAll(true)">Expand all</span>
  <span class="tog" onclick="togAll(false)">Collapse all</span>
</div>
<div class="content">
  <div class="sum">{summary}</div>
  <div id="blocks"></div>
  <pre class="raw" id="raw">{raw_html}</pre>
</div>
<script>
const THREADS=JSON.parse(JSON.stringify({json_threads}),function(k,v){{
  if(typeof v!=='string') return v;
  return v.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
}});
function sc(s){{return s==='RUNNABLE'?'r':s==='BLOCKED'?'b':s==='WAITING'?'w':s==='TIMED_WAITING'?'tw':'o'}}
function sl(s){{return s==='TIMED_WAITING'?'T_WAIT':s||'?'}}
function fmtF(f){{
  var ln=f.lineNumber,cls=f.className||'',mth=f.methodName||'',fn=f.fileName||'';
  var p=cls.split('.'),cn=p.pop(),pkg=p.join('.');
  var loc=ln===-2?'<span class="nat">Native Method</span>':fn?'<span class="loc">'+fn+':'+ln+'</span>':'<span class="loc">Unknown</span>';
  return '<div class="tf"><span class="pkg">'+(pkg?pkg+'.':'')+'</span><span class="cls">'+cn+'</span>.<span class="mth">'+mth+'</span>('+loc+')</div>';
}}
var C=document.getElementById('blocks');
THREADS.forEach(function(th){{
  var s=th.state||'',c=sc(s);
  var dm=th.daemon?' <span style="color:#565f89;font-size:10px">[D]</span>':'';
  var nat=th.inNative?' <span style="color:#ff9e64;font-size:10px">[native]</span>':'';
  var cpu=th.cpu!=null&&th.cpu>0?'<span class="th-cpu">'+th.cpu+'%</span>':'';
  var dt=th.deltaTime>0?'<span class="th-dt">+'+th.deltaTime+'ms</span>':'';
  var lw=th.lockName?'<div class="lw">⏸ waiting on <span style="color:#f7768e">'+th.lockName+'</span></div>':'';
  var frames=(th.stackTrace||[]).map(fmtF).join('');
  var meta=[th.group?'group='+th.group:'','prio='+th.priority,th.blockedCount>0?'blocked='+th.blockedCount:'',th.time!=null?'time='+th.time+'ms':''].filter(Boolean).join(' · ');
  var key=(th.name+' '+(th.stackTrace||[]).map(function(f){{return f.className+'.'+f.methodName}}).join(' ')).toLowerCase();
  var el=document.createElement('div');
  el.className='tb '+c;el.dataset.c=c;el.dataset.key=key;
  el.innerHTML=
    '<div class="th" onclick="this.parentElement.classList.toggle(&quot;open&quot;)">'+
    '<span class="th-arrow">►</span>'+
    '<span class="th-name">'+th.name+'</span>'+dm+nat+
    '<span class="th-id">Id='+th.id+'</span>'+cpu+dt+
    '<span class="th-state '+c+'">'+sl(s)+'</span></div>'+
    '<div class="tbody"><div class="tm">'+meta+'</div>'+lw+frames+'</div>';
  if(c==='b') el.classList.add('open');
  C.appendChild(el);
}});
function filt(s,btn){{
  document.querySelectorAll('.tbtn').forEach(function(b){{b.classList.remove('on')}});
  if(btn) btn.classList.add('on');
  document.querySelectorAll('.tb').forEach(function(el){{
    var ec=el.dataset.c;
    var show=s==='all'||ec===s||(s==='w'&&(ec==='w'||ec==='tw'));
    el.classList.toggle('hid',!show);
  }});
  qsrch(document.getElementById('qsearch').value);
}}
function qsrch(q){{
  q=q.toLowerCase().trim();var n=0;
  document.querySelectorAll('.tb:not(.hid)').forEach(function(el){{
    var m=!q||el.dataset.key.includes(q);
    el.style.opacity=m?'1':'0.15';if(m&&q)n++;
  }});
  document.getElementById('mcnt').textContent=q?n+' matched':'';
}}
function togRaw(){{
  var raw=document.getElementById('raw'),btn=document.getElementById('rawBtn');
  var blk=document.getElementById('blocks'),show=raw.style.display!=='block';
  raw.style.display=show?'block':'none';blk.style.display=show?'none':'';
  btn.textContent=show?'Structured':'Raw Text';btn.classList.toggle('on',show);
}}
function togAll(o){{
  document.querySelectorAll('.tb').forEach(function(el){{if(o)el.classList.add('open');else el.classList.remove('open')}});
}}
</script></body></html>"""
