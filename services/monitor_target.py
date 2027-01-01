"""Resolve the authorized Pod and bind monitoring reads to the live instance."""
from dataclasses import dataclass
import re

from services.authorization_service import AuthorizationService


class MonitorError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class MonitorTarget:
    cluster: str
    namespace: str
    pod: str
    container: str
    uid: str = ""
    container_id: str = ""
    connection_id: str = ""
    connection_container: str = ""

    def authorize(self, user):
        if not (AuthorizationService.can_access_cluster(user, self.cluster)
                and AuthorizationService.can_access_namespace(user, self.cluster, self.namespace)):
            raise MonitorError("无权访问此命名空间", 403)

    @classmethod
    def resolve(cls, database, user, data, *, log_scope=False):
        if not isinstance(data, dict):
            raise MonitorError("监控目标无效", 400)

        def field(*keys):
            values = [data[k] for k in keys if data.get(k) not in (None, "")]
            if any(not isinstance(v, str) or v != values[0] for v in values):
                raise MonitorError("监控目标参数冲突", 400)
            return values[0] if values else ""

        values = [field("cluster_name", "cluster"), field("namespace"),
                  field("pod_name", "pod"), field("container", "container_name")]
        connection = field("connection_id", "conn_id")
        anchor = ""
        requested_anchor = field("connection_container")
        if requested_anchor and not connection:
            raise MonitorError("连接容器缺少对应连接", 400)
        if connection:
            row = database.fetch_one("SELECT * FROM connections WHERE id=?", (connection,))
            if not row or not (user.is_admin or row["owner_user_id"] == user.id):
                raise MonitorError("无权访问此连接", 403)
            anchor = row["container_name"] or ""
            # Logs may select an explicit sibling of the same authorized Pod.
            # The connection's original container is still bound, even after
            # a reconnect, and ordinary monitor routes stay container-scoped.
            if requested_anchor and (not log_scope or requested_anchor != anchor):
                raise MonitorError("连接容器已变化，请刷新监控")
            for i, key in enumerate(("cluster_name", "namespace", "pod_name", "container_name")):
                sibling_log = i == 3 and log_scope and bool(requested_anchor)
                if values[i] and row[key] and values[i] != row[key]:
                    if not sibling_log:
                        raise MonitorError("连接目标已变化，请重新选择")
                    if not field("pod_uid") or not field("container_id"):
                        raise MonitorError("请刷新监控以确认日志容器实例", 400)
                values[i] = values[i] or row[key] or ""
        cluster, ns, pod, container = values
        ns = ns or "default"
        if (not cluster.strip() or not _LABEL.fullmatch(ns) or len(pod) > 253
                or not all(_LABEL.fullmatch(part) for part in pod.split("."))
                or (container and not _LABEL.fullmatch(container))):
            raise MonitorError("监控目标无效", 400)
        target = cls(cluster, ns, pod, container, field("pod_uid"), field("container_id"), connection, anchor)
        target.authorize(user)
        return target

    def read(self, runner, *, pod_only=False):
        obj = runner.get_pod_json(self.namespace, self.pod)
        if not isinstance(obj, dict):
            raise MonitorError("无法核实 Pod 实例，请刷新后重试", 502)
        meta = obj.get("metadata", {})
        uid = meta.get("uid")
        if (not uid or meta.get("name") != self.pod or meta.get("namespace") != self.namespace
                or meta.get("deletionTimestamp") or (self.uid and self.uid != uid)):
            raise MonitorError("Pod 实例已变化，请重新选择")
        if pod_only:
            return (uid, "", "", 0), obj
        names = [c["name"] for c in obj["spec"]["containers"]]
        selected = self.container or (names[0] if len(names) == 1 else "")
        if not selected or selected not in names:
            raise MonitorError("请明确选择当前 Pod 中的容器")
        status = obj.get("status", {})
        current = next((c for c in status.get("containerStatuses", []) if c["name"] == selected), {})
        cid = current.get("containerID", "")
        if self.container_id and cid != self.container_id:
            raise MonitorError("容器已重启，请刷新监控")
        if status.get("phase") == "Running" and not cid:
            raise MonitorError("容器实例尚未就绪，请刷新后重试")
        return (uid, selected, cid, current.get("restartCount", 0)), obj

    def verify(self, runner, identity):
        actual, obj = self.read(runner, pod_only=not identity[1])
        if actual != identity:
            raise MonitorError("采集期间 Pod 或容器实例已变化，已丢弃结果")
        return obj
