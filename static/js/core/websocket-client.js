/**
 * WebSocket Real-time Push - WebSocket 实时推送
 * 
 * 功能:
 * - 连接状态变更推送
 * - 任务进度推送
 * - 错误通知推送
 * - 断线重连 (5次指数退避)
 * - 消息分片 (64KB 限制)
 */

(function() {
  'use strict';
  
  // 主动诊断简报 / Agent 会话更新依赖此连接实时下发；批次进度仍使用 2 秒轮询。
  const WS_ENABLED = true;
  if (!WS_ENABLED) {
    console.log('[WebSocket] 功能已禁用');
    window.WebSocketClient = {
      connect: () => {},
      disconnect: () => {},
      send: () => {},
      on: () => {},
      isConnected: () => false,
    };
    return;
  }
  
  const WS_URL = window.WS_URL || `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws`;
  let ws = null;
  let reconnectAttempts = 0;
  const MAX_RECONNECT = 5;
  const BASE_RECONNECT_DELAY = 1000; // 1秒
  let heartbeatInterval = null;
  let retryTimer = null;
  let stopped = false;
  let waitingForPong = false;
  let welcomed = false;
  let wasConnected = false;
  
  // 事件监听器
  const listeners = {
    connection_state: [],
    task_progress: [],
    error_notification: [],
    system_notification: [],
  };
  
  /**
   * 连接 WebSocket
   */
  function clearRetry() {
    if (retryTimer !== null) clearTimeout(retryTimer);
    retryTimer = null;
  }

  function retry() {
    if (stopped || retryTimer !== null) return;
    if (reconnectAttempts >= MAX_RECONNECT) {
      showNotification({ message: '实时推送连接失败，请刷新页面重试', level: 'error' });
      return;
    }
    const delay = BASE_RECONNECT_DELAY * Math.pow(2, reconnectAttempts++);
    retryTimer = setTimeout(() => {
      retryTimer = null;
      if (!stopped) connect();
    }, delay);
  }

  function retire(socket) {
    if (ws !== socket) return;
    ws = null;
    welcomed = false;
    stopHeartbeat();
    if (socket.readyState < WebSocket.CLOSING) socket.close(1000);
  }

  function connect() {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    clearRetry();
    stopped = false;
    if (ws) retire(ws);
    const socket = new WebSocket(WS_URL);
    ws = socket;
    startHeartbeat(socket);

    socket.onopen = () => {
      if (ws === socket) sendAuth();
    };
    socket.onmessage = event => {
      if (ws === socket) handleMessage(event.data);
    };
    socket.onclose = () => {
      if (ws !== socket) return;
      retire(socket);
      retry();
    };
  }

  /**
   * 处理消息
   */
  function handleMessage(data) {
    try {
      const message = JSON.parse(data);
      const type = message.type;
      

      
      switch (type) {
        case 'connection_state':
          notifyListeners('connection_state', message);
          break;
        
        case 'task_progress':
          notifyListeners('task_progress', message);
          break;
        
        case 'error_notification':
          notifyListeners('error_notification', message);
          showNotification(message);
          break;
        
        case 'system_notification':
          if (!welcomed && message.level === 'success') {
            welcomed = true;
            reconnectAttempts = 0;
            if (wasConnected) window.dispatchEvent(new CustomEvent('arthas_ws_restored'));
            wasConnected = true;
          }
          notifyListeners('system_notification', message);
          break;

        case 'proactive_diagnosis_brief':
          // 异常检测自动预检完成后推送，agent-chat.js 监听该事件展示主动简报。
          notifyListeners('proactive_diagnosis_brief', message);
          window.dispatchEvent(new CustomEvent('proactive_diagnosis_brief', { detail: message }));
          break;

        case 'agent_session_update':
          // 外部/内置 Agent 回传分析或新增证据时推送，前端据此刷新会话。
          notifyListeners('agent_session_update', message);
          window.dispatchEvent(new CustomEvent('agent_session_update', { detail: message }));
          // 同一条更新同时作为主动简报派发，使未打开该会话的用户也能实时看到提醒。
          window.dispatchEvent(new CustomEvent('proactive_diagnosis_brief', { detail: message }));
          break;

        case 'pong':
          waitingForPong = false;
          break;

        default:
          console.warn('[WebSocket] Unknown message type:', type);
      }
      
    } catch (e) {
      console.error('[WebSocket] Parse error:', e, data);
    }
  }
  
  /**
   * 发送消息
   */
  function send(type, data) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return false; // Never replay messages from a previous connection.
    }
    
    const message = JSON.stringify({ type, ...data });
    
    // 检查消息大小 (64KB 限制)
    if (message.length > 65536) {
      console.warn('[WebSocket] Message too large, splitting');
      splitAndSend(message);
      return;
    }
    
    ws.send(message);
  }
  
  /**
   * 分片发送大消息
   */
  function splitAndSend(message) {
    const chunkSize = 60000; // 60KB
    const chunks = [];
    
    for (let i = 0; i < message.length; i += chunkSize) {
      chunks.push(message.slice(i, i + chunkSize));
    }
    
    chunks.forEach((chunk, index) => {
      ws.send(JSON.stringify({
        type: 'chunk',
        chunk_index: index,
        total_chunks: chunks.length,
        data: chunk
      }));
    });
  }
  
  /**
   * 发送认证就绪消息
   * 不在 JS 中读取或回传 session cookie；服务端直接使用握手请求中的 Flask session。
   */
  function sendAuth() {
    send('auth');
  }
  
  /**
   * 心跳
   */
  function startHeartbeat(socket) {
    stopHeartbeat();
    waitingForPong = false;
    heartbeatInterval = setInterval(() => {
      if (ws !== socket) return;
      if (!welcomed || waitingForPong || socket.readyState !== WebSocket.OPEN) {
        retire(socket);
        retry();
        return;
      }
      waitingForPong = true;
      send('ping');
    }, 30000);
  }

  function stopHeartbeat() {
    if (heartbeatInterval) {
      clearInterval(heartbeatInterval);
      heartbeatInterval = null;
    }
  }
  
  /**
   * 事件监听
   */
  function on(eventType, callback) {
    if (!listeners[eventType]) {
      listeners[eventType] = [];
    }
    listeners[eventType].push(callback);
    
    // 返回取消订阅函数
    return () => {
      listeners[eventType] = listeners[eventType].filter(cb => cb !== callback);
    };
  }
  
  /**
   * 通知监听器
   */
  function notifyListeners(eventType, message) {
    const callbacks = listeners[eventType] || [];
    callbacks.forEach(cb => {
      try {
        cb(message);
      } catch (e) {
        console.error(`[WebSocket] Listener error (${eventType}):`, e);
      }
    });
  }
  
  /**
   * 显示通知
   */
  function showNotification(message) {
    // 使用现有的 toast 或通知组件
    if (typeof window.toast === 'function') {
      window.toast(message.message || '未知错误', message.level || 'error');
    }
    
    // 也可以显示自定义通知
    if (typeof window.showErrorNotification === 'function') {
      window.showErrorNotification({
        title: message.title || '通知',
        message: message.message || '',
        suggestion: message.suggestion || ''
      });
    }
  }
  
  /**
   * 断开连接
   */
  function disconnect() {
    stopped = true;
    clearRetry();
    reconnectAttempts = 0;
    if (ws) retire(ws);
  }

  function isConnected() {
    return !!ws && welcomed && ws.readyState === WebSocket.OPEN;
  }

  // 导出 API
  window.WebSocketClient = {
    connect,
    disconnect,
    send,
    on,
    isConnected,
  };
  
  // DOM Ready 时连接
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { if (!stopped) connect(); });
  } else {
    connect();
  }
  
  // 页面卸载时断开
  let resume = false;
  window.addEventListener('pagehide', () => {
    resume = !stopped;
    disconnect();
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && resume) connect();
  });
  window.addEventListener('online', () => {
    if (!stopped && !isConnected()) {
      reconnectAttempts = 0;
      connect();
    }
  });
  
})();
