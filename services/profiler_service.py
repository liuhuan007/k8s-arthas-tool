#!/usr/bin/env python3
"""Profiler task service with optional Task Center run binding."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional

from backend.core.profiler import ProfilerWorkflow
from models.db import get_db
from services.run_log_store import DEFAULT_RUN_LOG_ROOT, RunLogStore, build_result_payload


log = logging.getLogger(__name__)

CompletionCallback = Callable[[str, str, Dict[str, Any], Dict[str, Any]], None]


class ProfilerService:
    """Manage profiler task rows and background workflow execution."""

    def __init__(self):
        from backend.config import Config

        self.db = get_db()
        self.task_run_root = DEFAULT_RUN_LOG_ROOT
        self.output_root = Path(Config.OUTPUT_DIR)
        self.output_relative_root = PurePosixPath("data/profiler")
        self.workflow_factory = ProfilerWorkflow
        self._running_workflows: Dict[str, ProfilerWorkflow] = {}
        self._running_threads: Dict[str, threading.Thread] = {}
        self._sampling_started_at: Dict[str, str] = {}
        self._state_lock = threading.RLock()

    def create_task(
        self,
        connection_id: str,
        task_type: str = "cpu",
        event: str = "cpu",
        duration: int = 60,
        fmt: str = "html",
        user_id: int = None,
        *,
        run_id: Optional[str] = None,
        connection: Any = None,
        mode: Optional[str] = None,
    ) -> str:
        connection_key = str(connection_id or "").strip()
        if not connection_key:
            raise ValueError("connection_id is required")
        bound_run_id = None
        if run_id not in (None, ""):
            bound_run_id = RunLogStore.validate_run_id(run_id)

        target = getattr(connection, "target", None)
        parts = connection_key.split("/")
        cluster_name = getattr(target, "cluster_name", "") or (parts[0] if parts else "")
        namespace = getattr(target, "namespace", "") or (parts[1] if len(parts) > 1 else "default")
        pod_name = getattr(target, "pod_name", "") or (parts[2] if len(parts) > 2 else "")
        task_id = f"prof-{uuid.uuid4().hex[:8]}"
        now_ts = self._now_text()
        self.db.insert(
            "profiler_tasks",
            {
                "id": task_id,
                "run_id": bound_run_id,
                "connection_id": connection_key,
                "user_id": user_id,
                "type": task_type,
                "status": "pending",
                "cluster_name": cluster_name,
                "namespace": namespace,
                "pod_name": pod_name,
                "mode": mode or task_type,
                "event": event,
                "duration": duration,
                "format": fmt,
                "progress": 0,
                "message": "Profiler task created",
                "created_at": now_ts,
                "updated_at": now_ts,
            },
        )
        log.info(
            "Profiler task created: task_id=%s run_id=%s type=%s event=%s",
            task_id,
            bound_run_id or "",
            task_type,
            event,
        )
        return task_id

    def _sync_workflow_progress(
        self,
        task_id: str,
        entry: Dict[str, Any],
        duration: int,
        *,
        bound_run: bool = False,
    ) -> None:
        try:
            message = str(entry.get("message") or "")
            progress = 0
            if duration > 0:
                match = re.search(r"(?:progress|进度)\s+(\d+)/(\d+)s", message, re.I)
                if match:
                    progress = min(95, int(int(match.group(1)) / max(int(match.group(2)), 1) * 100))
            now_ts = entry.get("timestamp") or self._now_text()
            update_data = {
                "message": "CPU profiler sampling in progress" if bound_run else message[:1000],
                "updated_at": now_ts,
            }
            if progress:
                update_data["progress"] = progress
            if entry.get("sampling_started"):
                with self._state_lock:
                    self._sampling_started_at.setdefault(task_id, str(now_ts))
            self.db.update("profiler_tasks", update_data, "id = ?", (task_id,))
        except Exception:
            log.debug("Unable to synchronize profiler progress: task_id=%s", task_id, exc_info=True)

    def start_task(
        self,
        task_id: str,
        conn_obj=None,
        *,
        completion_callback: Optional[CompletionCallback] = None,
    ) -> Dict[str, Any]:
        task = self.db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (task_id,))
        if not task:
            return {"success": False, "message": f"Profiler task {task_id} does not exist"}
        if task["status"] not in ("pending", "stopped", "failed"):
            return {
                "success": False,
                "message": f"Profiler task status {task['status']} cannot be started",
            }

        self.db.update(
            "profiler_tasks",
            {
                "status": "running",
                "progress": 0,
                "message": "CPU profiler sampling started",
                "updated_at": self._now_text(),
            },
            "id = ?",
            (task_id,),
        )

        thread = threading.Thread(
            target=self._run_task,
            args=(task_id, dict(task), conn_obj, completion_callback),
            daemon=True,
            name=f"profiler-{task_id}",
        )
        with self._state_lock:
            self._sampling_started_at.pop(task_id, None)
            self._running_threads[task_id] = thread
        try:
            thread.start()
        except Exception:
            with self._state_lock:
                self._running_threads.pop(task_id, None)
            self.db.update(
                "profiler_tasks",
                {
                    "status": "failed",
                    "message": "CPU profiler worker failed to start",
                    "updated_at": self._now_text(),
                },
                "id = ?",
                (task_id,),
            )
            return {
                "success": False,
                "status": "failed",
                "message": "CPU profiler worker failed to start",
                "task_id": task_id,
                "run_id": task.get("run_id") or "",
            }

        if not task.get("run_id"):
            self._start_legacy_watchdog(task_id, dict(task))

        return {
            "success": True,
            "status": "running",
            "message": "CPU profiler sampling started",
            "task_id": task_id,
            "run_id": task.get("run_id") or "",
        }

    def _run_task(
        self,
        task_id: str,
        task: Dict[str, Any],
        conn_obj: Any,
        completion_callback: Optional[CompletionCallback],
    ) -> None:
        started = time.monotonic()
        workflow = None
        try:
            if conn_obj is None:
                from api import get_connection_by_id

                conn_obj = get_connection_by_id(task["connection_id"])
            if conn_obj is None:
                raise RuntimeError("resolved profiler connection is unavailable")

            duration = int(task.get("duration") or 60)
            mode = str(task.get("mode") or task.get("type") or "cpu")
            event = str(task.get("event") or mode)
            fmt = str(task.get("format") or "html")
            workflow = self.workflow_factory(
                conn_obj,
                progress_callback=lambda entry: self._sync_workflow_progress(
                    task_id,
                    entry,
                    duration,
                    bound_run=bool(task.get("run_id")),
                ),
            )
            with self._state_lock:
                self._running_workflows[task_id] = workflow

            output_dir = self._task_output_dir(task)
            result = workflow.run(
                duration=duration,
                fmt=fmt,
                output_dir=str(output_dir),
                mode=mode,
                event=event,
            )
            if not isinstance(result, dict):
                raise RuntimeError("Profiler workflow returned an invalid result")
            workflow_status = str(result.get("status") or "completed").lower()
            if workflow_status not in {"completed", "success", "succeeded"}:
                raise RuntimeError(str(result.get("message") or "Profiler workflow failed"))

            output_path = str(result.get("local_file") or "")
            artifacts = []
            if task.get("run_id"):
                output_path, artifacts = self._normalize_bound_artifact(task, result)
                artifacts = artifacts + self._profile_facts_artifact(task, artifacts, event)
                artifacts = artifacts + self._thread_facts_artifact(task, result)
            self.db.update(
                "profiler_tasks",
                {
                    "status": "completed",
                    "progress": 100,
                    "output_path": output_path,
                    "message": "CPU profiler completed",
                    "updated_at": self._now_text(),
                },
                "id = ?",
                (task_id,),
            )
            completion_result = {
                "status": "success",
                "stdout": self._workflow_stdout(workflow, result),
                "stderr": str(result.get("stderr") or ""),
                "exit_code": 0,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "error_message": "",
                "message": "CPU profiler completed",
                "command": "mcp:profiler_cpu",
                "artifacts": artifacts,
            }
            completion_result = self._persist_bound_completion_log(task, completion_result)
            self._complete_task(
                task_id,
                task,
                result,
                "completed",
                completion_result,
                completion_callback,
            )
        except Exception as exc:
            log.error("Profiler task failed: task_id=%s", task_id)
            self.db.update(
                "profiler_tasks",
                {
                    "status": "failed",
                    "message": "CPU profiler execution failed",
                    "updated_at": self._now_text(),
                },
                "id = ?",
                (task_id,),
            )
            completion_result = {
                "status": "failed",
                "stdout": self._workflow_stdout(workflow, {}),
                "stderr": str(exc),
                "exit_code": 1,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "error_message": "CPU profiler execution failed",
                "message": "CPU profiler execution failed",
                "command": "mcp:profiler_cpu",
                "artifacts": [],
            }
            completion_result = self._persist_bound_completion_log(task, completion_result)
            self._complete_task(
                task_id,
                task,
                {"message": str(exc), "stderr": str(exc)},
                "failed",
                completion_result,
                completion_callback,
            )
        finally:
            with self._state_lock:
                self._running_workflows.pop(task_id, None)
                getattr(self, "_running_threads", {}).pop(task_id, None)

    def _complete_task(
        self,
        task_id: str,
        task: Dict[str, Any],
        legacy_result: Dict[str, Any],
        profiler_status: str,
        completion_result: Dict[str, Any],
        completion_callback: Optional[CompletionCallback],
    ) -> None:
        run_id = str(task.get("run_id") or "")
        if run_id and completion_callback is not None:
            try:
                completion_callback(run_id, task_id, dict(task), completion_result)
            except Exception:
                # exc_info matters: without it a failed completion leaves the run
                # stuck in "running" with no diagnosable cause.
                log.exception(
                    "Profiler completion callback failed: task_id=%s run_id=%s",
                    task_id,
                    run_id,
                )
            return
        self._write_to_diagnosis_history(task_id, task, legacy_result, profiler_status)

    def _persist_bound_completion_log(
        self,
        task: Dict[str, Any],
        completion_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        run_id = str(task.get("run_id") or "")
        if not run_id:
            return completion_result
        result = dict(completion_result)
        log_path = RunLogStore(self.task_run_root).write_execution_log(
            run_id,
            command=str(result.get("command") or "mcp:profiler_cpu"),
            stdout=result.get("stdout") or "",
            stderr=result.get("stderr") or "",
        )
        result["log_ref"] = {"path": log_path}
        return result

    def _task_output_dir(self, task: Dict[str, Any]) -> Path:
        run_id = str(task.get("run_id") or "")
        if not run_id:
            self.output_root.mkdir(parents=True, exist_ok=True)
            return self.output_root
        safe_run_id = RunLogStore.validate_run_id(run_id)
        root = self.output_root.resolve(strict=False)
        root.mkdir(parents=True, exist_ok=True)
        root = root.resolve(strict=True)
        run_dir = (root / safe_run_id).resolve(strict=False)
        try:
            run_dir.relative_to(root)
        except ValueError as exc:
            raise ValueError("profiler output path escape rejected") from exc
        run_dir.mkdir(parents=False, exist_ok=True)
        return run_dir.resolve(strict=True)

    def _thread_facts_artifact(
        self,
        task: Dict[str, Any],
        result: Dict[str, Any],
    ) -> list[Dict[str, Any]]:
        """Register the thread-dump facts sidecar as a thread_dump_facts artifact.

        The raw threads JSON is written by the collection layer beside the HTML
        dump; moving it into the run directory and registering it here is what
        makes the B3 analysis reachable as Evidence instead of an orphan file.
        """
        source_text = str(result.get("threads_json_file") or "").strip()
        facts = result.get("thread_facts")
        if not source_text or not isinstance(facts, dict):
            return []

        run_id = RunLogStore.validate_run_id(task.get("run_id"))
        run_dir = self._task_output_dir(task)
        source = Path(source_text).resolve(strict=False)
        if not source.is_file():
            return []
        destination = (run_dir / source.name).resolve(strict=False)
        try:
            destination.relative_to(run_dir)
        except ValueError as exc:
            raise ValueError("thread facts path escape rejected") from exc
        if source != destination:
            os.replace(source, destination)

        state_counts = facts.get("state_counts") or {}
        contention = facts.get("lock_contention") or []
        top_lock = str((contention[0] or {}).get("lock") or "") if contention else ""
        return [{
            "artifact_type": "thread_dump_facts",
            "path": (self.output_relative_root / run_id / source.name).as_posix(),
            "format": "json",
            "headline_thread_count": int(facts.get("thread_count") or 0),
            "headline_blocked_count": int(state_counts.get("BLOCKED") or 0),
            "headline_deadlock_count": int(facts.get("deadlock_count") or 0),
            "headline_top_blocked_lock": top_lock,
        }]

    def _normalize_bound_artifact(
        self,
        task: Dict[str, Any],
        result: Dict[str, Any],
    ) -> tuple[str, list[Dict[str, str]]]:
        run_id = RunLogStore.validate_run_id(task.get("run_id"))
        run_dir = self._task_output_dir(task)
        source_text = str(result.get("local_file") or "").strip()
        if not source_text:
            raise RuntimeError("Profiler workflow did not produce an artifact")
        source = Path(source_text).resolve(strict=False)
        try:
            source.relative_to(run_dir)
        except ValueError as exc:
            raise ValueError("profiler artifact path escape rejected") from exc
        if not source.is_file():
            raise FileNotFoundError(source_text)

        pod_name = self._safe_pod_name(task.get("pod_name"))
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        # Derive the format from the artifact itself. It was hardcoded to html,
        # which silently renamed and mislabelled any non-html output (collapsed,
        # jfr, txt) produced on the bound run path.
        source_format = source.suffix.lstrip(".").lower() or "html"
        final_name = f"arthas-profiler-{pod_name}-{timestamp}.{source_format}"
        destination = (run_dir / final_name).resolve(strict=False)
        try:
            destination.relative_to(run_dir)
        except ValueError as exc:
            raise ValueError("profiler artifact destination escape rejected") from exc
        if source != destination:
            os.replace(source, destination)

        relative_path = (self.output_relative_root / run_id / final_name).as_posix()
        artifact = {
            "artifact_type": "profiler_artifact",
            "path": relative_path,
            "format": source_format,
        }
        return relative_path, [artifact]

    def _profile_facts_artifact(
        self,
        task: Dict[str, Any],
        artifacts: list[Dict[str, str]],
        event: str,
    ) -> list[Dict[str, str]]:
        """Attach a sidecar of structured facts for a collapsed-stack artifact.

        The facts are written beside the profile rather than into result_json,
        which is capped at 16KB and built from a fixed field set. The sidecar is
        addressable through the existing artifact_refs plumbing instead.

        Non-collapsed artifacts yield no sidecar: html flame graphs and jfr
        recordings are not parsed yet, and reporting nothing is honest where
        reporting zeros would read as "profiled and found no hotspot". A parse
        failure still writes a sidecar recording the failure, so the gap is
        explicit and machine-readable rather than silently absent.
        """
        profile = next(
            (item for item in artifacts if item.get("format") == "collapsed"), None
        )
        if profile is None:
            return []

        from services.evidence_parsers import CpuProfileParseError, parse_collapsed_file

        run_id = RunLogStore.validate_run_id(task.get("run_id"))
        run_dir = self._task_output_dir(task)
        source = (run_dir / Path(profile["path"]).name).resolve(strict=False)
        try:
            source.relative_to(run_dir)
        except ValueError as exc:
            raise ValueError("profile facts source path escape rejected") from exc

        try:
            facts = parse_collapsed_file(source, event=str(event or ""))
            payload: Dict[str, Any] = {
                "schema": "cpu-profile-facts-v1",
                "status": "success",
                "facts": facts.to_dict(),
            }
        except (CpuProfileParseError, OSError) as error:
            payload = {
                "schema": "cpu-profile-facts-v1",
                "status": "corrupt",
                "error": str(error)[:200],
            }
            facts = None

        headline: Dict[str, Any] = {}
        if facts is not None:
            # Headline numbers ride on the artifact so they become Evidence
            # attributes and are correlatable without reading the sidecar.
            top_self = facts.top_self_methods[0] if facts.top_self_methods else None
            headline = {
                "headline_total_samples": facts.total_samples,
                "headline_stack_count": facts.stack_count,
                "headline_top_self_method": top_self.method if top_self else "",
                "headline_top_self_percent": top_self.percent if top_self else 0.0,
                "headline_unresolved_percent": facts.unresolved_percent,
            }

        facts_name = f"{source.stem}.facts.json"
        destination = (run_dir / facts_name).resolve(strict=False)
        try:
            destination.relative_to(run_dir)
        except ValueError as exc:
            raise ValueError("profile facts destination escape rejected") from exc
        destination.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        return [{
            "artifact_type": "cpu_profile_facts",
            "path": (self.output_relative_root / run_id / facts_name).as_posix(),
            "format": "json",
            **headline,
        }]

    @staticmethod
    def _safe_pod_name(value: Any) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "pod")).strip(".-_")
        return safe or "pod"

    @staticmethod
    def _workflow_stdout(workflow: Any, result: Dict[str, Any]) -> str:
        explicit = result.get("stdout") or result.get("output")
        if explicit not in (None, ""):
            return explicit if isinstance(explicit, str) else json.dumps(explicit, ensure_ascii=False)
        logs = getattr(workflow, "logs", None)
        if logs:
            return json.dumps(logs, ensure_ascii=False)
        return ""

    def wait_for_task(self, task_id: str, timeout: Optional[float] = None) -> bool:
        with self._state_lock:
            thread = self._running_threads.get(task_id)
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return False
        task = self.db.fetch_one("SELECT status FROM profiler_tasks WHERE id = ?", (task_id,))
        return bool(task and task.get("status") in {"completed", "failed", "stopped"})

    def _start_legacy_watchdog(self, task_id: str, task: Dict[str, Any]) -> None:
        timeout_seconds = max(int(task.get("duration") or 60) * 3, 120)

        def watch():
            time.sleep(timeout_seconds)
            current = self.db.fetch_one("SELECT status FROM profiler_tasks WHERE id = ?", (task_id,))
            if not current or current.get("status") != "running":
                return
            workflow = self._running_workflows.get(task_id)
            if workflow is not None:
                try:
                    workflow.cancel()
                except Exception:
                    pass
            self.db.update(
                "profiler_tasks",
                {
                    "status": "failed",
                    "message": "Profiler task timed out",
                    "updated_at": self._now_text(),
                },
                "id = ?",
                (task_id,),
            )
            self._write_to_diagnosis_history(
                task_id,
                task,
                {"message": "Profiler task timed out"},
                "failed",
            )

        threading.Thread(target=watch, daemon=True, name=f"profiler-watchdog-{task_id}").start()

    def stop_task(self, task_id: str) -> Dict[str, Any]:
        task = self.db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (task_id,))
        if not task:
            return {"success": False, "message": f"Profiler task {task_id} does not exist"}
        if task["status"] not in ("running", "starting"):
            return {
                "success": False,
                "message": f"Profiler task status {task['status']} cannot be stopped",
            }
        workflow = self._running_workflows.get(task_id)
        if workflow is not None:
            workflow.cancel()
        self.db.update(
            "profiler_tasks",
            {
                "status": "stopped",
                "message": "Profiler task stopped",
                "updated_at": self._now_text(),
            },
            "id = ?",
            (task_id,),
        )
        return {"success": True, "message": "Profiler task stopped"}

    def get_task_status(self, task_id: str) -> Dict[str, Any]:
        task = self.db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (task_id,))
        if not task:
            return {"success": False, "message": f"Profiler task {task_id} does not exist"}
        workflow_logs: List[Dict[str, Any]] = []
        with self._state_lock:
            sampling_started_at = self._sampling_started_at.get(task_id, "")
            workflow = self._running_workflows.get(task_id)
        elapsed_seconds = self._elapsed_seconds(sampling_started_at)
        if workflow is not None:
            try:
                for entry in workflow.snapshot().get("logs") or []:
                    workflow_logs.append(
                        {
                            "time": entry.get("time") or "",
                            "level": entry.get("level") or "info",
                            "message": entry.get("message") or "",
                            "timestamp": entry.get("timestamp") or "",
                        }
                    )
            except Exception:
                log.debug("Unable to snapshot workflow logs: task_id=%s", task_id, exc_info=True)
        return {
            "success": True,
            "task": {
                "id": task["id"],
                "run_id": task.get("run_id") or "",
                "connection_id": task["connection_id"],
                "type": task["type"],
                "mode": task.get("mode", task["type"]),
                "event": task.get("event", ""),
                "duration": task.get("duration", 60),
                "format": task.get("format", ""),
                "status": task["status"],
                "progress": task.get("progress", 0),
                "output_path": task.get("output_path", ""),
                "message": task.get("message", ""),
                "sampling_started_at": sampling_started_at,
                "elapsed_seconds": elapsed_seconds,
                "workflow_logs": workflow_logs,
                "created_at": task.get("created_at", ""),
                "updated_at": task.get("updated_at", ""),
            },
        }

    @staticmethod
    def _elapsed_seconds(sampling_started_at: Any) -> Optional[int]:
        text = str(sampling_started_at or "").strip()
        if not text:
            return None
        started = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                started = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        if started is None:
            try:
                started = datetime.fromisoformat(text)
            except ValueError:
                return None
        if started.tzinfo is not None:
            started = started.replace(tzinfo=None)
        return max(0, int((datetime.now() - started).total_seconds()))

    def list_tasks(
        self,
        connection_id: str = None,
        user_id: int = None,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM profiler_tasks WHERE 1=1"
        params = []
        if connection_id:
            query += " AND connection_id = ?"
            params.append(connection_id)
        if user_id:
            query += " AND user_id = ?"
            params.append(user_id)
        query += " ORDER BY created_at DESC LIMIT 50"
        return [dict(task) for task in (self.db.fetch_all(query, tuple(params)) or [])]

    def delete_task(self, task_id: str) -> Dict[str, Any]:
        task = self.db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (task_id,))
        if not task:
            return {"success": False, "message": f"Profiler task {task_id} does not exist"}
        if task["status"] == "running":
            return {"success": False, "message": "Profiler task is still running"}
        self.db.delete("profiler_tasks", "id = ?", (task_id,))
        return {"success": True, "message": "Profiler task deleted"}

    def _write_to_diagnosis_history(
        self,
        task_id: str,
        task: Dict,
        result: Dict,
        status: str,
    ) -> None:
        try:
            now_ts = self._now_text()
            output_path = str(result.get("local_file") or "").strip()
            artifacts = []
            if output_path:
                artifacts.append(
                    {
                        "name": Path(output_path).name,
                        "local_path": str(Path(output_path).resolve()),
                        "type": task.get("type", "profiler"),
                    }
                )
            exit_code = 0 if status == "completed" else 1
            run_id = str(task.get("run_id") or task_id)
            result_data = build_result_payload(
                RunLogStore(self.task_run_root),
                run_id,
                status=status,
                command=f"profiler {task.get('event') or task.get('type') or ''}".strip(),
                stdout=result.get("stdout") or result.get("output") or "",
                stderr=result.get("stderr") or (result.get("message", "") if exit_code else ""),
                exit_code=exit_code,
                artifacts=artifacts,
                message=result.get("message", ""),
            )
            row = {
                "status": (
                    "success" if status == "completed" else "failed"
                ) if task.get("run_id") else status,
                "result_json": json.dumps(result_data, ensure_ascii=False),
                "exit_code": exit_code,
                "finished_at": now_ts,
                "duration_ms": int(task.get("duration") or 60) * 1000,
                "error_message": "" if status == "completed" else "Profiler execution failed",
                "log_path": result_data["log_ref"]["path"],
            }
            if task.get("run_id"):
                self.db.update("task_logs", row, "id = ?", (run_id,))
                return
            self.db.insert(
                "task_logs",
                {
                    "id": task_id,
                    "user_id": task.get("user_id"),
                    "capability_id": None,
                    "execution_mode": "manual",
                    "execution_type": "profiler",
                    "target_json": json.dumps(
                        {
                            "connection_id": task.get("connection_id", ""),
                            "cluster_name": task.get("cluster_name", ""),
                            "namespace": task.get("namespace", ""),
                            "pod_name": task.get("pod_name", ""),
                            "type": task.get("type", ""),
                        }
                    ),
                    "started_at": task.get("created_at", now_ts),
                    **row,
                },
            )
        except Exception:
            log.error("Unable to persist profiler diagnosis history: task_id=%s", task_id, exc_info=True)

    @staticmethod
    def _now_text() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_profiler_service: Optional[ProfilerService] = None


def get_profiler_service() -> ProfilerService:
    global _profiler_service
    if _profiler_service is None:
        _profiler_service = ProfilerService()
    return _profiler_service
