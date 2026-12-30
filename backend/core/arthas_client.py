"""
Arthas HTTP API 客户端
官方文档: https://arthas.aliyun.com/en/doc/http-api.html
"""
import json
import logging
import time
import urllib.request
from typing import Optional

log = logging.getLogger(__name__)


def command_result(response: dict) -> dict:
    """Arthas transport success may still contain a failed command status."""
    if not isinstance(response, dict):
        return {"state": "FAILED", "message": "Arthas 返回格式无效"}
    if response.get("state") not in ("SUCCEEDED", "succeeded"):
        return response
    body = response.get("body")
    results = body.get("results") if isinstance(body, dict) else None
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict) or item.get("type") != "status" or "statusCode" not in item:
            continue
        code = item["statusCode"]
        if type(code) in (int, float) and code == 0 or code == "0":
            continue
        return {**response, "state": "FAILED",
                "message": item.get("message") or item.get("error") or f"Arthas statusCode={code}"}
    return {**response, "state": "SUCCEEDED"}


class ArthasHttpClient:
    """
    Arthas HTTP API 客户端。
    通过本地 port-forward 端口访问 Pod 内 Arthas。
    """

    def __init__(self, local_port: int):
        self.url = f"http://127.0.0.1:{local_port}/api"
        self.timeout = 35

    def _post(self, payload: dict, timeout: int = 0) -> dict:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
            raw = resp.read().decode("utf-8").strip()

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Preserve all result frames, including errors before the final envelope.
            merged, body, results = {}, {}, []
            for line in raw.splitlines():
                if not line.strip():
                    continue
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise ValueError("Invalid Arthas response frame")
                if frame.get("type"):
                    results.append(frame)
                    continue
                if merged.get("state") in ("FAILED", "failed"):
                    break
                merged.update(frame)
                if isinstance(frame.get("body"), dict):
                    body.update(frame["body"])
                    results.extend(frame["body"].get("results") or [])
            if results or body:
                merged["body"] = {**body, "results": results}
            return merged

    def ping(self, retries: int = 3, delay: float = 1.5) -> bool:
        """Ping with retry — 发送 version 命令检测连通性"""
        for i in range(retries):
            try:
                r = self._post({"action": "exec", "command": "version"}, timeout=5)
                if r.get("state") in ("SUCCEEDED", "succeeded"):
                    return True
            except Exception as e:
                log.debug("ping attempt %d failed: %s", i + 1, e)
            if i < retries - 1:
                time.sleep(delay)
        return False

    def _extract_version(self, resp: dict) -> Optional[str]:
        """从 version 命令响应中提取版本号"""
        body = resp.get("body", {})
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except Exception:
                body = {}
        if isinstance(body, dict):
            for r in body.get("results", []):
                v = r.get("version", "")
                if v:
                    return str(v)
        # 从 message 字段提取
        raw = str(resp.get("body", "")) + str(resp.get("message", ""))
        import re
        m = re.search(r'(\d+\.\d+\.\d+[\.\-\w]*)', raw)
        if m:
            return m.group(1)
        return None

    def fetch_version(self, retries: int = 2, delay: float = 1.0) -> Optional[str]:
        """获取 Arthas 版本号，返回版本字符串或 None"""
        for i in range(retries):
            try:
                r = self._post({"action": "exec", "command": "version"}, timeout=8)
                if r.get("state") in ("SUCCEEDED", "succeeded"):
                    v = self._extract_version(r)
                    if v:
                        return v
            except Exception as e:
                log.debug("fetch_version attempt %d failed: %s", i + 1, e)
            if i < retries - 1:
                time.sleep(delay)
        # 兜底：用 exec_once
        try:
            r = self.exec_once("version", timeout_ms=8000)
            if r.get("state") in ("SUCCEEDED", "succeeded"):
                return self._extract_version(r)
        except Exception as e:
            log.debug("fetch_version exec_once fallback failed: %s", e)
        return None

    # ── One-shot commands ──────────────────────────────────────────────────────

    def exec_once(self, command: str, timeout_ms: int = 30000) -> dict:
        return command_result(self._post({
            "action": "exec",
            "command": command,
            "execTimeout": str(timeout_ms),
        }, timeout=timeout_ms // 1000 + 5))

    # ── Session commands ───────────────────────────────────────────────────────

    def init_session(self) -> dict:
        return self._post({"action": "init_session"})

    def exec_async(self, session_id: str, command: str) -> dict:
        return self._post({
            "action": "async_exec",
            "sessionId": session_id,
            "command": command,
        })

    def pull_results(self, session_id: str, consumer_id: str) -> dict:
        return command_result(self._post({
            "action": "pull_results",
            "sessionId": session_id,
            "consumerId": consumer_id,
        }, timeout=12))

    def interrupt_job(self, session_id: str) -> dict:
        return self._post({"action": "interrupt_job", "sessionId": session_id})

    def close_session(self, session_id: str) -> dict:
        return self._post({"action": "close_session", "sessionId": session_id})
