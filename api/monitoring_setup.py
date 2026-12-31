"""Admin-only onboarding checks; never accept a Prometheus endpoint from the client."""
import os
import re
import time

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from api.clusters import admin_required
from backend import app_context
from models.user import User
from services import incident_review as review, incident_sources, micrometer_snapshot as snapshot


monitoring_bp = Blueprint("monitoring_setup", __name__)


@monitoring_bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@monitoring_bp.get("/monitoring-setup")
@login_required
@admin_required
def setup_page():
    return current_app.send_static_file("monitoring-setup.html")


def _clusters():
    return [{"name": c["name"], "id": c.get("id") or c["name"],
             "proxy": bool(snapshot.configured_service(c["name"]))}
            for c in app_context.load_clusters() if c.get("name")]


@monitoring_bp.get("/api/monitoring-setup")
@login_required
@admin_required
def settings():
    return jsonify(clusters=_clusters(), history=bool(os.getenv("AIOPS_PROMETHEUS_URL", "").strip()))


@monitoring_bp.post("/api/monitoring-setup")
@login_required
@admin_required
def check():
    body = request.get_json(silent=True)
    if (not isinstance(body, dict) or set(body) != {"cluster", "namespace", "pod", "uid"}
            or not all(isinstance(v, str) and v for v in body.values())
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", body["namespace"])
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", body["pod"])):
        return jsonify(error="invalid_target"), 400
    cluster = body["cluster"]
    if sum(c["name"] == cluster for c in _clusters()) != 1:
        return jsonify(error="unknown_cluster"), 409
    runner, error = app_context.make_runner(cluster)
    if error or not runner:
        return jsonify(error="unknown_cluster"), 409
    labels = {"cluster": cluster, "namespace": body["namespace"], "pod": body["pod"], "pod_uid": body["uid"]}
    end = int(time.time()) - 60
    service = snapshot.configured_service(cluster)
    reader = snapshot.ServiceReader(runner, service, labels, end)
    result = {"end": end, "uid": body["uid"]}
    try:
        reader.check_target()
        try:
            result["history"] = review.check_coverage(labels, end)
        except review.MetricsUnavailable as exc:
            result["history_error"] = str(exc)
        if service:
            try:
                result["sources"] = incident_sources.source_report(reader)
            except review.MetricsUnavailable as exc:
                result["source_error"] = str(exc)
        else:
            result["source_error"] = "metrics_not_configured"
        reader.check_target()
    except review.MetricsUnavailable:
        return jsonify(error="target_changed_or_unavailable"), 409
    user = User.get_by_id(current_user.id)
    if not user or not user.is_active or not user.is_admin:
        return jsonify(error="access_revoked"), 403
    return jsonify(result)
