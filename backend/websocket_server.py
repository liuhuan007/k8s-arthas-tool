"""
WebSocket Server - WebSocket 实时推送服务端

功能:
- 连接状态变更推送
- 任务进度推送
- 错误通知推送
- 心跳保活
"""

import logging

from simple_websocket import ConnectionClosed
from flask_sock import Sock
import json
import threading
import time

# 全局 WebSocket 管理器
_ws_clients = {}  # {user_id: [ws_connections]}
_ws_lock = threading.Lock()
log = logging.getLogger(__name__)


def _unregister(user_id, ws):
    # A failed broadcast and the handler's finally block can race.
    with _ws_lock:
        clients = _ws_clients.get(user_id)
        if clients and ws in clients:
            clients.remove(ws)
            if not clients:
                del _ws_clients[user_id]


def authenticated_user_id():
    from flask import session

    try:
        user_id = int(session.get("_user_id"))
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def init_websocket(app):
    """初始化 WebSocket"""
    sock = Sock(app)
    
    @sock.route('/ws')
    def ws_handler(ws):
        """WebSocket 连接处理"""
        user_id = None
        try:
            # ✅ 修复: 缩短认证超时到 3s,避免阻塞
            log.info("[WebSocket] 等待认证...")
            
            data = ws.receive(timeout=3)
            if not data:
                log.warning("[WebSocket] 认证超时,关闭连接")
                ws.close()
                return
            
            msg = json.loads(data)
            if msg.get('type') == 'auth':
                user_id = authenticated_user_id()
                if not user_id:
                    ws.send(json.dumps({
                        'type': 'error',
                        'message': '未认证'
                    }))
                    ws.close()
                    return
                
                # 注册客户端
                with _ws_lock:
                    if user_id not in _ws_clients:
                        _ws_clients[user_id] = []
                    _ws_clients[user_id].append(ws)
                
                log.info(f"[WebSocket] User {user_id} connected")
                
                # 发送欢迎消息
                ws.send(json.dumps({
                    'type': 'system_notification',
                    'message': 'WebSocket 连接成功',
                    'level': 'success'
                }))
                
                # 心跳处理
                while True:
                    data = ws.receive(timeout=60)
                    if not data:
                        break
                    
                    msg = json.loads(data)
                    if msg.get('type') == 'ping':
                        ws.send(json.dumps({
                            'type': 'pong',
                            'timestamp': int(time.time())
                        }))
            
        except ConnectionClosed as exc:
            level = logging.INFO if exc.reason in (1000, 1001, 1005) else logging.WARNING
            log.log(level, "[WebSocket] peer closed user=%s code=%s", user_id, exc.reason)
        except (ValueError, AttributeError):
            log.warning("[WebSocket] invalid message user=%s", user_id)
        except Exception:
            log.exception("[WebSocket] handler failed user=%s", user_id)
        finally:
            if user_id:
                _unregister(user_id, ws)
                log.info("[WebSocket] User %s disconnected", user_id)


def broadcast_to_user(user_id, message):
    """Send to a stable snapshot without holding the registry lock during I/O."""
    with _ws_lock:
        clients = tuple(_ws_clients.get(user_id, ()))
    if not clients:
        return
    payload = json.dumps(message)
    for ws in clients:
        try:
            ws.send(payload)
        except Exception:
            log.warning("[WebSocket] send failed user=%s", user_id)
            _unregister(user_id, ws)


def broadcast_to_users(message, user_ids):
    """向指定用户集合广播消息，不向其他连接发送。"""
    for user_id in dict.fromkeys(user_ids or []):
        broadcast_to_user(user_id, message)


def broadcast_to_all(message):
    """向所有用户广播消息"""
    with _ws_lock:
        recipients = tuple(_ws_clients)
    broadcast_to_users(message, recipients)


def notify_connection_state(user_id, connection_id, state, message=""):
    """推送连接状态变更"""
    broadcast_to_user(user_id, {
        'type': 'connection_state',
        'connection_id': connection_id,
        'state': state.value if hasattr(state, 'value') else state,
        'message': message,
        'timestamp': int(time.time())
    })


def notify_task_progress(user_id, task_id, progress, status="running"):
    """推送任务进度"""
    broadcast_to_user(user_id, {
        'type': 'task_progress',
        'task_id': task_id,
        'progress': progress,
        'status': status,
        'timestamp': int(time.time())
    })


def notify_error(user_id, title, message, suggestion="", level="error"):
    """推送错误通知"""
    broadcast_to_user(user_id, {
        'type': 'error_notification',
        'title': title,
        'message': message,
        'suggestion': suggestion,
        'level': level,
        'timestamp': int(time.time())
    })
