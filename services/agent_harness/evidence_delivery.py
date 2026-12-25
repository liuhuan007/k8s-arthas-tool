from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .runtime_config import evidence_automation_enabled

log = logging.getLogger(__name__)

_RETRY_DELAYS = (5, 15, 45, 135, 405)
_MAX_ATTEMPTS = 6
_TERMINAL_STATUSES = {"success", "succeeded", "completed", "failed", "error", "cancelled", "timeout"}


def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
    value = row.get("result_json")
    if isinstance(value, str) and value.strip():
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("task result_json must be an object")
    return dict(value)


class EvidenceDeliveryService:
    def __init__(
        self,
        database,
        *,
        clock: Callable[[], float] = time.time,
        hub_factory: Callable[[Any], Any] | None = None,
        lease_seconds: float = 30,
    ):
        self._db = database
        self._clock = clock
        self._hub_factory = hub_factory
        self._lease_seconds = lease_seconds
        self._stop_event = threading.Event()
        self._thread = None
        self._reconcile_lock = threading.Lock()
        self._last_reconcile = 0.0

    def _row(self, run_id: str):
        return self._db.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))

    def _result(self, row, state: str):
        payload = _payload(row) if row and row.get("result_json") is not None else {}
        return {
            "run_id": row["id"] if row else "",
            "delivery_state": state,
            "delivery_cycle": payload.get("delivery_cycle", 1),
            "delivery_attempt_count": payload.get("delivery_attempt_count", 0),
            "delivery_lease_until": payload.get("delivery_lease_until", 0),
            "delivery_next_retry_at": payload.get("delivery_next_retry_at", 0),
        }

    def _sync_cycle(self, payload: dict[str, Any]) -> None:
        cycles = payload.setdefault("delivery_cycles", [])
        cycle = int(payload.get("delivery_cycle", 1))
        snapshot = {
            "cycle": cycle,
            "state": payload.get("delivery_state", "pending"),
            "attempt_count": payload.get("delivery_attempt_count", 0),
            "lease_owner": payload.get("delivery_lease_owner", ""),
            "lease_until": payload.get("delivery_lease_until", 0),
            "next_retry_at": payload.get("delivery_next_retry_at", 0),
            "last_error": payload.get("delivery_last_error", ""),
        }
        for index, item in enumerate(cycles):
            if isinstance(item, dict) and item.get("cycle") == cycle:
                cycles[index] = snapshot
                break
        else:
            cycles.append(snapshot)

    def claim(self, run_id: str, *, stale: bool = False):
        owner = uuid.uuid4().hex
        now = float(self._clock())
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM task_logs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None, "not_found"
            record = dict(row)
            if str(record.get("status") or "").lower() not in _TERMINAL_STATUSES:
                return record, "ineligible"
            payload = _payload(record)
            state = payload.get("delivery_state") or payload.get("_evidence_delivery")
            if state in {"delivered", "dead_letter"}:
                return record, state
            if state != "pending":
                return record, "ineligible"
            attempts = int(payload.get("delivery_attempt_count", 0))
            if attempts >= _MAX_ATTEMPTS:
                payload["delivery_state"] = "dead_letter"
                self._sync_cycle(payload)
                connection.execute(
                    "UPDATE task_logs SET result_json = ? WHERE id = ?",
                    (json.dumps(payload, ensure_ascii=False), run_id),
                )
                record["result_json"] = json.dumps(payload, ensure_ascii=False)
                return record, "dead_letter"
            if float(payload.get("delivery_lease_until", 0)) > now:
                return record, "not_due"
            if float(payload.get("delivery_next_retry_at", 0)) > now:
                return record, "not_due"
            payload.update({
                "delivery_state": "pending",
                "_evidence_delivery": "pending",
                "delivery_cycle": int(payload.get("delivery_cycle", 1)),
                "delivery_attempt_count": attempts + 1,
                "delivery_lease_owner": owner,
                "delivery_lease_until": now + self._lease_seconds,
                "delivery_last_attempt_at": now,
            })
            self._sync_cycle(payload)
            record["result_json"] = json.dumps(payload, ensure_ascii=False)
            connection.execute(
                "UPDATE task_logs SET result_json = ? WHERE id = ?",
                (record["result_json"], run_id),
            )
            return record, "pending"

    def _finish(self, run_id: str, owner: str, result: dict[str, Any] | None, error: bool) -> str:
        now = float(self._clock())
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM task_logs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return "not_found"
            record = dict(row)
            payload = _payload(record)
            if (
                str(record.get("status") or "").lower() not in _TERMINAL_STATUSES
                or payload.get("delivery_lease_owner") != owner
            ):
                return "lease_lost"
            payload["delivery_lease_owner"] = ""
            payload["delivery_lease_until"] = 0
            if not error:
                payload["delivery_state"] = "delivered"
                payload["_evidence_delivery"] = "delivered"
                payload["_evidence_delivery_result"] = result
                payload.pop("delivery_last_error", None)
            else:
                attempts = int(payload.get("delivery_attempt_count", 0))
                payload["delivery_last_error"] = "evidence_hub_unavailable"
                if attempts >= _MAX_ATTEMPTS:
                    payload["delivery_state"] = "dead_letter"
                    payload["_evidence_delivery"] = "dead_letter"
                    payload["delivery_next_retry_at"] = None
                else:
                    payload["delivery_state"] = "pending"
                    payload["delivery_next_retry_at"] = now + _RETRY_DELAYS[attempts - 1]
            self._sync_cycle(payload)
            connection.execute(
                "UPDATE task_logs SET result_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
            record["result_json"] = json.dumps(payload, ensure_ascii=False)
            return payload["delivery_state"]

    def deliver_once(self, run_id: str) -> dict[str, Any]:
        row, state = self.claim(run_id)
        if state != "pending":
            return self._result(row, state) if row else self._result({"id": run_id}, state)
        return self._deliver_claimed(row)

    def _renew_lease(self, run_id: str, owner: str) -> bool:
        now = float(self._clock())
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM task_logs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return False
            payload = _payload(dict(row))
            if payload.get("delivery_lease_owner") != owner:
                return False
            payload["delivery_lease_until"] = now + self._lease_seconds
            self._sync_cycle(payload)
            connection.execute(
                "UPDATE task_logs SET result_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
        return True

    def _deliver_claimed(self, row) -> dict[str, Any]:
        run_id = row["id"]
        payload = _payload(row)
        owner = payload["delivery_lease_owner"]
        stop_renewal = threading.Event()

        def renew_lease():
            while not stop_renewal.wait(max(self._lease_seconds / 3, 0.001)):
                try:
                    if not self._renew_lease(run_id, owner):
                        return
                except Exception:
                    log.exception("Evidence lease renewal failed for run %s", run_id)
                    return

        renewal = threading.Thread(target=renew_lease, name=f"evidence-lease-{run_id}", daemon=True)
        renewal.start()
        try:
            if self._hub_factory is None:
                from .evidence_hub import get_evidence_hub

                hub = get_evidence_hub(database=self._db)
            else:
                hub = self._hub_factory(self._db)
            result = hub.ingest_task_run(row)
        except Exception:
            log.exception("Evidence delivery failed for run %s", run_id)
            state = self._finish(run_id, owner, None, error=True)
        else:
            state = self._finish(run_id, owner, result, error=False)
        stop_renewal.set()
        renewal.join(timeout=1)
        row = self._row(run_id)
        return self._result(row or {"id": run_id}, state)

    def redrive(self, run_id: str, *, operator_id: int, reason: str) -> dict[str, Any]:
        if not str(reason or "").strip():
            raise ValueError("redrive reason is required")
        if type(operator_id) is not int or operator_id <= 0:
            raise ValueError("operator_id is required")
        now = float(self._clock())
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM task_logs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                raise LookupError("run not found")
            record = dict(row)
            payload = _payload(record)
            if (payload.get("delivery_state") or payload.get("_evidence_delivery")) != "dead_letter":
                raise ValueError("only dead-letter evidence can be redriven")
            self._sync_cycle(payload)
            previous = int(payload.get("delivery_cycle", 1))
            payload["delivery_cycle"] = previous + 1
            payload["delivery_state"] = "pending"
            payload["_evidence_delivery"] = "pending"
            payload["delivery_attempt_count"] = 0
            payload["delivery_lease_owner"] = ""
            payload["delivery_lease_until"] = 0
            payload["delivery_next_retry_at"] = now
            payload.pop("delivery_last_error", None)
            payload.setdefault("redrive_history", []).append({
                "operator_id": operator_id,
                "reason": str(reason).strip(),
                "at": now,
                "from_cycle": previous,
            })
            self._sync_cycle(payload)
            connection.execute(
                "UPDATE task_logs SET result_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), run_id),
            )
            record["result_json"] = json.dumps(payload, ensure_ascii=False)
            return self._result(record, "pending")

    def reconcile_stale(self) -> int:
        if not self._reconcile_lock.acquire(blocking=False):
            return 0
        try:
            now = float(self._clock())
            if now - self._last_reconcile < 300:
                return 0
            cutoff = datetime.fromtimestamp(float(self._clock()) - 300, timezone.utc).isoformat()
            rows = self._pending_rows(stale=True, cutoff=cutoff)
            recovered = 0
            for row in rows:
                record, state = self.claim(row["id"], stale=True)
                if state == "pending":
                    recovered += 1
                    self._deliver_claimed(record)
            self._last_reconcile = now
            return recovered
        finally:
            self._reconcile_lock.release()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="evidence-delivery", daemon=True)
        self._thread.start()

    def _pending_rows(self, *, stale: bool = False, cutoff: str | None = None):
        now = float(self._clock())
        predicate = (
            "json_valid(result_json) AND "
            "COALESCE(json_extract(result_json, '$.delivery_state'), "
            "json_extract(result_json, '$._evidence_delivery')) = 'pending'"
        )
        if stale:
            predicate += (
                " AND finished_at IS NOT NULL AND julianday(finished_at) <= julianday(?)"
                " AND COALESCE(json_extract(result_json, '$.delivery_next_retry_at'), 0) <= ?"
            )
        return self._db.fetch_all(
            "SELECT id FROM task_logs WHERE status IN ('success','succeeded','completed','failed','error','cancelled','timeout') "
            f"AND ({predicate}) ORDER BY COALESCE(finished_at, created_at), id LIMIT 100",
            (cutoff, now) if stale else (),
        )

    def _run_once(self) -> None:
        if not evidence_automation_enabled():
            return
        try:
            for row in self._pending_rows():
                try:
                    self.deliver_once(row["id"])
                except (ValueError, TypeError):
                    log.exception("Invalid evidence delivery record %s skipped", row["id"])
            self.reconcile_stale()
        except Exception:
            log.exception("Evidence delivery worker iteration failed")

    def _run(self) -> None:
        while not self._stop_event.wait(5):
            self._run_once()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            # Shutdown must not race an in-flight ingest writing its final state.
            self._thread.join()


_delivery_services: dict[str, EvidenceDeliveryService] = {}
_delivery_lock = threading.Lock()


def get_evidence_delivery_service(database):
    key = str(Path(database.path).resolve())
    with _delivery_lock:
        service = _delivery_services.get(key)
        if service is None:
            service = EvidenceDeliveryService(database)
            _delivery_services[key] = service
        if evidence_automation_enabled() and (service._thread is None or not service._thread.is_alive()):
            service.start()
        return service


def stop_evidence_delivery_service(database) -> bool:
    key = str(Path(database.path).resolve())
    with _delivery_lock:
        service = _delivery_services.pop(key, None)
    if service is None:
        return False
    service.stop()
    return True
