#!/usr/bin/env python3
"""采样任务日志回归测试"""
import pathlib
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.profiler_service import ProfilerService


def _read(rel_path):
    return (ROOT / rel_path).read_text(encoding='utf-8')


class TestProfilerRuntimeLogs(unittest.TestCase):
    """采样日志应来自后端真实执行进度"""

    def test_profiler_service_updates_task_message_during_workflow(self):
        """后台 Workflow 运行期间应持续回写最新日志到 profiler_tasks.message"""
        updates = []

        class FakeDatabase:
            @staticmethod
            def update(table, values, where, params):
                updates.append((table, values, where, params))

        service = ProfilerService.__new__(ProfilerService)
        service.db = FakeDatabase()
        service._now_text = lambda: "2026-07-25T10:00:00+00:00"

        service._sync_workflow_progress(
            "prof-test",
            {"message": "progress 15/60s", "timestamp": "2026-07-25T09:59:00+00:00"},
            60,
        )

        assert updates == [
            (
                "profiler_tasks",
                {
                    "message": "progress 15/60s",
                    "progress": 25,
                    "updated_at": "2026-07-25T09:59:00+00:00",
                },
                "id = ?",
                ("prof-test",),
            )
        ]

    def test_profiler_service_tracks_sampling_started_in_memory_without_schema_change(self):
        """采样开始时间只保存在进程内，不查询或写入数据库新列"""
        updates = []
        queries = []

        class FakeDatabase:
            @staticmethod
            def update(table, values, where, params):
                updates.append((table, dict(values), where, params))

            @staticmethod
            def fetch_one(query, params):
                queries.append(query)
                return {}

        service = ProfilerService.__new__(ProfilerService)
        service.db = FakeDatabase()
        service._now_text = lambda: "2026-07-25 10:00:00"
        service._state_lock = threading.RLock()
        service._sampling_started_at = {}

        service._sync_workflow_progress(
            "prof-test",
            {
                "message": "④ 采样中，共 30 秒...",
                "timestamp": "2026-07-25 10:00:01",
                "sampling_started": True,
            },
            30,
        )
        service._sync_workflow_progress(
            "prof-test",
            {
                "message": "④ 采样中，共 30 秒...",
                "timestamp": "2026-07-25 10:00:05",
                "sampling_started": True,
            },
            30,
        )

        assert service._sampling_started_at["prof-test"] == "2026-07-25 10:00:01"
        assert not any("sampling_started_at" in query.lower() for query in queries)
        assert not any("sampling_started_at" in values for _, values, _, _ in updates)

    def test_start_task_clears_previous_in_memory_sampling_start(self):
        """同一任务重试时不能沿用上一轮采样开始时间"""
        class FakeDatabase:
            @staticmethod
            def fetch_one(query, params):
                return {"id": "prof-test", "run_id": None, "status": "stopped",
                        "cluster_name": "test", "namespace": "ns", "pod_name": "retry"}

            @staticmethod
            def update(table, values, where, params):
                return None

        service = ProfilerService.__new__(ProfilerService)
        service.db = FakeDatabase()
        service._state_lock = threading.RLock()
        service._running_threads = {}
        import tempfile
        service.output_root = tempfile.gettempdir()
        service._sampling_started_at = {"prof-test": "2026-07-25 09:00:00"}

        with patch("services.profiler_service.reserve_attempt", return_value=None) as reserve, \
                patch("services.profiler_service.threading.Thread") as thread_class:
            result = service.start_task("prof-test", object())
            reserve.assert_called_once()
            service._release_slot(service._active_tasks["prof-test"])

        assert result["success"] is True
        assert "prof-test" not in service._sampling_started_at
        thread_class.return_value.start.assert_called_once_with()

    def test_get_task_status_returns_elapsed_and_workflow_logs(self):
        """状态查询应返回 sampling_started_at/elapsed_seconds，并合并运行中 workflow logs"""
        class FakeDatabase:
            @staticmethod
            def fetch_one(query, params):
                return {
                    "id": "prof-test",
                    "run_id": "",
                    "connection_id": "c/ns/pod",
                    "type": "cpu",
                    "mode": "cpu",
                    "event": "cpu",
                    "duration": 30,
                    "format": "html",
                    "status": "running",
                    "progress": 30,
                    "output_path": "",
                    "message": "进度 10/30s",
                    "created_at": "2026-07-25 09:59:50",
                    "updated_at": "2026-07-25 10:00:10",
                }

        class FakeWorkflow:
            @staticmethod
            def snapshot():
                return {
                    "status": "running",
                    "logs": [
                        {
                            "time": "10:00:01",
                            "level": "info",
                            "message": "④ 采样中，共 30 秒...",
                            "timestamp": "2026-07-25 10:00:01",
                        },
                        {
                            "time": "10:00:10",
                            "level": "dim",
                            "message": "进度 10/30s",
                            "timestamp": "2026-07-25 10:00:10",
                        },
                    ],
                    "result": {},
                }

        service = ProfilerService.__new__(ProfilerService)
        service.db = FakeDatabase()
        service._state_lock = threading.RLock()
        service._running_workflows = {"prof-test": FakeWorkflow()}
        service._sampling_started_at = {"prof-test": "2026-07-25 10:00:00"}
        service._elapsed_seconds = staticmethod(lambda _: 12)

        result = service.get_task_status("prof-test")
        assert result["success"] is True
        task = result["task"]
        assert task["sampling_started_at"] == "2026-07-25 10:00:00"
        assert task["elapsed_seconds"] == 12
        assert len(task["workflow_logs"]) == 2
        assert task["workflow_logs"][0]["time"] == "10:00:01"
        assert task["workflow_logs"][1]["message"] == "进度 10/30s"

    def test_profiler_service_preserves_workflow_failure_status(self):
        """Workflow 返回失败时服务层不能把任务误标记为 completed"""
        updates = []
        completions = []

        class FakeDatabase:
            @staticmethod
            def update(table, values, where, params):
                updates.append((table, values, where, params))

        class FailedWorkflow:
            logs = []

            @staticmethod
            def run(**kwargs):
                return {"status": "failed", "message": "workflow rejected"}

        service = ProfilerService.__new__(ProfilerService)
        service.db = FakeDatabase()
        service.workflow_factory = lambda connection, progress_callback: FailedWorkflow()
        service._state_lock = threading.RLock()
        service._running_workflows = {}
        service._complete_task = lambda *args: completions.append(args)
        service._now_text = lambda: "2026-07-25T10:00:00+00:00"
        service._task_output_dir = lambda task: ROOT

        service._run_task(
            "prof-test",
            {"duration": 60, "mode": "cpu", "type": "cpu", "event": "cpu", "format": "html"},
            object(),
            None,
        )

        assert updates[-1][1]["status"] == "failed"
        assert updates[-1][1]["message"] == "CPU profiler execution failed"
        assert completions[0][3] == "failed"
        assert completions[0][4]["status"] == "failed"
        assert completions[0][4]["exit_code"] == 1
        assert completions[0][4]["stderr"] == "workflow rejected"

    def test_profiler_workflow_accepts_progress_callback(self):
        """ProfilerWorkflow 应支持进度回调，便于服务层同步真实后台日志"""
        src = _read('backend/core/profiler.py')

        assert 'progress_callback=None' in src
        assert 'self.progress_callback' in src
        assert 'self.progress_callback(entry)' in src

    def test_async_profiler_start_is_verified_by_status(self):
        """profiler start 返回成功后应再查 profiler status，确认真的进入运行态"""
        src = _read('backend/core/profiler.py')
        run_profiler = src[src.index('def _run_profiler'):src.index('# ─────────────────────────────────────────────────────────────────────────\n    # JDK Flight Recorder')]

        assert 'client.exec_once(start_cmd' in run_profiler
        assert 'profiler status' in run_profiler
        assert '_profiler_is_running' in run_profiler
        assert 'profiler 未进入运行状态' in run_profiler

    def test_profile_status_returns_backend_message_not_client_saved_log(self):
        """旧 profile 状态接口应同时返回顶层 message 和兼容 logs"""
        src = _read('server.py')

        assert '"message": task.get(\'message\', \'\')' in src or '"message": task.get("message", "")' in src
        assert "workflow_logs" in src
        assert '"sampling_started_at"' in src or "'sampling_started_at'" in src
        assert '"elapsed_seconds"' in src or "'elapsed_seconds'" in src

    def test_profile_start_uses_resolved_runtime_connection_id(self):
        """创建任务时应使用 _ensure_connection 返回的真实 connection_id，避免丢失 @u 后缀"""
        src = _read('server.py')

        assert "getattr(conn, 'connection_id', None) or conn_id" in src
        assert '"connection_id": conn_id' in src

    def test_profiler_workflow_marks_sampling_started_on_countdown(self):
        """async-profiler 倒计时开始时应标记 sampling_started=True"""
        src = _read('backend/core/profiler.py')
        run_profiler = src[src.index('def _run_profiler'):src.index('# ─────────────────────────────────────────────────────────────────────────\n    # JDK Flight Recorder')]

        assert 'sampling_started=True' in run_profiler
        assert 'def _log(self, msg: str, level: str = "info", **extra)' in src


