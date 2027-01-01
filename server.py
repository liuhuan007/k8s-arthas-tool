#!/usr/bin/env python3
"""
K8s Arthas Tool — Flask API Server (重构后)
REST endpoints:
  /api/auth/*        - 认证 (login/logout/current/change-password)
  /api/users/*       - 用户管理 (CRUD, 集群分配)
  /api/clusters/*   - 集群管理 (CRUD, test, namespaces, pods)
  /api/audit-logs   - 审计日志查询
  /api/health       - 健康检查
  /api/check        - Pod 检测 + Java PID
  /api/arthas/*     - Arthas 连接/执行/会话
  /api/profile/*    - 性能分析任务
  /api/monitor/*    - Pod 监控/指标
  /api/pod/files/*  - Pod 文件浏览
  /api/files/*      - 本地文件下载
"""
import os
if __name__ == "__main__":
    import sys
    print(f"[BOOT] Loading {os.path.abspath(__file__)} with {sys.executable}", flush=True)

import json
import re
import time
import tempfile
import shutil
import shlex
import threading
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Dict
from urllib.parse import quote, urlsplit

log = logging.getLogger(__name__)

from flask import Flask, request, jsonify, send_file, send_from_directory, redirect, Response
from flask_cors import CORS
from flask_login import LoginManager, login_required, current_user

# 导入配置和模型
from backend import Config
from models import db, User
from services.authorization_service import AuthorizationService
from backend.pod_monitor import current_events, renew_metrics_polling
from services.monitor_target import MonitorError, MonitorTarget
from services.connection_recovery_service import SAMPLING_BUSY, delete_idle_connection
from api.profiler import checked_task
from services.profiler_access import (
    ARTIFACT_QUERY, ProfilerAccess, artifact_path, artifact_rows, delivery_allowed, visible_files, open_verified,
)
from services.profiler_artifacts import ArtifactMismatch, PREVIEW_BYTES, SnapshotUnavailable
from services.agent_harness.entry_safety import (
    gone_response,
    managed_path_forbidden_response,
    resolve_managed_path,
)
from services.startup_preflight import (
    StartupContractError,
    StartupPreflight,
    StartupState,
    StartupStatus,
)
from api import register_blueprints

# 导入后端模块
from backend import (
    ClusterConfig, PodTarget, KubectlExecutor,
    ArthasAgentManager, ArthasConnection, ProfilerWorkflow,
    PodConnection, RuntimeInfo,
    ARTHAS_DEFAULT_JAR,
    collect_pod_snapshot,
    get_metrics_history, start_metrics_polling, stop_metrics_polling,
    ConnectionPool,
)

# ═══════════════════════════════════════════════════════════════════════════════
# 应用初始化
# ═══════════════════════════════════════════════════════════════════════════════

app = Flask(__name__,
    static_folder=Config.STATIC_FOLDER,
    static_url_path=Config.STATIC_URL_PATH,
)
app.secret_key = Config.SECRET_KEY
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_DURATION'] = 30 * 24 * 60 * 60

_CORS_ORIGINS = os.environ.get(
    'CORS_ORIGINS', 'http://127.0.0.1:5005,http://localhost:5005'
).split(',')

_MONITOR_SNAPSHOT_TTL = 8
_monitor_snapshot_cache = {}
_monitor_snapshot_locks = tuple(threading.Lock() for _ in range(64))
_monitor_snapshot_guard = threading.Lock()


def _collect_monitor_snapshot_cached(runner, target):
    # Resolve inside the lock, including cache hits and requests that waited on another refresh.
    address = (target.cluster, target.namespace, target.pod, target.container)
    with _monitor_snapshot_locks[hash(address) % len(_monitor_snapshot_locks)]:
        identity, obj = target.read(runner)
        key = address + identity
        with _monitor_snapshot_guard:
            cached = _monitor_snapshot_cache.get(key)
            if cached and time.monotonic() - cached[0] <= _MONITOR_SNAPSHOT_TTL:
                return cached[1]

        uid, container, _, _ = identity
        result = collect_pod_snapshot(runner, target.namespace, target.pod, container, pod_json=obj)
        target.verify(runner, identity)
        if not isinstance(result, dict) or result.get("error"):
            raise MonitorError("无法读取 Pod 监控快照", 502)
        result["pod_uid"] = uid
        result.pop("pod_json", None)
        for item in result["pod_info"]["containers"]:
            item["env"] = [{"name": entry["name"], "value": "[已隐藏]"} for entry in item.get("env", [])]
        with _monitor_snapshot_guard:
            _monitor_snapshot_cache[key] = (time.monotonic(), result)
            if len(_monitor_snapshot_cache) > 128:
                oldest = sorted(_monitor_snapshot_cache, key=lambda k: _monitor_snapshot_cache[k][0])[:32]
                for old_key in oldest:
                    del _monitor_snapshot_cache[old_key]
        return result


@app.after_request
def add_no_cache_headers(response):
    """Avoid stale UI assets while the diagnosis/task-center frontend is evolving quickly."""
    path = request.path or ''
    if path.endswith(('.html', '.js', '.css')) or path in ('/', '/index'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response

# ✅ 新增: 初始化 WebSocket
from backend.websocket_server import authenticated_user_id, init_websocket
init_websocket(app)


def _normalized_origin(value):
    """Return a comparable origin, rejecting values that are not origins."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            return None
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        return parsed.scheme, parsed.hostname.lower(), port
    except ValueError:
        return None


@app.before_request
def enforce_websocket_handshake():
    """Authenticate the upgrade from Flask's HttpOnly session cookie."""
    connection_tokens = {
        token.strip().lower()
        for token in request.headers.get('Connection', '').split(',')
    }
    if (
        request.path != '/ws'
        or request.headers.get('Upgrade', '').lower() != 'websocket'
        or 'upgrade' not in connection_tokens
    ):
        return None

    origin = request.headers.get('Origin')
    if origin:
        origin_key = _normalized_origin(origin)
        allowed_origins = {_normalized_origin(request.host_url)}
        allowed_origins.update(
            _normalized_origin(candidate.strip())
            for candidate in _CORS_ORIGINS
            if candidate.strip() and candidate.strip() != '*'
        )
        allowed_origins.discard(None)
        if origin_key is None or origin_key not in allowed_origins:
            return jsonify({
                'error': 'websocket_origin_forbidden',
                'message': 'WebSocket Origin 不被允许',
            }), 403

    # The browser sends the HttpOnly cookie with the upgrade request. No
    # credential is read by JavaScript or placed in the URL/auth frame.
    if not authenticated_user_id():
        return jsonify({
            'error': 'authentication_required',
            'message': '请先登录后再建立 WebSocket 连接',
        }), 401
    return None


# ✅ 新增: 注册全局异常处理器
from backend.exceptions import register_error_handlers
register_error_handlers(app)

# ✅ 新增: 提供 external_links.json 配置
@app.route('/external_links.json')
def serve_external_links():
    """提供外部链接配置"""
    try:
        import json
        with open(Config.EXTERNAL_LINKS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data, 200, {'Content-Type': 'application/json'}
    except FileNotFoundError:
        return {'links': [], 'categories': {}}, 200, {'Content-Type': 'application/json'}
    except Exception as e:
        return {'error': str(e)}, 500, {'Content-Type': 'application/json'}


@app.route('/llms.txt')
def serve_llms_txt():
    """Agent-facing system index following the llms.txt convention.

    Served without authentication, like /api/health: it documents the access
    contract and must be readable before an agent can authenticate. It contains
    no credentials, cluster names or connection identifiers by construction.
    """
    path = Path(Config.BASE_DIR) / 'llms.txt'
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return Response('llms.txt is not available\n', status=404,
                        mimetype='text/plain; charset=utf-8')
    return Response(text, mimetype='text/plain; charset=utf-8')


@app.route('/external_proxy/<link_id>/')
@login_required
def external_proxy(link_id):
    """Proxy whitelisted external links so pages blocked by X-Frame-Options can still render in the work area."""
    try:
        import urllib.request
        import urllib.parse
        with open(Config.EXTERNAL_LINKS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        link = next((item for item in data.get('links', []) if item.get('id') == link_id and item.get('enabled')), None)
        if not link:
            return Response('External link not found or disabled', status=404, mimetype='text/plain')

        target_url = link.get('url') or ''
        parsed = urllib.parse.urlparse(target_url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return Response('Invalid external URL', status=400, mimetype='text/plain')

        req = urllib.request.Request(
            target_url,
            headers={
                'User-Agent': 'Mozilla/5.0 (compatible; ArthasK8sTool/1.0)',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
            content_type = resp.headers.get('Content-Type', 'text/html; charset=utf-8')

        if 'text/html' in content_type.lower():
            text = body.decode('utf-8', errors='replace')
            base_href = target_url if target_url.endswith('/') else target_url.rsplit('/', 1)[0] + '/'
            base_tag = f'<base href="{base_href}">'
            if '<head' in text.lower():
                text = re.sub(r'(<head[^>]*>)', r'\1' + base_tag, text, count=1, flags=re.IGNORECASE)
            else:
                text = base_tag + text
            body = text.encode('utf-8')
            content_type = 'text/html; charset=utf-8'

        return Response(body, status=200, headers={
            'Content-Type': content_type,
            'Cache-Control': 'no-store',
        })
    except Exception as e:
        log.warning('External proxy failed for %s: %s', link_id, e)
        return Response(f'External proxy failed: {e}', status=502, mimetype='text/plain')

CORS(app, supports_credentials=True, resources={
    r"/api/*": {
        "origins": _CORS_ORIGINS,
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    },
    r"/mcp/*": {
        "origins": "*",  # AI 客户端来自任意来源
        "methods": ["GET", "POST", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "Accept"],
    },
})

# 配置 logging — 紧凑格式：时间|级别|线程|消息
import logging as _logging

class _CompactFormatter(_logging.Formatter):
    _LEVEL_MAP = {'WARNING': 'WARN', 'CRITICAL': 'CRIT'}
    def format(self, record):
        record.levelname = self._LEVEL_MAP.get(record.levelname, record.levelname)
        tname = record.threadName or '-'
        if '(' in tname:
            tname = tname[:tname.index('(')].rstrip()
        record.threadName = tname[:14]
        return super().format(record)

_h = _logging.StreamHandler()
_h.setFormatter(_CompactFormatter('%(asctime)s|%(levelname)-4s|%(threadName)-14s|%(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
_logging.basicConfig(level=_logging.INFO, handlers=[_h])

# 自定义 werkzeug RequestHandler，在原生日志中追加耗时
import time as _time
from werkzeug.serving import WSGIRequestHandler as _BaseHandler

class _TimedRequestHandler(_BaseHandler):
    def handle_one_request(self):
        self._req_start = _time.time()
        super().handle_one_request()

    def log_request(self, code='-', size='-'):
        if self.path.startswith('/static/') or self.path.startswith('/css/') or self.path.startswith('/js/'):
            return
        elapsed = (_time.time() - getattr(self, '_req_start', _time.time())) * 1000
        _logging.getLogger('werkzeug').info(
            '%s|%s|%s|%s|%4.0fms',
            self.client_address[0], self.command, self.path, code, elapsed)

    def log(self, type, message, *args):
        getattr(_logging.getLogger('werkzeug'), type)(message, *args)

# Flask-Login 配置
login_manager = LoginManager(app)
login_manager.login_view = 'login_page'


@login_manager.unauthorized_handler
def unauthorized():
    """未登录时：API 请求返回 JSON 401，页面请求重定向到登录页"""
    if request.path.startswith('/api/'):
        return jsonify({"error": "未登录或会话已过期，请重新登录"}), 401
    return redirect('/login.html')


@login_manager.user_loader
def load_user(user_id: int):
    """Flask-Login user_loader 回调函数"""
    return User.get_by_id(user_id)


# 注册 API 蓝图
register_blueprints(app)

# 启动 task_logs 定时清理服务
def _start_cleanup_scheduler():
    """启动 task_logs 清理定时任务"""
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from services.task_logs_cleanup_service import TaskLogsCleanupService, get_cleanup_config
        
        scheduler = BackgroundScheduler()
        cleanup_service = TaskLogsCleanupService()
        
        # 读取清理配置
        cleanup_cron = get_cleanup_config('task_logs.cleanup_cron', '0 3 * * *')
        archive_cleanup_cron = get_cleanup_config('task_logs_archive.cleanup_cron', '0 4 1 * *')
        
        # 解析 cron 表达式 (格式: minute hour day month day_of_week)
        parts = cleanup_cron.split()
        if len(parts) == 5:
            scheduler.add_job(
                cleanup_service.cleanup_expired_logs,
                'cron',
                minute=parts[0],
                hour=parts[1],
                day=parts[2],
                month=parts[3],
                day_of_week=parts[4],
                id='cleanup_task_logs',
                replace_existing=True,
            )
            log.info("task_logs 清理定时任务已注册: %s", cleanup_cron)
        
        parts = archive_cleanup_cron.split()
        if len(parts) == 5:
            scheduler.add_job(
                cleanup_service.cleanup_old_archives,
                'cron',
                minute=parts[0],
                hour=parts[1],
                day=parts[2],
                month=parts[3],
                day_of_week=parts[4],
                id='cleanup_task_logs_archive',
                replace_existing=True,
            )
            log.info("task_logs_archive 清理定时任务已注册: %s", archive_cleanup_cron)
        
        scheduler.start()
        log.info("APScheduler 定时清理服务已启动")
        
    except ImportError:
        log.warning("APScheduler 未安装，task_logs 清理服务未启动。请运行: pip install apscheduler")
    except Exception as e:
        log.error("启动清理调度器失败: %s", e, exc_info=True)

# ── 启动异常检测引擎 ─────────────────────────────────────────────────────────
def _start_anomaly_detector():
    """初始化异常检测表并启动后台检测线程"""
    global _anomaly_detector
    try:
        from services.anomaly_detector import get_anomaly_detector
        detector = get_anomaly_detector(db=db)
        detector.start(interval_seconds=60)
        _anomaly_detector = detector
        log.info("异常检测引擎已启动")
    except Exception as e:
        log.error("启动异常检测引擎失败: %s", e, exc_info=True)

# ── Phase 5: 启动健康检查服务和连接恢复 ──────────────────────────────────────
def _start_phase5_services():
    """初始化 Phase 5 健康检查和连接恢复服务"""
    try:
        from services.health_check_service import HealthCheckService
        health_svc = HealthCheckService(
            db=db,
            connections=_connections,
            connections_lock=_connections_lock,
            conn_health=_conn_health,
            conn_health_lock=_conn_health_lock,
        )
        health_svc.start()
        log.info("[Phase5] HealthCheckService started")
    except Exception as e:
        log.error("[Phase5] 启动健康检查服务失败: %s", e, exc_info=True)

    try:
        from services.connection_recovery_service import ConnectionRecoveryService
        recovery_svc = ConnectionRecoveryService(db=db)
        recovery_svc.recover_on_startup()
        log.info("[Phase5] ConnectionRecoveryService: recovery on startup completed")
    except Exception as e:
        log.error("[Phase5] 启动连接恢复服务失败: %s", e, exc_info=True)




# ═══════════════════════════════════════════════════════════════════════════════
# 辅助函数

# ═══════════════════════════════════════════════════════════════════════════════

OUTPUT_DIR = Path(Config.OUTPUT_DIR)


def _load_clusters() -> List[Dict]:
    """加载集群配置（委托给 backend.app_context 统一实现）"""
    from backend.app_context import load_clusters
    return load_clusters()


def _sync_clusters_to_db():
    """启动时将 clusters.json 中的集群同步到数据库（仅补充缺失的记录）"""
    try:
        clusters = _load_clusters()
        for c in clusters:
            if not db.exists('clusters', 'id = ?', (c.get('id', ''),)):
                db.insert('clusters', {
                    'id': c.get('id', ''),
                    'name': c.get('name', ''),
                    'kubeconfig': c.get('kubeconfig', ''),
                    'context': c.get('context', ''),
                })
    except Exception as e:
        log.warning("同步 clusters 到数据库失败: %s", e)


def _make_runner(cluster_name: str) -> tuple:
    """创建 KubectlExecutor（委托给 backend.app_context）"""
    from backend.app_context import make_runner
    return make_runner(cluster_name)


# ═══════════════════════════════════════════════════════════════════════════════
# 页面路由
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/')
@app.route('/index.html')
@app.route('/index')
def index():
    """根路径 - 未登录重定向到登录页"""
    if not current_user.is_authenticated:
        return redirect('/login.html')
    return app.send_static_file('index.html')


@app.route('/login.html')
@app.route('/login')
def login_page():
    """登录页面"""
    return app.send_static_file('login.html')


@app.route('/user-management.html')
@login_required
def user_management_page():
    """用户管理页面（仅管理员）"""
    return app.send_static_file('user-management.html')


@app.route('/audit-logs.html')
@login_required
def audit_logs_page():
    """审计日志页面（仅管理员）"""
    return app.send_static_file('audit-logs.html')


@app.route('/mcp-config.html')
@login_required
def mcp_config_page():
    """MCP 接入配置页面"""
    return app.send_static_file('mcp-config.html')


@app.route('/connection-detail')
@login_required
def connection_detail_page():
    return send_from_directory('static', 'connection-detail.html')


@app.route('/terminal')
@login_required
def terminal_page():
    return send_from_directory('static', 'terminal.html')


@app.route('/monitor')
@login_required
def monitor_page():
    return send_from_directory('static', 'monitor.html')


@app.route('/filebrowser')
@login_required
def filebrowser_page():
    return send_from_directory('static', 'filebrowser.html')


@app.route('/diagnose')
@login_required
def diagnose_page():
    return send_from_directory('static', 'diagnose.html')


@app.route('/arthas-console')
@login_required
def arthas_console_page():
    return send_from_directory('static', 'arthas-console.html')


@app.route('/profiler')
@login_required
def profiler_page():
    return send_from_directory('static', 'profiler.html')


@app.route('/history')
@login_required
def history_page():
    return send_from_directory('static', 'history.html')


@app.route('/alerts')
@app.route('/alerts.html')
@login_required
def alerts_page():
    """告警中心页面"""
    return send_from_directory('static', 'alerts.html')


@app.route('/diagnosis-center')
@app.route('/diagnosis-center.html')
@login_required
def diagnosis_center_page():
    """诊断中心页面"""
    return send_from_directory('static', 'diagnosis-center.html')


@app.route('/connections')
@login_required
def connections_page():
    """连接中心页面"""
    return send_from_directory('static', 'connections.html')


@app.route('/workspace')
@login_required
def workspace_page():
    """工作区页面（终端/监控/采样/命令等）"""
    return send_from_directory('static', 'workspace.html')


@app.route('/tasks')
@login_required
def tasks_page():
    """任务中心页面（任务管理/工具箱）"""
    return send_from_directory('static', 'tasks.html')


# ═══════════════════════════════════════════════════════════════════════════════
# 保留的后端 API (待迁移的部分)
# ═══════════════════════════════════════════════════════════════════════════════

from services.runtime_health import RuntimeHealth


def _scheduler_problem():
    from api.task_center import scheduler_problem
    return scheduler_problem()


_startup_state = StartupState()
_runtime_health = RuntimeHealth(lambda: db(), OUTPUT_DIR, _scheduler_problem)


@app.get('/api/live')
def liveness():
    return jsonify(ok=True, status='alive')


@app.route('/api/health', methods=['GET'])
def health():
    """Return readiness only after preflight and all runtime services succeed."""
    snapshot = _startup_state.snapshot()
    if snapshot.status == StartupStatus.READY:
        current = _runtime_health.snapshot()
        if current['issues']:
            return jsonify(ok=False, status='degraded', reason_code=current['issues'][0],
                           **current), 503
        runtime = snapshot.checks.get('runtime', {}).get('name', 'builtin')
        database_state = snapshot.checks.get('database', {}).get('state', 'CURRENT')
        return jsonify({
            "ok": True,
            "status": "ready",
            "version": "release",
            **(current if request.args.get("details") == "1" else {}),
            "runtime": runtime,
            "database": str(database_state).lower(),
        }), 200
    status = 'initializing' if snapshot.status in {
        StartupStatus.NOT_STARTED,
        StartupStatus.INITIALIZING,
    } else 'failed'
    return jsonify({
        "ok": False,
        "status": status,
        "reason_code": snapshot.safe_reason_code or 'startup_not_ready',
    }), 503


@app.route('/api/cache/stats', methods=['GET'])
@login_required
def cache_stats():
    """缓存统计（admin only）"""
    if not current_user.is_admin:
        return jsonify({"error": "admin only"}), 403
    from services.cache_service import query_cache, config_cache
    return jsonify({
        "ok": True,
        "query_cache": query_cache.stats(),
        "config_cache": config_cache.stats(),
    })


@app.route('/api/cache/clear', methods=['POST'])
@login_required
def cache_clear():
    """清除所有缓存（admin only）"""
    if not current_user.is_admin:
        return jsonify({"error": "admin only"}), 403
    from services.cache_service import query_cache, config_cache
    query_cache.clear()
    config_cache.clear()
    return jsonify({"ok": True, "message": "Cache cleared"})


@app.route('/api/contexts', methods=['POST'])
@login_required
def get_kube_contexts():
    """获取 kubeconfig 中的 contexts"""
    from backend.core.kubectl import KubectlExecutor
    
    d = request.json or {}
    kubeconfig = d.get('kubeconfig', '')
    
    if not kubeconfig:
        return jsonify({"error": "请提供 kubeconfig 路径"}), 400
    
    try:
        runner = KubectlExecutor(kubeconfig=kubeconfig)
        contexts = runner.get_contexts()
        current = runner.get_current_context()
        return jsonify({"contexts": contexts, "current": current})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════════════════
# 集群管理 API
# ═══════════════════════════════════════════════════════════════════════════════

# 集群管理端点已移至 api/clusters.py 蓝图


@app.route('/api/check', methods=['POST'])
@login_required
def check_pod():
    """检测 Pod 内 Java 进程，返回详细列表供用户选择"""
    d = request.json or {}
    runner, err = _make_runner(d.get('cluster_name', ''))
    if err:
        return jsonify({"error": err, "java_pid": None}), 400
    
    ns = d.get('namespace', 'default')
    pod = d.get('pod_name', '')
    container = d.get('container', '')
    
    # 检测 Java 进程 (使用 jps -l 获取进程名)
    rc, out, _ = runner.exec_pod(ns, pod, container, 
        "jps -l 2>/dev/null || ps -ef 2>/dev/null | grep java | grep -v grep", timeout=10)
    
    java_processes = []
    arthas_keywords = ['arthas', 'arthas-boot', 'as-boot', 'arthas.jar', 'jps', 'sun.tools.jps']
    
    for line in out.strip().splitlines():
        line_lower = line.lower()
        # 过滤 arthas/jps 相关进程
        if any(kw in line_lower for kw in arthas_keywords):
            continue
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            pid = parts[0]
            desc = parts[1] if len(parts) > 1 else "java"
            java_processes.append({
                "pid": pid,
                "description": desc.strip()
            })
    
    # 默认选择第一个进程
    default_pid = java_processes[0]["pid"] if java_processes else None
    
    return jsonify({
        "cluster_name": d.get('cluster_name'),
        "namespace": ns,
        "pod_name": pod,
        "container": container,
        "java_pid": default_pid,
        "java_pids": [p["pid"] for p in java_processes],
        "java_processes": java_processes,  # 新增：完整进程列表
        "has_multiple_jvms": len(java_processes) > 1,  # 新增：是否有多个 JVM
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Arthas 连接管理
# ═══════════════════════════════════════════════════════════════════════════════

# 连接状态管理（委托给 backend.app_context 统一管理）
from backend.app_context import (
    connections as _connections,
    connections_lock as _connections_lock,
    conn_health as _conn_health,
    conn_health_lock as _conn_health_lock,
    recovery_status as _recovery_status,
    get_state_manager as _get_state_manager,
    set_connection_pool as _set_connection_pool,
    register_connection as _register_connection,
    unregister_connection as _unregister_connection,
    get_connection_entry as _get_connection_entry,
    ensure_connection as _ensure_connection,
    check_conn_owner as _check_conn_owner,
    get_conn as _get_conn,
    save_arthas_command as _save_arthas_command,
)
_state_manager = None
_connection_pool = None

# 注册连接池 API
from api.pool_apis import pool_bp, init_pool_api
app.register_blueprint(pool_bp, url_prefix='/api/pool')


def _initialize_connection_runtime():
    global _state_manager, _connection_pool

    _state_manager = _get_state_manager()
    _start_phase5_services()
    _connection_pool = ConnectionPool(state_manager=_state_manager, max_connections=20)
    _set_connection_pool(_connection_pool)
    _connection_pool.start_heartbeat(interval=5)
    init_pool_api(_connection_pool, db, _make_runner, _state_manager)
    log.info("连接池运行时服务已启动")


# ── Phase 5: 启动恢复（实际 Arthas 连接重建）─────────────────────────────────
# 注意：健康检查由 HealthCheckService 处理（见 _start_phase5_services）
#       TTL 清理由 ConnectionStateManager 处理（见 _state_manager 初始化）
#       此函数负责实际的 Arthas 连接重建（Pod 探活 + connect），不可移除
def _recover_connections_on_startup():
    """服务启动时从数据库恢复上次活跃的连接"""
    recovered = []
    stale = []

    try:
        rows = db.fetch_all(
            'SELECT id, cluster_name, namespace, pod_name, container_name, '
            'owner_user_id, status, level, local_port, java_pid FROM connections '
            'WHERE status IN (?, ?)',
            ('ready', 'connected')
        )
    except Exception as e:
        log.error("[recovery] Failed to load connections from DB: %s", e)
        _recovery_status["completed"] = True
        return

    for row in (rows or []):
        conn_id = row.get('id', '')
        cluster_name = row.get('cluster_name', '')
        namespace = row.get('namespace', '')
        pod_name = row.get('pod_name', '')
        container_name = row.get('container_name', '')

        if not conn_id or not cluster_name:
            continue

        try:
            runner, err = _make_runner(cluster_name)
            if err:
                log.warning("[recovery] Cannot create runner for %s: %s", conn_id, err)
                stale.append(conn_id)
                db.update('connections', {
                    'status': 'stale',
                    'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                }, 'id = ?', (conn_id,))
                continue

            # 验证 Pod 是否存活
            target = PodTarget(
                cluster_name=cluster_name,
                namespace=namespace,
                pod_name=pod_name,
                container=container_name or '',
            )

            rc, out, _ = runner._run(
                ["get", "pod", pod_name, "-n", namespace,
                 "-o", "jsonpath={.status.phase}"],
                timeout=8
            )

            if rc != 0 or not out.strip():
                log.info("[recovery] Pod %s not found or unreachable, marking stale", conn_id)
                stale.append(conn_id)
                db.update('connections', {
                    'status': 'stale',
                    'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                }, 'id = ?', (conn_id,))
                continue

            phase = out.strip()
            if phase != 'Running':
                log.info("[recovery] Pod %s phase=%s, marking stale", conn_id, phase)
                stale.append(conn_id)
                db.update('connections', {
                    'status': 'stale',
                    'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                }, 'id = ?', (conn_id,))
                continue

            # Pod 存活，尝试恢复 Arthas 连接
            conn = ArthasConnection(runner, target, state_manager=_state_manager)
            conn.connection_id = conn_id

            # 尝试连接（非阻塞验证）
            ok, msg = conn.connect()
            if ok:
                _register_connection(
                    conn_id,
                    conn,
                    owner_user_id=row.get('owner_user_id'),
                    level=row.get('level') or 'arthas',
                )
                recovered.append(conn_id)
                db.update('connections', {
                    'status': 'recovered',
                    'last_active_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                }, 'id = ?', (conn_id,))
                log.info("[recovery] Connection recovered: %s", conn_id)
            else:
                stale.append(conn_id)
                db.update('connections', {
                    'status': 'stale',
                    'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                }, 'id = ?', (conn_id,))
                log.info("[recovery] Connection stale (connect failed): %s — %s", conn_id, msg)

        except Exception as e:
            log.error("[recovery] Error recovering %s: %s", conn_id, e)
            stale.append(conn_id)

    _recovery_status["recovered"] = recovered
    _recovery_status["stale"] = stale
    _recovery_status["completed"] = True
    log.info("[recovery] Completed: %d recovered, %d stale", len(recovered), len(stale))


# 注册 Pod 连接 API（轻量级，无需 Arthas）
from api.pod_apis import register_pod_apis
register_pod_apis(app, db, _make_runner, _connections_lock, _connections)


def _check_conn_owner(conn_id: str) -> bool:
    """检查当前用户是否是连接的拥有者（admin 拥有所有权限）"""
    if current_user.is_admin:
        return True
    entry = _get_connection_entry(conn_id)
    return entry and entry.get('owner_user_id') == current_user.id


def _get_conn(conn_id: str):
    """获取连接对象(带权限检查)"""
    entry = _get_connection_entry(conn_id)
    if not entry:
        return None
    
    # 权限检查: 非 admin 只能访问自己的连接
    if not current_user.is_admin and entry.get('owner_user_id') != current_user.id:
        return None
    
    return entry.get('conn')


@app.route('/api/arthas/connect', methods=['POST'])
@login_required
def arthas_connect():
    """创建 Arthas 连接，支持指定 Java PID"""
    d = request.json or {}
    cluster_name = d.get('cluster_name', '')
    namespace = d.get('namespace', 'default')
    pod = d.get('pod_name', '')
    container = d.get('container', '')
    java_pid = d.get('java_pid')  # 新增：用户指定的 Java PID（可选）
    ttl_hours = d.get('ttl_hours', 0)  # 连接有效期（小时），0 = 不自动过期
    
    runner, err = _make_runner(cluster_name)
    if err:
        return jsonify({"error": err}), 400
    auth_err, auth_code = AuthorizationService.require_namespace_access(current_user, cluster_name, namespace)
    if auth_err:
        return jsonify(auth_err), auth_code
    
    conn_id = f"{cluster_name}/{namespace}/{pod}"
    # 非 admin 的连接 ID 带上 user_id，避免与 admin 或其他用户的连接冲突
    if not current_user.is_admin:
        conn_id = f"{cluster_name}/{namespace}/{pod}@u{current_user.id}"
    
    # 创建连接
    target = PodTarget(cluster_name=cluster_name, namespace=namespace, pod_name=pod, container=container)
    conn = ArthasConnection(runner, target, state_manager=_state_manager)
    conn.connection_id = conn_id  # ✅ 设置 connection_id 用于状态管理
    
    # 如果用户指定了 PID，设置到 agent manager 中
    if java_pid:
        conn.agent_mgr._pid = int(java_pid)
    
    try:
        ok, msg = conn.connect()
        if not ok:
            if isinstance(msg, dict):
                return jsonify({"ok": False, **msg}), 400
            return jsonify({"ok": False, "error": msg}), 400
        
        # 检测 MCP 端点是否可用
        mcp_available = conn.agent_mgr._check_mcp_available(conn.target.arthas_http_port)
        
        _register_connection(
            conn_id,
            conn,
            owner_user_id=current_user.id,
            level="arthas",
            mcp_available=mcp_available,
        )
        
        # 持久化连接到数据库（UPSERT）
        now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        if db.exists('connections', 'id = ?', (conn_id,)):
            db.update('connections', {
                'level': 'arthas',
                'local_port': conn.local_port,
                'java_pid': conn.java_pid,
                'arthas_version': conn.arthas_version,
                'status': 'ready',
                'last_ping_at': now_ts,
                'last_active_at': now_ts,
                'ttl_hours': ttl_hours,
                'owner_user_id': current_user.id,
                'updated_at': now_ts,
            }, 'id = ?', (conn_id,))
        else:
            db.insert('connections', {
                'id': conn_id,
                'cluster_name': cluster_name,
                'namespace': namespace,
                'pod_name': pod,
                'container_name': '',
                'level': 'arthas',
                'local_port': conn.local_port,
                'java_pid': conn.java_pid,
                'arthas_version': conn.arthas_version,
                'status': 'ready',
                'last_ping_at': now_ts,
                'last_active_at': now_ts,
                'ttl_hours': ttl_hours,
                'owner_user_id': current_user.id,
                'updated_at': now_ts,
            })
        
        from services.audit_service import AuditService
        AuditService.log_connection_created(current_user.id, conn_id, pod, namespace)
        
        return jsonify({
            "ok": True,
            "conn_id": conn_id,  # DEPRECATED: use connection_id instead (remove in v2.0)
            "connection_id": conn_id,
            "local_port": conn.local_port,
            "java_pid": conn.java_pid,  # 返回实际连接的 PID
            "http_url": f"http://localhost:{conn.local_port}",
            "arthas_version": conn.arthas_version,  # Arthas 版本号
            "arthas_address": conn.arthas_address,   # Arthas HTTP 地址
            "mcp_available": mcp_available,  # MCP 端点是否可用
            "message": msg
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/arthas/disconnect', methods=['POST'])
@login_required
def arthas_disconnect():
    """断开 Arthas 连接"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    
    if _get_connection_entry(conn_id):
        if not _check_conn_owner(conn_id):
            return jsonify({"state": "FAILED", "message": "无权操作此连接"}), 403
        if delete_idle_connection(db, conn_id, owner_id=None if current_user.is_admin else current_user.id) is None:
            return jsonify(state="FAILED", message=SAMPLING_BUSY, error=SAMPLING_BUSY), 409
        _unregister_connection(conn_id)
        
        # 解析 conn_id
        parts = conn_id.split('/')
        if len(parts) >= 3:
            pod = parts[2]
            namespace = parts[1]
            from services.audit_service import AuditService
            AuditService.log_connection_deleted(current_user.id, conn_id, pod, namespace)
        
        return jsonify({"ok": True})
    
    return jsonify({"error": "连接不存在"}), 404


def _ensure_connection(conn_id: str, d: dict):
    """确保连接存在，若内存中不存在则自动重建（线程安全）"""
    entry = _get_connection_entry(conn_id) if conn_id else None
    if entry:
        if not _check_conn_owner(conn_id):
            return None, "无权操作此连接"
        conn = ProfilerAccess(current_user).connection(entry)
        if not conn:
            return None, "无权操作此连接"
        return conn, None

    # 从请求参数中提取连接信息并自动重建
    cluster_name = d.get('cluster_name', '')
    namespace = d.get('namespace', '')
    pod = d.get('pod_name', '')
    container = d.get('container', '')

    # ✅ 修复: 优先从 conn_id 解析连接信息（比请求参数更可靠）
    # conn_id 格式: {cluster}/{namespace}/{pod} 或 {cluster}/{namespace}/{pod}@u{user_id}
    if conn_id:
        parts = conn_id.split('/')
        if len(parts) >= 3 and not cluster_name:
            cluster_name = parts[0]
        if len(parts) >= 2 and not namespace:
            namespace = parts[1]
        if len(parts) >= 3:
            pod_part = parts[2].split('@')[0]  # 去掉 @u{user_id} 后缀
            if not pod:
                pod = pod_part

    # 兜底默认值
    if not namespace:
        namespace = 'default'

    if not conn_id:
        conn_id = f"{cluster_name}/{namespace}/{pod}"
        # 非 admin 的连接 ID 带上 user_id，避免与 admin 或其他用户的连接冲突
        if not current_user.is_admin:
            conn_id = f"{cluster_name}/{namespace}/{pod}@u{current_user.id}"

    if not cluster_name or not pod:
        return None, "连接不存在且缺少连接参数，请重新连接"

    # 检查用户是否有权访问该集群（非 admin 只能连接分配给自己的集群）
    if not current_user.is_admin:
        user_clusters = db.fetch_all(
            'SELECT cluster_id FROM user_clusters WHERE user_id = ?',
            (current_user.id,)
        )
        allowed_cluster_ids = {r['cluster_id'] for r in user_clusters}
        clusters = _load_clusters()
        target_cluster = next((c for c in clusters if c.get('name') == cluster_name), None)
        if not target_cluster or target_cluster.get('id') not in allowed_cluster_ids:
            return None, "无权访问此集群"

        if not AuthorizationService.can_access_namespace(current_user, cluster_name, namespace):
            return None, "无权访问此命名空间"

    # 尝试自动重建连接
    runner, err = _make_runner(cluster_name)
    if err:
        return None, f"连接已丢失，自动重连失败: {err}"

    target = PodTarget(cluster_name=cluster_name, namespace=namespace, pod_name=pod, container=container)
    conn = ArthasConnection(runner, target, state_manager=_state_manager)
    conn.connection_id = conn_id  # ✅ 设置 connection_id 用于状态管理
    
    log.info("[_ensure_connection] 开始建立连接, conn_id=%s", conn_id)
    
    # ✅ 关键修复: 先建立 Pod 连接
    try:
        ok, msg = conn.pod_conn.connect()
        log.info("[_ensure_connection] Pod 连接结果: ok=%s, msg=%s", ok, msg)
    except Exception as e:
        log.error("[_ensure_connection] Pod 连接异常: %s", e, exc_info=True)
        return None, f"连接已丢失，自动重连失败: {str(e)}"
    
    if not ok:
        # msg 可能是字符串或字典
        err_str = msg.get("message", str(msg)) if isinstance(msg, dict) else msg
        return None, f"连接已丢失，自动重连失败: {err_str}"
    
    # ✅ 同步 Pod 连接状态到 ArthasConnection
    conn._pod_connected = True
    conn._healthy = True
    conn._runtime_info = conn.pod_conn._runtime_info
    conn._pod_phase = conn.pod_conn._pod_phase
    
    # ✅ 关键修复: 再建立 Arthas 连接（connect_arthas 内部已处理 REINSTALL_NEEDED 重试）
    log.info("[_ensure_connection] 开始建立 Arthas 连接...")
    ok2, msg2 = conn.connect_arthas(timeout=30)
    log.info("[_ensure_connection] Arthas 连接结果: ok=%s, msg=%s, msg_type=%s", ok2, msg2, type(msg2).__name__)
    
    if not ok2:
        err_str = msg2.get("message", str(msg2)) if isinstance(msg2, dict) else msg2
        return None, f"连接已丢失，自动重连失败: {err_str}"

    # ✅ Arthas 连接成功,更新数据库中的元数据
    with _connections_lock:
        now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        if db.exists('connections', 'id = ?', (conn_id,)):
            db.update('connections', {
                'level': 'arthas',
                'local_port': conn.local_port,
                'java_pid': conn.java_pid,
                'arthas_version': conn.arthas_version,
                'status': 'ready',
                'last_ping_at': now_ts,
                'last_active_at': now_ts,
                'owner_user_id': current_user.id,
                'updated_at': now_ts,
            }, 'id = ?', (conn_id,))
        else:
            db.insert('connections', {
                'id': conn_id,
                'cluster_name': cluster_name,
                'namespace': namespace,
                'pod_name': pod,
                'container_name': '',
                'level': 'arthas',
                'local_port': conn.local_port,
                'java_pid': conn.java_pid,
                'arthas_version': conn.arthas_version,
                'status': 'ready',
                'last_ping_at': now_ts,
                'last_active_at': now_ts,
                'owner_user_id': current_user.id,
                'updated_at': now_ts,
            })
        
        _register_connection(conn_id, conn, owner_user_id=current_user.id, level="arthas")
    log.info("Auto-reconnected: %s", conn_id)
    return conn, None


@app.route('/api/arthas/exec', methods=['POST'])
@login_required
def arthas_exec():
    """Retired raw command entry; use the governed diagnosis action chain."""
    return gone_response()


def _save_arthas_command(conn_id: str, command: str, output: str = None, error: str = None):
    """保存 Arthas 命令历史"""
    user_id = current_user.id if current_user.is_authenticated else None
    db.insert('arthas_command_logs', {
        'connection_id': conn_id,
        'user_id': user_id,
        'command': command,
        'output': output,
        'error': error
    })


@app.route('/api/arthas/status', methods=['POST'])
@login_required
def arthas_status():
    """获取 Arthas 连接状态"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    
    conn = _get_conn(conn_id)
    if not conn:
        return jsonify({"connected": False})
    
    if not _check_conn_owner(conn_id):
        return jsonify({"connected": False, "message": "无权访问此连接"})
    
    return jsonify({
        "connected": conn.is_alive() if hasattr(conn, 'is_alive') else True,
        "local_port": conn.local_port if hasattr(conn, 'local_port') else 0,
        "java_pid": conn.java_pid if hasattr(conn, 'java_pid') else None,
    })


@app.route('/api/arthas/connections/cleanup-stale', methods=['POST'])
@login_required
def cleanup_stale_connections():
    """真正清理失效连接：断开内存连接、删除 Pod/Arthas 状态和数据库记录。"""
    d = request.json or {}
    conn_ids = d.get('connection_ids') or d.get('conn_ids') or []
    if not isinstance(conn_ids, list):
        return jsonify({'error': 'connection_ids 必须是数组'}), 400

    cleaned = []
    denied = []
    busy = []
    for conn_id in conn_ids:
        if not conn_id:
            continue

        row = db.fetch_one('SELECT owner_user_id FROM connections WHERE id = ?', (conn_id,))
        if row and not current_user.is_admin and row.get('owner_user_id') != current_user.id:
            denied.append(conn_id)
            continue
        if conn_id in _connections and not _check_conn_owner(conn_id):
            denied.append(conn_id)
            continue

        if delete_idle_connection(db, conn_id, owner_id=None if current_user.is_admin else current_user.id) is None:
            busy.append(conn_id)
            continue
        _unregister_connection(conn_id)

        cleanup_pod = getattr(app, 'cleanup_pod_connection_by_id', None)
        if cleanup_pod:
            cleanup_pod(conn_id)

        cleaned.append(conn_id)

    result = dict(cleaned=cleaned, denied=denied, busy=busy, count=len(cleaned))
    if busy or denied:
        reason = SAMPLING_BUSY if busy else "部分连接无权操作"
        return jsonify(ok=False, error=f"已清理 {len(cleaned)} 个连接。{reason}，请刷新列表", **result), 409 if busy else 403
    return jsonify(ok=True, **result)


@app.route('/api/arthas/connections/check', methods=['POST'])
@login_required
def check_connections_health():
    """批量检查连接列表的健康状态，检测 Pod 是否存在、Arthas 是否存活"""
    d = request.json or {}
    conn_list = d.get('connections', [])  # [{id, cluster_name, namespace, pod_name}, ...]
    
    results = {}
    for c in conn_list:
        conn_id = c.get('id', '')
        cluster_name = c.get('cluster_name', '')
        namespace = c.get('namespace', '')
        pod_name = c.get('pod_name', '')
        
        status = {'alive': False, 'pod_exists': None, 'reason': ''}
        
        # 1. 检查后端内存中的连接是否存活
        conn = _get_conn(conn_id)
        if conn:
            try:
                status['alive'] = conn.is_alive() if hasattr(conn, 'is_alive') else bool(getattr(conn, '_healthy', True))
            except Exception:
                status['alive'] = bool(getattr(conn, '_healthy', False))
            if not status['alive']:
                status['reason'] = 'arthas_unreachable'
        else:
            row = db.fetch_one('SELECT status, level, local_port, java_pid, arthas_version FROM connections WHERE id = ?', (conn_id,))
            if row and row.get('level') == 'arthas' and row.get('status') in ('ready', 'connected'):
                # 后端内存连接可能因页面刷新/进程恢复短暂缺失；保留数据库 ready 的 Arthas 连接为可恢复态。
                status['alive'] = True
                status['reason'] = 'db_ready'
        
        # 2. 检查 Pod 是否存在（kubectl get pod）
        if cluster_name and namespace and pod_name:
            try:
                runner, err = _make_runner(cluster_name)
                if not err:
                    rc, out, _ = runner._run(
                        ["get", "pod", pod_name, "-n", namespace,
                         "-o", "jsonpath={.status.phase}"],
                        timeout=8
                    )
                    if rc == 0 and out.strip():
                        phase = out.strip()
                        status['pod_exists'] = True
                        status['pod_phase'] = phase
                        if phase not in ('Running',):
                            status['reason'] = f'pod_{phase.lower()}'
                    else:
                        status['pod_exists'] = False
                        status['reason'] = 'pod_not_found'
                else:
                    status['pod_exists'] = None
                    status['reason'] = 'cluster_unavailable'
            except Exception as e:
                status['pod_exists'] = None
                status['reason'] = f'check_error: {str(e)[:80]}'
        
        results[conn_id] = status
    
    return jsonify({'results': results})


# ── Phase 5: 健康状态查询 ────────────────────────────────────────────────

@app.route('/api/arthas/connections/health', methods=['GET'])
@login_required
def get_connections_health():
    """返回所有连接的后台健康检查状态"""
    with _conn_health_lock:
        health_snapshot = dict(_conn_health)

    # 只返回当前用户有权限查看的连接健康状态
    result = {}
    for conn_id, health in health_snapshot.items():
        entry = _connections.get(conn_id)
        if entry:
            # 权限检查
            if not current_user.is_admin and entry.get('owner_user_id') != current_user.id:
                continue
        result[conn_id] = health

    return jsonify({
        "ok": True,
        "health": result,
        "checked_at": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    })


# ── Phase 5: TTL 手动清理 ──────────────────────────────────────────────

@app.route('/api/arthas/connections/cleanup-ttl', methods=['POST'])
@login_required
def cleanup_ttl_connections():
    """手动触发 TTL 过期连接清理"""
    d = request.json or {}
    threshold_minutes = d.get('threshold_minutes', 30)
    now = datetime.now()
    cleaned = []

    # 查找过期连接
    rows = db.fetch_all(
        'SELECT id, last_active_at, ttl_hours, owner_user_id FROM connections '
        'WHERE status NOT IN (?, ?) AND last_active_at IS NOT NULL',
        ('disconnected', 'failed')
    )

    for row in (rows or []):
        conn_id = row.get('id', '')
        last_active = row.get('last_active_at')
        ttl_hours = row.get('ttl_hours', 0)

        if not last_active:
            continue

        # 权限检查
        if not current_user.is_admin and row.get('owner_user_id') != current_user.id:
            continue

        # 使用自定义 TTL 或手动传入的阈值
        if ttl_hours and ttl_hours > 0:
            ttl_min = ttl_hours * 60
        else:
            ttl_min = threshold_minutes

        try:
            last_active_dt = datetime.fromisoformat(last_active.replace('Z', '+00:00'))
            if last_active_dt.tzinfo is None:
                from datetime import timezone as _tz
                last_active_dt = last_active_dt.replace(tzinfo=_tz.utc)
            elapsed_minutes = (datetime.now(_tz.utc) - last_active_dt).total_seconds() / 60
            if elapsed_minutes <= ttl_min:
                continue
        except (ValueError, TypeError):
            continue

        # 清理内存
        _unregister_connection(conn_id)

        # 清理健康记录
        with _conn_health_lock:
            _conn_health.pop(conn_id, None)

        # 清理数据库
        db.update('connections', {
            'status': 'disconnected',
            'updated_at': now.strftime('%Y-%m-%d %H:%M:%S'),
        }, 'id = ?', (conn_id,))
        cleaned.append(conn_id)

    return jsonify({
        "ok": True,
        "cleaned": cleaned,
        "count": len(cleaned),
        "threshold_minutes": threshold_minutes,
    })


# ── Phase 5: 连接恢复状态 ─────────────────────────────────────────────

@app.route('/api/arthas/connections/recovery-status', methods=['GET'])
@login_required
def get_recovery_status():
    """返回连接恢复状态"""
    return jsonify({
        "success": True,
        "recovery": {
            "completed": _recovery_status.get("completed", False),
            "recovered": _recovery_status.get("recovered", []),
            "stale": _recovery_status.get("stale", []),
            "recovered_count": len(_recovery_status.get("recovered", [])),
            "stale_count": len(_recovery_status.get("stale", [])),
        },
    })
@app.route('/api/arthas/commands', methods=['GET'])
@login_required
def get_arthas_commands():
    """获取 Arthas 命令历史"""
    conn_id = request.args.get('connection_id', '')
    limit = int(request.args.get('limit', 100))
    
    if not conn_id:
        return jsonify({"error": "connection_id 必填"}), 400
    
    # 非 admin 只能查看自己的命令历史
    if current_user.is_admin:
        commands = db.fetch_all(
            'SELECT command, output, error, timestamp FROM arthas_command_logs WHERE connection_id = ? ORDER BY timestamp DESC LIMIT ?',
            (conn_id, limit)
        )
    else:
        commands = db.fetch_all(
            'SELECT command, output, error, timestamp FROM arthas_command_logs WHERE connection_id = ? AND user_id = ? ORDER BY timestamp DESC LIMIT ?',
            (conn_id, current_user.id, limit)
        )
    return jsonify({"success": True, "commands": [dict(c) for c in (commands or [])]})


# ── Arthas Session 命令 ─────────────────────────────────────────────────────────

@app.route('/api/arthas/session/create', methods=['POST'])
@login_required
def arthas_session_create():
    """创建 Arthas 会话"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    
    conn, err = _ensure_connection(conn_id, d)
    if err:
        return jsonify({"state": "FAILED", "message": err}), 400
    
    if not conn or not hasattr(conn, 'http_client') or not conn.http_client:
        return jsonify({"state": "FAILED", "message": "未连接"}), 400
    
    try:
        result = conn.http_client.init_session() if hasattr(conn.http_client, 'init_session') else {"state": "FAILED", "message": "不支持会话模式"}
        return jsonify(result)
    except Exception as e:
        return jsonify({"state": "FAILED", "message": str(e)}), 500


@app.route('/api/arthas/session/exec', methods=['POST'])
@login_required
def arthas_session_exec():
    """Retired raw session command entry; use governed actions."""
    return gone_response()


@app.route('/api/arthas/session/pull', methods=['POST'])
@login_required
def arthas_session_pull():
    """拉取会话输出"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    session_id = d.get('session_id', '')
    consumer_id = d.get('consumer_id', '')
    
    conn, err = _ensure_connection(conn_id, d)
    if err or not conn or not hasattr(conn, 'http_client'):
        return jsonify({"state": "FAILED", "message": err or "未连接"}), 400
    
    try:
        result = conn.http_client.pull_results(session_id, consumer_id) if hasattr(conn.http_client, 'pull_results') else {"state": "FAILED", "message": "不支持会话模式"}
        return jsonify(result)
    except Exception as e:
        return jsonify({"state": "FAILED", "message": str(e)}), 500


@app.route('/api/arthas/session/interrupt', methods=['POST'])
@login_required
def arthas_session_interrupt():
    """中断会话命令"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    session_id = d.get('session_id', '')
    
    conn, err = _ensure_connection(conn_id, d)
    if err or not conn or not hasattr(conn, 'http_client'):
        return jsonify({"state": "FAILED", "message": err or "未连接"}), 400
    
    try:
        result = conn.http_client.interrupt_job(session_id) if hasattr(conn.http_client, 'interrupt_job') else {"state": "FAILED", "message": "不支持会话模式"}
        return jsonify(result)
    except Exception as e:
        return jsonify({"state": "FAILED", "message": str(e)}), 500


@app.route('/api/arthas/session/close', methods=['POST'])
@login_required
def arthas_session_close():
    """关闭会话"""
    d = request.json or {}
    conn_id = d.get('conn_id') or d.get('connection_id') or ''
    session_id = d.get('session_id', '')
    
    conn, err = _ensure_connection(conn_id, d)
    if err or not conn or not hasattr(conn, 'http_client'):
        return jsonify({"state": "FAILED", "message": err or "未连接"}), 400
    
    try:
        result = conn.http_client.close_session(session_id) if hasattr(conn.http_client, 'close_session') else {"state": "FAILED", "message": "不支持会话模式"}
        return jsonify(result)
    except Exception as e:
        return jsonify({"state": "FAILED", "message": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════════════════
# 性能分析任务
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/profile/start', methods=['POST'])
@login_required
def start_profiler():
    """启动性能分析任务（委托 ProfilerService，保持旧版响应格式）"""
    from services.profiler_service import get_profiler_service

    try:
        d = request.json or {}
        conn_id = d.get('conn_id') or d.get('connection_id') or ''
        task_type = d.get('mode') or d.get('type', 'profiler')
        duration = int(d.get('duration', 60))
        fmt = d.get('format', 'html')
        if task_type == 'jfr':
            event = d.get('event', d.get('jfr_settings', 'default'))
        elif task_type in ('threaddump', 'heapdump'):
            event = d.get('event', task_type)
        else:
            event = d.get('event', 'cpu')

        entry = _get_connection_entry(conn_id) if conn_id else None
        if not entry:
            return jsonify(state="FAILED", message="连接已失效，请重新选择采样目标"), 409
        conn = ProfilerAccess(current_user).connection(entry)
        if not conn:
            return jsonify(state="FAILED", message="无权操作此连接"), 403
        for field in ("cluster_name", "namespace", "pod_name", "container"):
            if d.get(field) and d[field] != getattr(conn.target, field, None):
                return jsonify(state="FAILED", message="采样目标已变化，请重新确认"), 409

        conn_id = getattr(conn, 'connection_id', None) or conn_id or f"{d.get('cluster_name','')}/{d.get('namespace','default')}/{d.get('pod_name','')}"

        user_id = current_user.id if current_user.is_authenticated else None
        svc = get_profiler_service()
        task_id = svc.create_task(
            connection_id=conn_id,
            task_type=task_type,
            event=event,
            duration=duration,
            fmt=fmt,
            user_id=user_id,
            connection=conn,
        )

        from services.audit_service import AuditService
        AuditService.log_task_created(user_id, task_id, task_type)

        result = svc.start_task(task_id, conn_obj=conn)
        if not result.get('success'):
            reason = result.get("message", "启动失败")
            code = 409 if reason in {"sampling_busy", "sampling_recovery_required", "sampling_target_changed"} else 503
            messages = {
                "sampling_busy": "该 Pod 正在采样，请等待当前任务结束",
                "sampling_recovery_required": "上次采样未确认结束，请核对目标 JVM 和任务记录后再试",
                "sampling_target_changed": "采样目标已变化，请重新选择连接",
                "output_disk_low": "采集盘可用空间不足，请清理后再试",
                "output_unwritable": "采集目录不可写，请检查目录和权限",
            }
            return jsonify(state="FAILED", message=messages.get(reason, reason), reason_code=reason), code

        return jsonify({"ok": True, "task_id": task_id, "connection_id": conn_id})

    except Exception as e:
        log.error("start_profiler failed: %s", e, exc_info=True)
        return jsonify({"state": "FAILED", "message": f"启动采样任务失败: {str(e)}"}), 500


@app.route('/api/profile/<task_id>', methods=['GET'])
@login_required
def get_profile_status(task_id: str):
    """获取任务状态 + 关联日志（供前端轮询使用）"""
    from services.profiler_service import get_profiler_service

    bound, denied = checked_task(task_id)
    if denied:
        return denied
    svc = get_profiler_service()
    result = svc.get_task_status(task_id)
    if not result.get('success'):
        return jsonify({"error": result.get('message', '任务不存在'), "status": "failed"}), 404

    task = result['task']
    if task.get("id") != task_id or task.get("connection_id") != bound.get("connection_id"):
        return jsonify(error="采样任务绑定已变化，请刷新"), 409
    current, denied = checked_task(task_id)
    if denied:
        return denied
    if (current.get("connection_id") != task.get("connection_id")
            or (current.get("run_id") or "") != (task.get("run_id") or "")
            or svc.public_status(current) != task.get("status")):
        return jsonify(error="采样任务状态或绑定已变化，请刷新"), 409
    logs = []
    workflow_logs = task.get('workflow_logs') or []
    if workflow_logs:
        logs = [
            {
                "time": entry.get("time", ""),
                "level": entry.get("level", "info"),
                "message": entry.get("message", ""),
                "timestamp": entry.get("timestamp", ""),
            }
            for entry in workflow_logs
        ]
    elif task.get('message'):
        logs = [{
            "time": "",
            "message": task['message'],
            "level": "info",
            "timestamp": task.get('updated_at', ''),
        }]

    output_file = None
    if task["status"] == "completed":
        row = db.fetch_one(ARTIFACT_QUERY + " WHERE pt.id = ?", (task_id,))
        if not row or not ProfilerAccess(current_user).allows(row):
            return jsonify(error="采样任务不可访问"), 403
        if (row["connection_id"] != task["connection_id"] or row["status"] != "completed"
                or (row.get("run_id") or "") != (task.get("run_id") or "")
                or row["output_path"] != task.get("output_path")):
            return jsonify(error="采样任务状态或绑定已变化，请刷新"), 409
        try:
            path = artifact_path(OUTPUT_DIR, row)
        except ValueError:
            path = None
        # Existence and recorded binding only; actual download still verifies
        # the publication receipt and integrity rather than hashing on every poll.
        if path:
            output_file = path.name

    response = jsonify({
        "task_id": task["id"],
        "connection_id": task["connection_id"],
        "status": task['status'],
        "recovery_required": task.get("recovery_required", False),
        "type": task.get('type', ''),
        "event": task.get('event', ''),
        "duration": task.get('duration', 60),
        "progress": task.get('progress', 0),
        "message": task.get('message', ''),
        "sampling_started_at": task.get('sampling_started_at', ''),
        "elapsed_seconds": task.get('elapsed_seconds'),
        "output_file": output_file,
        "logs": logs,
        "created_at": task.get('created_at', ''),
        "updated_at": task.get('updated_at', ''),
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route('/api/profile/status', methods=['POST'])
@login_required
def profile_status():
    """查询采样任务状态（profiler.js 组件使用）"""
    from services.profiler_service import get_profiler_service

    d = request.json or {}
    task_id = d.get('task_id', '')

    _, denied = checked_task(task_id)
    if denied:
        return denied
    svc = get_profiler_service()
    result = svc.get_task_status(task_id)
    if not result.get('success'):
        return jsonify({"status": "not_found", "error": result.get('message', '任务不存在')}), 404

    task = result['task']
    logs = []
    if task.get('message'):
        logs = [task['message']]

    return jsonify({
        "status": task['status'],
        "recovery_required": task.get("recovery_required", False),
        "logs": logs,
        "progress": task.get('progress', 0),
    })


@app.route('/api/profile/stop', methods=['POST'])
@login_required
def stop_profiler():
    """停止正在运行的采样任务"""
    from services.profiler_service import get_profiler_service

    d = request.json or {}
    task_id = d.get('task_id', '')

    _, denied = checked_task(task_id)
    if denied:
        return denied
    svc = get_profiler_service()
    result = svc.stop_task(task_id)
    if not result.get('success'):
        task = db.fetch_one('SELECT status FROM profiler_tasks WHERE id = ?', (task_id,))
        if not task:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"ok": False, "msg": result.get('message', '无法停止')})

    return jsonify({"ok": True, "status": "cancelling"})


# ── 采样日志 CRUD ──
@app.route('/api/profile/logs', methods=['POST'])
@login_required
def save_profiler_log():
    """更新任务进度消息"""
    d = request.json or {}
    task_id = d.get('task_id', '') or d.get('connection_id', '')
    message = d.get('message', '')
    progress = d.get('progress')  # 可选
    
    if not task_id:
        return jsonify({"error": "task_id 必填"}), 400
    
    task, denied = checked_task(task_id)
    if denied:
        return denied
    if task.get('run_id') or task['status'] != 'running':
        return jsonify(error="任务状态不允许写入"), 409
    update_data = {'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    if message:
        update_data['message'] = message
    if progress is not None:
        update_data['progress'] = int(progress)
    
    db.update('profiler_tasks', update_data, "id = ? AND status = 'running' AND run_id IS NULL", (task_id,))
    return jsonify({"ok": True})


@app.route('/api/profile/logs/<path:connection_id>', methods=['GET'])
@login_required
def get_profiler_logs(connection_id):
    """获取连接的采样任务日志"""
    access = ProfilerAccess(current_user)
    rows = db.fetch_all(
        'SELECT id, user_id, cluster_name, namespace, status, message, progress, created_at, updated_at '
        'FROM profiler_tasks WHERE connection_id = ? ORDER BY created_at DESC LIMIT 20',
        (connection_id,)
    )
    tasks = [row for row in rows if access.allows(row)]
    return jsonify({
        "connection_id": connection_id,
        "tasks": tasks or [],
        "count": len(tasks) if tasks else 0,
    })


@app.route('/api/profile/logs/<path:connection_id>', methods=['DELETE'])
@login_required
def clear_profiler_logs(connection_id):
    """清除连接的采样日志记录（保留任务记录）"""
    try:
        access = ProfilerAccess(current_user)
        rows = db.fetch_all(
            "SELECT id, user_id, cluster_name, namespace FROM profiler_tasks WHERE connection_id = ? "
            "AND run_id IS NULL AND status IN ('failed', 'cancelled', 'stopped')", (connection_id,)
        )
        for row in rows:
            if access.allows(row):
                db.update('profiler_tasks', {'message': ''},
                          "id = ? AND run_id IS NULL AND status IN ('failed', 'cancelled', 'stopped')",
                          (row['id'],))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/profile/tasks', methods=['GET'])
@login_required
def list_profiler_tasks():
    """获取性能分析任务列表"""
    conn_id = request.args.get('conn_id', '')
    from services.profiler_recovery import interrupted_attempt
    from services.profiler_service import get_profiler_service
    service = get_profiler_service()
    access = ProfilerAccess(current_user)
    query = ARTIFACT_QUERY + " WHERE 1=1"
    params = []
    if conn_id:
        query += " AND pt.connection_id = ?"
        params.append(conn_id)
    if not current_user.is_admin:
        query += " AND pt.user_id = ?"
        params.append(current_user.id)
    tasks = []
    for t in db.fetch_all(query + " ORDER BY (pt.status IN ('starting','running')) DESC, pt.created_at DESC LIMIT 50", tuple(params)):
        if not access.allows(t):
            continue
        try:
            path = artifact_path(OUTPUT_DIR, t)
        except ValueError:
            path = None
        has_file = path is not None
        recovery_required = service.needs_recovery(t)
        file_name = path.name if path else ""

        tasks.append({
            'id': t.get('id', ''),
            'status': service.public_status(t),
            'progress': t.get('progress', 0),
            'message': t.get('message', ''),
            'created_at': t.get('created_at', ''),
            'updated_at': t.get('updated_at', ''),
            'has_file': has_file,
            'recovery_required': recovery_required,
            'can_inspect_recovery': current_user.is_admin and recovery_required and bool(interrupted_attempt(db, t)),
            'file_name': file_name,
            'username': t.get('username') or '-',
            'config': {
                'cluster': t.get('cluster_name', ''),
                'namespace': t.get('namespace', ''),
                'pod': t.get('pod_name', ''),
                'mode': t.get('mode', t.get('type', 'profiler')),
                'type': t.get('type', 'profiler'),
                'event': t.get('event', ''),
                'duration': t.get('duration', 60),
                'format': t.get('format', 'html'),
            }
        })

    return jsonify(tasks)


@app.route('/api/profile/tasks/<task_id>', methods=['GET'])
@login_required
def get_profiler_task(task_id: str):
    """获取任务详情"""
    from services.profiler_service import get_profiler_service

    _, denied = checked_task(task_id)
    if denied:
        return denied
    svc = get_profiler_service()
    result = svc.get_task_status(task_id)
    if not result.get('success'):
        return jsonify({"error": result.get('message', '任务不存在')}), 404

    task = result['task']

    task['config'] = {
        'cluster': task.get('cluster_name', ''),
        'namespace': task.get('namespace', ''),
        'pod': task.get('pod_name', ''),
        'mode': task.get('mode', task.get('type', 'profiler')),
        'type': task.get('type', 'profiler'),
        'event': task.get('event', ''),
        'duration': task.get('duration', 60),
        'format': task.get('format', 'html'),
    }

    return jsonify({"task": task})


@app.route('/api/profile', methods=['GET'])
@login_required
def list_profiles():
    """获取采样任务列表（兼容旧接口）"""
    return list_profiler_tasks()


@app.route('/api/profile/<task_id>/cancel', methods=['POST'])
@login_required
def cancel_profiler_task(task_id: str):
    """取消采样任务"""
    from services.profiler_service import get_profiler_service

    _, denied = checked_task(task_id)
    if denied:
        return denied
    svc = get_profiler_service()
    result = svc.stop_task(task_id)
    if not result.get('success'):
        task = db.fetch_one('SELECT status FROM profiler_tasks WHERE id = ?', (task_id,))
        if not task:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"ok": False, "msg": result.get('message', '无法取消')})

    return jsonify({"ok": True, "status": "cancelling"})


@app.route('/api/profile/<task_id>/download', methods=['GET'])
@login_required
def download_profiler_result(task_id: str):
    """下载采样结果文件"""
    return _profile_result(task_id, summary=False)


@app.get('/api/profile/<task_id>/cpu-summary')
@login_required
def cpu_summary(task_id: str):
    response = app.make_response(_profile_result(task_id, summary=True))
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _profile_result(task_id, *, summary):
    task = db.fetch_one(ARTIFACT_QUERY + " WHERE pt.id = ?", (task_id,))
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    if not ProfilerAccess(current_user).allows(task):
        return jsonify({"error": "无权限"}), 403
    if task["status"] != "completed":
        return jsonify({"error": "任务未完成"}), 409 if summary else 400
    try:
        path = artifact_path(OUTPUT_DIR, task)
    except ValueError:
        return managed_path_forbidden_response()
    if path:
        if summary:
            return _cpu_summary_response(path, task)
        return _deliver_profile(path, [task], task_id)

    return jsonify({"error": "采样结果文件不存在，可能文件已被清理或下载失败"}), 404


def _read_cpu_profile(path, task, counts):
    from services.evidence_parsers.cpu_profile import SUMMARY_MAX_BYTES, ProfileTooLarge, cpu_summary_facts

    if (task.get("event") != "cpu" or task.get("format") != "collapsed"
            or path.suffix.lower() != ".collapsed" or task.get("mode") not in ("profiler", "cpu")):
        return jsonify(error="仅支持 CPU 折叠栈，请下载原始文件查看"), 415
    try:
        if path.stat().st_size > SUMMARY_MAX_BYTES:
            raise ProfileTooLarge
        with open_verified(db, OUTPUT_DIR, path, [task], require_receipt=True) as stream:
            result = cpu_summary_facts(stream.read(SUMMARY_MAX_BYTES + 1), self_counts=counts)
    except ArtifactMismatch:
        return jsonify(error="采样文件缺少发布凭据或内容不符，无法生成摘要"), 409
    except ProfileTooLarge:
        return jsonify(error="折叠栈超过在线分析上限，请下载完整文件分析"), 413
    except (ValueError, OverflowError):
        return jsonify(error="折叠栈数据无效或没有有效样本，无法判断热点"), 422
    except SnapshotUnavailable:
        return jsonify(error="临时空间不足，无法读取采样快照"), 507
    except OSError:
        return jsonify(error="采样文件不可用"), 404
    return dict(**result, task_id=task["id"], pod=task["pod_name"], cluster=task["cluster_name"],
                namespace=task["namespace"], created_at=task["created_at"], duration=task["duration"])


def _cpu_summary_response(path, task):
    from services.audit_service import AuditService
    from services.evidence_parsers.cpu_profile import compare_cpu_samples

    pair = [(path, task)]
    other_id = request.args.get("compare_with")
    if other_id is not None:
        if not other_id or other_id == task["id"]:
            return jsonify(error="请选择两次不同的采样"), 400
        other = db.fetch_one(ARTIFACT_QUERY + " WHERE pt.id = ?", (other_id,))
        if not other or not ProfilerAccess(current_user).allows(other):
            return jsonify(error="对比任务不可访问"), 403
        if other["status"] != "completed":
            return jsonify(error="对比任务尚未完成"), 409
        for key in ("cluster_name", "namespace", "pod_name"):
            if not task[key] or task[key] != other[key]:
                if key == "pod_name":
                    return jsonify(error="Pod 不同，可能已发生滚动发布。请分别查看摘要，核对版本和流量后再评估。"), 409
                return jsonify(error="请选择同一集群和命名空间下的采样"), 409
        try:
            other_path = artifact_path(OUTPUT_DIR, other)
        except ValueError:
            return managed_path_forbidden_response()
        if not other_path:
            return jsonify(error="对比文件不存在"), 404
        if other_path == path:
            return jsonify(error="两次任务引用同一份文件，无法独立对比"), 409
        pair.append((other_path, other))
        try:
            pair.sort(key=lambda item: datetime.fromisoformat(item[1]["created_at"]))
            earlier, later = pair[0][1], pair[1][1]
            start = datetime.fromisoformat(earlier["created_at"])
            end = datetime.fromisoformat(earlier["updated_at"])
            if not start < end < datetime.fromisoformat(later["created_at"]):
                raise ValueError
        except (ValueError, TypeError):
            return jsonify(error="任务时间缺失或重叠，无法确定前后顺序"), 409

    profiles = []
    for source, record in pair:
        counts = {} if other_id else None
        facts = _read_cpu_profile(source, record, counts)
        if not isinstance(facts, dict):
            return facts
        profiles.append((facts, counts))
    result = compare_cpu_samples(*profiles) if other_id else profiles[0][0]
    for source, record in pair:
        if not delivery_allowed(db, OUTPUT_DIR, source, [record], record["id"], current_user):
            return jsonify(error="采样任务或访问权限已变化，请刷新"), 403
    for source, record in pair:
        action = "profiler_cpu_compare" if other_id else "profiler_cpu_summary"
        AuditService.log_diagnostic_operation(current_user.id, action, record["id"], source.name)
    return jsonify(result)


# ═══════════════════════════════════════════════════════════════════════════════
# Pod 监控
# ═══════════════════════════════════════════════════════════════════════════════

def _monitor_route(view=None, *, log_scope=False):
    from functools import wraps

    if view is None:
        return lambda handler: _monitor_route(handler, log_scope=log_scope)

    @wraps(view)
    def handle():
        data = request.args.to_dict() if request.method == "GET" else request.get_json(silent=True)
        try:
            target = MonitorTarget.resolve(db, current_user, data, log_scope=log_scope)
            response = view(target, data)
            try:
                if MonitorTarget.resolve(db, current_user, data, log_scope=log_scope) != target:
                    raise MonitorError("监控目标已变化，请刷新")
            except Exception:
                response.close()
                raise
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except MonitorError as exc:
            return jsonify(error=str(exc)), exc.status
        except Exception:
            log.exception("Monitor request failed: %s", view.__name__)
            return jsonify(error="监控数据采集失败，请检查目标和连接状态"), 502
    return handle


def _monitor_runner(target):
    runner, error = _make_runner(target.cluster)
    if error or runner is None:
        raise MonitorError("无法连接监控集群", 502)
    return runner


@app.route('/api/monitor/snapshot', methods=['POST'])
@login_required
@_monitor_route
def pod_snapshot(target, data):
    return jsonify(_collect_monitor_snapshot_cached(_monitor_runner(target), target))


@app.route('/api/monitor/pod', methods=['POST'])
@login_required
@_monitor_route
def monitor_pod(target, data):
    return jsonify(metrics=_collect_monitor_snapshot_cached(_monitor_runner(target), target))


def _monitor_logs(target, data, default_tail):
    tail = data.get("tail", default_tail)
    since = data.get("since", "")
    if (not re.fullmatch(r"[0-9]{1,5}", str(tail)) or not 1 <= int(tail) <= 10000
            or not isinstance(since, str) or not re.fullmatch(r"(?:[0-9]{1,6}[smh]){0,3}", since)):
        raise MonitorError("日志行数或时间范围无效", 400)
    runner = _monitor_runner(target)
    identity, _ = target.read(runner)
    text = runner.get_logs(target.namespace, target.pod, tail=int(tail), container=identity[1],
                           since=since, strict=True)
    target.verify(runner, identity)
    return text, identity


@app.route('/api/monitor/logs', methods=['POST'])
@login_required
@_monitor_route(log_scope=True)
def get_pod_logs(target, data):
    text, identity = _monitor_logs(target, data, 100)
    return jsonify(logs=text, count=len(text.splitlines()), connection_id=target.connection_id,
                   pod_uid=identity[0], container=identity[1], container_id=identity[2])


@app.route('/api/monitor/logs/download', methods=['POST'])
@login_required
@_monitor_route(log_scope=True)
def download_container_logs(target, data):
    from io import BytesIO

    text, identity = _monitor_logs(target, data, 5000)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"logs_{target.pod}_{identity[1]}_{stamp}.log"
    return send_file(BytesIO(text.encode("utf-8")), mimetype="text/plain", as_attachment=True, download_name=filename)


def _monitor_history(target):
    identity, _ = target.read(_monitor_runner(target), pod_only=not target.container_id)
    return get_metrics_history(target.cluster, target.namespace, target.pod,
                               uid=identity[0], container_id=target.container_id)


@app.route('/api/monitor/metrics', methods=['GET'])
@login_required
@_monitor_route
def get_metrics(target, data):
    return jsonify(metrics=_monitor_history(target))


@app.route('/api/monitor/history', methods=['POST'])
@login_required
@_monitor_route
def monitor_history(target, data):
    points = _monitor_history(target)
    if data.get("poll_id") and not renew_metrics_polling(
            target.cluster, target.namespace, target.pod, _monitor_subscriber(data),
            uid=target.uid, container_id=target.container_id):
        raise MonitorError("历史采集已暂停，稍后重新连接", 410)
    return jsonify(points)


def _monitor_subscriber(data):
    poll_id = data.get("poll_id", "")
    if not isinstance(poll_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{0,64}", poll_id):
        raise MonitorError("轮询标识无效", 400)
    return current_user.id, poll_id


@app.route('/api/monitor/start-polling', methods=['POST'])
@login_required
@_monitor_route
def start_polling(target, data):
    runner = _monitor_runner(target)
    identity, _ = target.read(runner)
    user = current_user._get_current_object() if hasattr(current_user, "_get_current_object") else current_user

    def guard():
        if MonitorTarget.resolve(db, user, data) != target:
            raise MonitorError("轮询目标已变化")
        return target.verify(runner, identity)

    started = start_metrics_polling(runner, target.cluster, target.namespace, target.pod, identity[1],
                                    guard=guard, identity=identity, subscriber=_monitor_subscriber(data))
    return jsonify(ok=True, started=bool(started))


@app.route('/api/monitor/stop-polling', methods=['POST'])
@login_required
@_monitor_route
def stop_polling(target, data):
    stop_metrics_polling(target.cluster, target.namespace, target.pod,
                         uid=target.uid, container_id=target.container_id,
                         subscriber=_monitor_subscriber(data))
    return jsonify(ok=True)


@app.route('/api/monitor/events', methods=['POST'])
@login_required
@_monitor_route
def monitor_events(target, data):
    runner = _monitor_runner(target)
    identity, _ = target.read(runner, pod_only=True)
    events = current_events(runner.get_events(target.namespace, target.pod, strict=True), identity[0])
    target.verify(runner, identity)
    return jsonify(events=events, pod_uid=identity[0])


# ═══════════════════════════════════════════════════════════════════════════════
# GC 日志
# ═══════════════════════════════════════════════════════════════════════════════

GC_PREVIEW_BYTES = 65536
GC_PREVIEW_LINES = 100
GC_ANALYSIS_BYTES = 32 * 1024 * 1024


def _gc_start_ticks(runner, namespace, pod, container, pid):
    rc, output, _ = runner.exec_pod(namespace, pod, container,
                                      f"cat /proc/{pid}/stat", timeout=5)
    head, sep, tail = output.strip().rpartition(")")
    fields = tail.split()
    actual, opening, _ = head.partition(" (")
    if (rc != 0 or not sep or not opening or actual != pid or len(fields) < 20
            or not fields[19].isdigit() or int(fields[19]) <= 0):
        raise MonitorError("无法核实 JVM 进程实例，请重新探测")
    return fields[19]


def _discover_gc_log_config(runner, namespace: str, pod_name: str, container: str, selected_pid: str = '') -> Dict:
    """Discover only GC destinations from an unambiguous Java process."""
    rc, output, _ = runner.exec_pod(
        namespace, pod_name, container,
        "jps -l 2>/dev/null || ps -eo pid,args 2>/dev/null | grep java | grep -v grep",
        timeout=8,
    )
    pids = []
    if rc == 0:
        for line in output.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            if not any(word in parts[1].lower() for word in ("arthas", "jps", "sun.tools.jps")):
                pids.append(parts[0])
    pids = list(dict.fromkeys(pids))
    if not pids:
        raise MonitorError("未找到 Java 进程", 400)
    if selected_pid:
        if selected_pid not in pids:
            raise MonitorError("连接的 JVM 已变化，请重新连接")
        pid = selected_pid
    elif len(pids) == 1:
        pid = pids[0]
    else:
        raise MonitorError("容器内存在多个 JVM，请建立明确 JVM 的 Arthas 连接后重试")
    start_ticks = _gc_start_ticks(runner, namespace, pod_name, container, pid)
    rc, cmdline, _ = runner.exec_pod(
        namespace, pod_name, container, f"cat /proc/{pid}/cmdline", timeout=5,
    )
    if rc != 0 or not cmdline.strip() or "\0" not in cmdline:
        raise MonitorError("无法读取完整 JVM GC 启动配置", 502)
    if _gc_start_ticks(runner, namespace, pod_name, container, pid) != start_ticks:
        raise MonitorError("JVM 进程实例已变化，请重新探测")
    flags, paths = [], []
    stdout = False
    for arg in cmdline.split("\0"):
        destination = ""
        if arg.startswith("-Xloggc:"):
            destination = arg[len("-Xloggc:"):]
        elif arg.startswith("-Xlog:"):
            parts = arg[len("-Xlog:"):].split(":")
            selectors = parts[0].split(",")
            if not any("gc" in selector.split("=")[0].replace("*", "").split("+")
                       and not selector.endswith("=off") for selector in selectors):
                continue
            destination = parts[1] if len(parts) > 1 else "stdout"
            if destination.startswith("file="):
                destination = destination[5:]
        elif arg == "-verbose:gc" or re.fullmatch(r"-XX:\+Print\w*GC\w*", arg):
            flags.append(arg)
            continue
        else:
            continue
        if destination in ("stdout", "stderr", ""):
            stdout = True
            flags.append(arg)
        elif (destination.startswith("/") and not destination.startswith("//")
              and ".." not in destination.split("/")
              and not any(ord(c) < 32 or ord(c) == 127 for c in destination)):
            paths.append(destination)
            flags.append(arg)
        else:
            # Never guess a working directory or expand JVM filename templates.
            flags.append("存在未支持的 GC 日志路径（仅支持明确绝对路径）")
    paths = list(dict.fromkeys(path for path in paths if "%" not in path))
    if flags and not paths and not stdout and all(
        flag == "-verbose:gc" or flag.startswith("-XX:+Print") for flag in flags
    ):
        stdout = True
    return {"pid": pid, "start_ticks": start_ticks, "gc_flags": flags, "log_paths": paths, "stdout_gc": stdout}


def _gc_verify(target, data, runner, identity, config=None):
    if MonitorTarget.resolve(db, current_user, data) != target:
        raise MonitorError("GC 日志目标已变化，请重新探测")
    if not identity[2]:
        raise MonitorError("容器实例未就绪，请重新连接")
    target.verify(runner, identity)
    if config and _gc_start_ticks(runner, target.namespace, target.pod, identity[1],
                                  config["pid"]) != config["start_ticks"]:
        raise MonitorError("JVM 进程实例已变化，请重新探测")


def _gc_context(target, data, *, require_path=False):
    runner = _monitor_runner(target)
    identity, _ = target.read(runner)
    if not identity[2]:
        raise MonitorError("容器实例未就绪，请重新连接")
    row = (db.fetch_one("SELECT java_pid FROM connections WHERE id=?", (target.connection_id,))
           if target.connection_id else None)
    selected_pid = str((row or {}).get("java_pid") or "")
    config = _discover_gc_log_config(runner, target.namespace, target.pod, identity[1], selected_pid)
    _gc_verify(target, data, runner, identity, config)
    if (data.get("pid") not in (None, "", config["pid"])
            or data.get("start_ticks") not in (None, "", config["start_ticks"])):
        raise MonitorError("JVM PID 或进程实例已变化，请重新探测 GC 日志")
    path = data.get("log_path")
    if require_path:
        if not isinstance(path, str) or not path:
            raise MonitorError("log_path 必填", 400)
        if path not in config["log_paths"]:
            return runner, identity, config, None
    return runner, identity, config, path


def _gc_receipt(target, identity, config, path=""):
    return {"cluster_name": target.cluster, "namespace": target.namespace,
            "pod_name": target.pod, "connection_id": target.connection_id,
            "pod_uid": identity[0], "container": identity[1],
            "container_id": identity[2], "pid": config["pid"],
            "start_ticks": config["start_ticks"], "log_path": path}


def _gc_read_preview(runner, target, identity, path):
    quoted = shlex.quote(path)
    rc, content, _ = runner.exec_pod(
        target.namespace, target.pod, identity[1],
        f"test -f {quoted} && test ! -L {quoted} && tail -c {GC_PREVIEW_BYTES + 1} {quoted}",
        timeout=15,
    )
    if rc != 0:
        raise MonitorError("GC 日志文件不可读", 502)
    raw = content.encode("utf-8")
    truncated = len(raw) > GC_PREVIEW_BYTES
    lines = raw[-GC_PREVIEW_BYTES:].decode("utf-8", errors="ignore").splitlines()
    truncated = truncated or len(lines) > GC_PREVIEW_LINES
    return {"content": "\n".join(lines[-GC_PREVIEW_LINES:]), "truncated": truncated}


def _gc_forbidden():
    return app.make_response((jsonify(error="GC log path is not configured for the selected JVM.",
                                      reason_code="managed_path_forbidden"), 403))


@app.route('/api/gc/info', methods=['POST'])
@login_required
@_monitor_route
def gc_info(target, data):
    """Probe GC configuration without disclosing unrelated JVM arguments."""
    runner, identity, config, _ = _gc_context(target, data)
    paths = config["log_paths"]
    enabled = bool(config["gc_flags"] or paths or config["stdout_gc"])
    hint = ""
    if not enabled:
        hint = ("未检测到 GC 日志配置。启用参数示例（按变更流程评估）：\n"
                "JDK 8: -Xloggc:/app/logs/gc.log -XX:+PrintGCDetails -XX:+PrintGCDateStamps\n"
                "JDK 9+: -Xlog:gc*:file=/app/logs/gc.log:time,tags")
    elif not paths and not config["stdout_gc"]:
        hint = "检测到 GC 参数，但未发现可读取的明确绝对日志路径。"
    return jsonify(**config, **{k: v for k, v in _gc_receipt(target, identity, config).items()
                               if k not in ("pid", "start_ticks")}, gc_enabled=enabled, hint=hint)


@app.route('/api/gc/preview', methods=['POST'])
@login_required
@_monitor_route
def gc_preview(target, data):
    """Read only a discovered GC log, bounded by both bytes and lines."""
    runner, identity, config, path = _gc_context(target, data, require_path=True)
    if path is None:
        return _gc_forbidden()
    preview = _gc_read_preview(runner, target, identity, path)
    _gc_verify(target, data, runner, identity, config)
    return jsonify(ok=True, **preview, **_gc_receipt(target, identity, config, path))


def _scratch_dir(prefix: str) -> Path:
    """Create a scratch directory under the configured output tree.

    ``tempfile.mkdtemp()`` without ``dir`` resolves through
    ``tempfile.gettempdir()``, which falls back to the CWD when
    TEMP/TMP/TMPDIR are all unset and then leaks ``gc_dl_*`` / ``tmp*``
    directories into the repository root.
    """
    scratch_root = Path(Config.OUTPUT_DIR) / "scratch"
    scratch_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=scratch_root))


def _send_scratch_file(local_path, tmp_dir: Path, download_name: str, mimetype: str):
    """Stream a scratch file and delete its directory once the stream is done.

    ``Response.call_on_close`` only fires when the WSGI layer reaches the end
    of the stream; a client that disconnects or a test client that never
    consumes the body leaves the scratch directory behind. The generator
    removes it in ``finally`` so both paths clean up.
    """
    path = Path(local_path)

    def _stream():
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(str(tmp_dir), ignore_errors=True)

    headers = {
        "Content-Disposition": f"attachment; filename={download_name}",
        "Content-Length": str(path.stat().st_size),
    }
    return Response(_stream(), mimetype=mimetype, headers=headers, direct_passthrough=True)


def _fetch_gc_log_to_temp(target, data, *, analyze=False):
    """Copy only a configured GC file, discarding results if scope changes."""
    runner, identity, config, path = _gc_context(target, data, require_path=True)
    if path is None:
        return None
    quoted = shlex.quote(path)
    rc, size, _ = runner.exec_pod(target.namespace, target.pod, identity[1],
                                 f"test -f {quoted} && test ! -L {quoted} && stat -c %s {quoted}",
                                 timeout=10)
    if rc != 0 or not size.strip().isdigit():
        raise MonitorError("GC 日志文件不可读或类型不支持", 502)
    if analyze and int(size.strip()) > GC_ANALYSIS_BYTES:
        raise MonitorError("GC 日志超过分析上限（32 MiB），请下载后离线分析", 413)
    _gc_verify(target, data, runner, identity, config)
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    local_name = f"gc-{target.pod[:40]}-{ts}.log"
    tmp_dir = _scratch_dir("gc_dl_")
    local_path = tmp_dir / local_name
    try:
        rc, _, _ = runner.cp_from_pod(target.namespace, target.pod, identity[1], path, str(local_path))
        if rc != 0 or not local_path.is_file() or local_path.is_symlink():
            raise MonitorError("GC 日志下载失败", 502)
        _gc_verify(target, data, runner, identity, config)
        return local_path, tmp_dir, _gc_receipt(target, identity, config, path), runner, identity
    except BaseException:
        shutil.rmtree(str(tmp_dir), ignore_errors=True)
        raise


@app.route('/api/gc/download', methods=['POST'])
@login_required
@_monitor_route
def gc_download(target, data):
    """Download the selected configured log from the bound container."""
    fetched = _fetch_gc_log_to_temp(target, data)
    if fetched is None:
        return _gc_forbidden()
    local_path, tmp_dir, receipt, runner, identity = fetched
    try:
        from services.audit_service import AuditService
        AuditService.log_gc_download(int(current_user.id), target.cluster, target.namespace,
                                     target.pod, local_path.name)
        _gc_verify(target, data, runner, identity, receipt)
        response = _send_scratch_file(local_path, tmp_dir, local_path.name, "text/plain; charset=utf-8")
        response.headers["X-GC-Receipt"] = quote(json.dumps(receipt, ensure_ascii=True), safe="")
        response.call_on_close(lambda: shutil.rmtree(str(tmp_dir), ignore_errors=True))
        return response
    except BaseException:
        shutil.rmtree(str(tmp_dir), ignore_errors=True)
        raise


@app.route('/api/gc/analyze', methods=['POST'])
@login_required
@_monitor_route
def gc_analyze(target, data):
    """Parse GC log facts; never interpret a parse failure as GC health."""
    fetched = _fetch_gc_log_to_temp(target, data, analyze=True)
    if fetched is None:
        return _gc_forbidden()
    local_path, tmp_dir, receipt, runner, identity = fetched
    try:
        from services.evidence_parsers import GcLogParseError, parse_gc_log
        from services.audit_service import AuditService
        AuditService.log_gc_download(int(current_user.id), target.cluster, target.namespace,
                                     target.pod, local_path.name)
        if local_path.stat().st_size > GC_ANALYSIS_BYTES:
            raise MonitorError("GC 日志超过分析上限（32 MiB），请下载后离线分析", 413)
        try:
            facts = parse_gc_log(local_path.read_text(encoding="utf-8", errors="strict"))
        except (GcLogParseError, UnicodeError) as exc:
            _gc_verify(target, data, runner, identity, receipt)
            return jsonify(status="corrupt", reason=getattr(exc, "reason", "malformed"),
                           error="GC 日志无法解析", **receipt)
        _gc_verify(target, data, runner, identity, receipt)
        facts_dict = facts.to_dict()
        payload = {"status": "success", "facts": facts_dict, **receipt}
        session_id = str(data.get("session_id") or "").strip()
        if session_id:
            try:
                from services.agent_harness.evidence_hub import get_evidence_hub
                from services.agent_harness.session_store import AgentSessionStore
                session = AgentSessionStore(database=db).get_session(session_id, user_id=int(current_user.id))
                scope = session.get("scope") or {}
                runtime = scope.get("runtime_target") or {}
                bindings = {"pod_uid": receipt["pod_uid"], "container_name": receipt["container"],
                            "container": receipt["container"], "container_id": receipt["container_id"],
                            "java_pid": receipt["pid"], "pid": receipt["pid"],
                            "start_ticks": receipt["start_ticks"], "connection_id": receipt["connection_id"]}
                if (scope.get("scope_type") != "pod"
                        or any(scope.get(key) != receipt[key] for key in ("cluster_name", "namespace", "pod_name"))
                        or any(value not in (None, "") and str(value) != str(bindings[key])
                               for source in (scope, runtime) for key, value in source.items() if key in bindings)):
                    raise ValueError("GC evidence scope mismatch")
                recorded = get_evidence_hub(database=db).record_gc_facts(
                    session_id, int(current_user.id), facts_dict, log_path=receipt["log_path"])
                payload.update(evidence_id=recorded["evidence_id"], run_id=recorded["run_id"],
                               governed=False)
            except Exception:
                payload["evidence_record_warning"] = "GC 事实未写入：会话目标不匹配或证据存储失败"
        return jsonify(payload)
    finally:
        shutil.rmtree(str(tmp_dir), ignore_errors=True)


# ═══════════════════════════════════════════════════════════════════════════════
# Pod 文件操作
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/pod/files', methods=['POST'])
@login_required
def list_pod_files():
    """Retired arbitrary Pod file browser; use governed evidence collection."""
    return gone_response()


@app.route('/api/pod/files/read', methods=['POST'])
@login_required
def read_pod_file():
    """Retired arbitrary Pod file reader."""
    return gone_response()


@app.route('/api/pod/files/download', methods=['POST'])
@login_required
def download_pod_file():
    """Retired arbitrary Pod file downloader."""
    return gone_response()


@app.route('/api/pod/files/tail', methods=['POST'])
@login_required
def tail_pod_file():
    """Retired arbitrary Pod file tailer."""
    return gone_response()


# ═══════════════════════════════════════════════════════════════════════════════
# Pod 命令执行
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/pod/exec', methods=['POST'])
@login_required
def pod_exec():
    """Retired arbitrary Pod shell entry."""
    return gone_response()


@app.route('/api/pod/exec/cwd', methods=['POST'])
@login_required
def pod_exec_cwd():
    """Retired raw Pod shell metadata entry."""
    return gone_response()


# ═══════════════════════════════════════════════════════════════════════════════
# 本地文件下载
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/files', methods=['GET'])
@login_required
def list_local_files():
    """列出本地输出文件（按用户隔离）"""
    files = []
    root = OUTPUT_DIR.resolve()
    seen = set()
    for path, task in visible_files(db, root, current_user):
        if path in seen:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        seen.add(path)
        files.append({
            "name": path.relative_to(root).as_posix(),
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            "username": task.get("username") or "-",
        })
    files.sort(key=lambda item: item["modified"], reverse=True)
    return jsonify(files)


@app.route('/api/files/<path:filename>', methods=['GET'])
@login_required
def download_local_file(filename: str):
    """下载本地输出文件（按用户隔离）"""
    try:
        p = resolve_managed_path(OUTPUT_DIR, filename)
    except ValueError:
        return managed_path_forbidden_response()
    if not p.is_file():
        return jsonify({"error": "不存在"}), 404

    rows = artifact_rows(db, OUTPUT_DIR, p)
    access = ProfilerAccess(current_user)
    if not rows and not current_user.is_admin:
        return jsonify(error="无权限"), 403
    for row in rows:
        if not access.allows(row):
            return jsonify(error="无权限"), 403
    return _deliver_profile(p, rows)


def _deliver_profile(path, tasks, task_id=None):
    from services.audit_service import AuditService

    preview = task_id and request.args.get("preview") == "1"
    if preview and path.suffix.lower() not in {".txt", ".log", ".collapsed", ".html", ".json"}:
        return jsonify(error="该格式仅支持下载"), 415
    try:
        window = None
        if not preview and request.method == "GET" and "Range" in request.headers and "If-Range" not in request.headers:
            total = path.stat().st_size
            bounds = request.range.range_for_length(total) if request.range else None
            if not bounds:
                return jsonify(error="请求的文件范围无效"), 416, {"Content-Range": f"bytes */{total}"}
            window = (*bounds, total)
        stream = open_verified(db, OUTPUT_DIR, path, tasks, preview=preview, window=window)
    except ArtifactMismatch:
        return jsonify(error="采样文件与原始记录不符，已阻止读取"), 409
    except SnapshotUnavailable:
        return jsonify(error="临时目录空间不足，无法安全下载采样结果"), 507
    except ValueError:
        return managed_path_forbidden_response()
    except OSError:
        return jsonify(error="采样文件不可用"), 404

    try:
        if not delivery_allowed(db, OUTPUT_DIR, path, tasks, task_id, current_user):
            stream.close()
            return jsonify(error="采样任务或访问权限已变化，请刷新"), 403
        if preview:
            with stream:
                sample = stream.read(PREVIEW_BYTES + 1)
            AuditService.log_diagnostic_operation(current_user.id, "profiler_preview", task_id, path.name)
            response = jsonify(text=sample[:PREVIEW_BYTES].decode("utf-8", errors="replace"),
                               truncated=len(sample) > PREVIEW_BYTES)
        else:
            if task_id:
                AuditService.log_profiler_download(current_user.id, task_id, path.name)
            else:
                AuditService.log_file_downloaded(current_user.id, path.name)
            response = send_file(stream, as_attachment=True, download_name=path.name, conditional=False)
            if response.content_length is None:
                response.content_length = os.fstat(stream.fileno()).st_size
            if window:
                start, stop, total = window
                response.status_code = 206
                response.content_range.set(start, stop, total)
                response.accept_ranges = "bytes"
            else:
                response.make_conditional(request, accept_ranges=True, complete_length=response.content_length)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except BaseException:
        stream.close()
        raise


# ═══════════════════════════════════════════════════════════════════════════════
# 主入口
# ═══════════════════════════════════════════════════════════════════════════════

_runtime_services_initialized = False
_anomaly_detector = None


def initialize_runtime_services():
    """Run preflight first, then start database-backed services exactly once."""
    global _runtime_services_initialized
    if _runtime_services_initialized:
        return _startup_state.snapshot()

    _startup_state.begin()
    try:
        preflight = StartupPreflight(db())
        snapshot = preflight.run(initialize_database=True)

        from services.model_gateway import initialize_model_gateway
        from api.mcp_proxy import init_mcp_tables
        from api.ai_chat import init_ai_tables
        from api.task_center import start_task_scheduler
        from services.agent_harness.evidence_delivery import get_evidence_delivery_service

        initialize_model_gateway(database=db)
        init_mcp_tables()
        init_ai_tables()
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        _sync_clusters_to_db()
        start_task_scheduler()
        get_evidence_delivery_service(db())
        _start_cleanup_scheduler()
        _start_anomaly_detector()
        _initialize_connection_runtime()
        _recover_connections_on_startup()

        _runtime_services_initialized = True
        return _startup_state.ready(snapshot.checks)
    except StartupContractError as error:
        _startup_state.fail(error.reason_code, error.checks)
        raise
    except Exception:
        _startup_state.fail('runtime_service_initialization_failed')
        raise


def _cleanup_runtime_services():
    global _anomaly_detector
    detector = _anomaly_detector
    _anomaly_detector = None
    if detector is not None:
        try:
            detector.stop()
        except Exception as e:
            print(f"[CLEANUP] 停止异常检测引擎失败: {e}")
    try:
        from services.agent_harness.evidence_delivery import stop_evidence_delivery_service
        stop_evidence_delivery_service(db())
    except Exception as e:
        print(f"[CLEANUP] 停止证据投递失败: {e}")
    try:
        from backend.pod_monitor import stop_all_metrics_polling
        stop_all_metrics_polling()
    except Exception as e:
        print(f"[CLEANUP] 停止监控轮询失败: {e}")
    try:
        with _connections_lock:
            entries = list(_connections.items())
            _connections.clear()
        for _, entry in entries:
            conn = entry.get("conn") if isinstance(entry, dict) else None
            if conn and hasattr(conn, "disconnect"):
                conn.disconnect()
    except Exception as e:
        print(f"[CLEANUP] 清理活跃连接失败: {e}")
    try:
        from backend.app_context import get_connection_pool
        pool = get_connection_pool()
        if pool is not None:
            pool.disconnect_all()
    except Exception as e:
        print(f"[CLEANUP] 清理 port-forward 进程失败: {e}")


if __name__ == "__main__":
    import argparse
    import atexit

    parser = argparse.ArgumentParser(description="K8s Arthas Tool Server")
    parser.add_argument("--port", type=int, default=Config.DEFAULT_PORT)
    parser.add_argument("--host", default=Config.DEFAULT_HOST)
    parser.add_argument("--debug", action="store_true", help="enable Flask debug mode")
    parser.add_argument("--reload", action="store_true", help="enable Werkzeug auto reloader")
    args = parser.parse_args()
    
    print(f"[BOOT] Checking configuration and starting services (pid={os.getpid()})", flush=True)
    try:
        initialize_runtime_services()
    except StartupContractError as error:
        hints = {
            'secret_key_required': 'Set SECRET_KEY (at least 16 characters).',
            'admin_password_required': 'Set ADMIN_PASSWORD (at least 8 characters).',
        }
        print(f"[BOOT FAILED] {error.reason_code} {hints.get(error.reason_code, '')}", file=sys.stderr, flush=True)
        raise SystemExit(1) from error
    atexit.register(_cleanup_runtime_services)
    # Stable secrets are validated by StartupPreflight before workers start.
    print(f"[START] Binding http://{args.host}:{args.port} — check /api/health for readiness", flush=True)
    app.run(
        host=args.host,
        port=args.port,
        debug=args.debug,
        use_reloader=args.reload,
        request_handler=_TimedRequestHandler,
    )