class TestProfilerFrontendPolling(unittest.TestCase):
    """前端轮询不应制造无意义日志写入"""

    def test_pf_log_does_not_post_each_line_to_profile_logs(self):
        """pfLog 只负责渲染日志，不应 POST /api/profile/logs 造成误写和请求风暴"""
        src = _read('static/js/app-ui.js')
        pf_log = src[src.index('async function pfLog'):src.index('function pfClearLog')]

        assert '/profile/logs' not in pf_log
        assert 'fetch(' not in pf_log

    def test_gc_probe_does_not_start_profiler_poll_timer(self):
        """GC 探测只执行一次接口调用，不应启动采样任务轮询"""
        src = _read('static/js/app-ui.js')
        gc_fn = src[src.index('async function pfRunGcLog'):src.index('async function gcDownloadPath')]

        assert 'setInterval(pfPoll' not in gc_fn
        assert '_pfPollTimer' not in gc_fn

    def test_profiler_start_sends_current_connection_id(self):
        """采样启动请求必须携带当前连接 ID，避免后端重新建立错误连接"""
        src = _read('static/js/app-ui.js')

        assert 'function profilerTargetPayload' in src
        assert '_currentConnId || window._currentConnId' in src
        assert 'profilerTargetPayload(getCurrentPodTarget())' in src
        assert 'body:JSON.stringify({...target, ...params})' in src

    def test_profiler_poll_timer_is_singleton(self):
        """启动/恢复轮询前应清理旧定时器，避免重复请求"""
        src = _read('static/js/app-ui.js')
        helper = src[src.index('function startProfilerPollTimer'):src.index('async function pfStart')]

        assert 'resetProfilerPollTimer();' in helper
        assert '_pfPollTimer = setInterval(pfPoll, intervalMs)' in helper

    def test_frontend_progress_uses_backend_progress(self):
        """前端进度条应由后端 progress 驱动，不再按本地 duration 预估完成"""
        src = _read('static/js/app-ui.js')
        poll_fn = src[src.index('async function pfPoll'):src.index('function _isQuickTask')]

        assert 'serverProgress' in poll_fn
        assert '后端仍在执行' in poll_fn
        assert '采样完成，下载中' not in poll_fn
        assert 'profilerElapsedSeconds' in poll_fn
        assert 'elapsed_seconds' in src
        assert 'sampling_started_at' in src
        assert 'l.time || l.timestamp || d.updated_at' in poll_fn


if __name__ == '__main__':
    unittest.main()
