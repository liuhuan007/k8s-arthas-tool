"""Bounded, read-only Pod file access for a human-selected connection.

No arbitrary shell, no write/upload, no container or host path supplied as a
target. All commands are fixed templates and the path policy is server-owned.
"""
import base64
import binascii
import codecs
import os
import re
import shlex
from pathlib import PurePosixPath

DEFAULT_ROOTS = ("/app/logs", "/logs", "/var/log")
MAX_ENTRIES = 200
PREVIEW_BYTES = 64 * 1024
DOWNLOAD_BYTES = 16 * 1024 * 1024
# Even configured roots may not grant system, credential, process or device paths.
FORBIDDEN_ROOTS = ("/proc", "/sys", "/dev", "/etc", "/root", "/run", "/var/run",
                   "/boot", "/home", "/var/lib/kubelet", "/var/lib/docker", "/var/lib/containerd")
SENSITIVE = re.compile(
    r"(^\.|(?:^|[._-])(?:secret|secrets|token|tokens|credential|credentials|password|passwd|shadow|"
    r"serviceaccount|kubeconfig|privatekey)(?:$|[._-])|\.(?:pem|key|p12|pfx|jks|keystore)$)",
    re.IGNORECASE,
)


class FilePolicyError(ValueError):
    pass


def within(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def clean_path(path):
    if (not isinstance(path, str) or not path.startswith("/") or len(path) > 1024 or "\\" in path or any(0xD800 <= ord(c) <= 0xDFFF for c in path)
            or path == "/" or any(ord(c) < 32 or ord(c) == 127 for c in path)
            or any(not part or part in (".", "..") or SENSITIVE.search(part)
                   for part in path.split("/")[1:])):
        raise FilePolicyError("路径不在受控文件范围内")
    if any(within(path, prefix) or within(prefix, path) for prefix in FORBIDDEN_ROOTS):
        raise FilePolicyError("系统目录和敏感路径不可访问")
    return path


def roots_from_env():
    raw = os.environ.get("POD_FILE_BROWSER_ROOTS")
    if raw is None:
        return DEFAULT_ROOTS
    # An explicitly blank setting disables all roots; invalid config fails closed.
    if not raw.strip():
        return ()
    roots = tuple(dict.fromkeys(clean_path(part.strip()) for part in raw.split(",")))
    if len(roots) > 20:
        raise FilePolicyError("文件根目录配置过多")
    return roots


def policy_path(path, roots, blocked_mounts):
    path = clean_path(path)
    if not any(within(path, root) for root in roots):
        raise FilePolicyError("路径不在管理员允许的根目录内")
    if any(within(path, mount) for mount in blocked_mounts):
        raise FilePolicyError("敏感或非受管挂载不可访问")
    return path


def pod_identity(connection):
    """Resolve and pin one running container, never fall back to the first of many."""
    target = connection.target
    pod = connection.executor.get_pod_json(target.namespace, target.pod_name)
    if not isinstance(pod, dict):
        raise FilePolicyError("无法核实 Pod 实例，请重新连接")
    meta, status = pod.get("metadata", {}), pod.get("status", {})
    if (meta.get("name") != target.pod_name or meta.get("namespace") != target.namespace
            or not meta.get("uid") or meta.get("deletionTimestamp") or status.get("phase") != "Running"):
        raise FilePolicyError("目标 Pod 已变化或未运行")
    spec = pod.get("spec", {})
    containers = spec.get("containers", [])
    name = target.container
    if not name and len(containers) == 1:
        name = containers[0].get("name")
    selected = [c for c in containers if c.get("name") == name]
    running = [c for c in status.get("containerStatuses", []) if c.get("name") == name
               and c.get("containerID") and isinstance(c.get("state", {}).get("running"), dict)]
    if not name or len(selected) != 1 or len(running) != 1:
        raise FilePolicyError("请先连接一个明确且运行中的容器")
    # Only ordinary bounded app-storage mounts may be browsed. Unknown sources,
    # hostPath, projected/secret/configMap/CSI mounts are excluded.
    volumes = {v.get("name"): v for v in spec.get("volumes", [])}
    blocked = []
    for mount in selected[0].get("volumeMounts", []):
        volume = volumes.get(mount.get("name"), {})
        if not any(key in volume for key in ("emptyDir", "persistentVolumeClaim")):
            path = mount.get("mountPath")
            if not isinstance(path, str) or not path.startswith("/"):
                raise FilePolicyError("容器挂载信息不完整")
            blocked.append(path.rstrip("/") or "/")
    return {"pod_uid": meta["uid"], "container": name, "container_id": running[0]["containerID"],
            "restart_count": running[0].get("restartCount")}, tuple(sorted(blocked))


# Shell parameters are quoted data. The remote script never receives arbitrary
# commands and uses physical path checks plus a checked descriptor for reads.
_LIST_SCRIPT = r'''
set -eu
export LC_ALL=C
path=$1
limit=$2
[ "$(readlink -f "$path")" = "$path" ] && [ -d "$path" ] || exit 42
cd -P "$path"
[ "$(pwd -P)" = "$path" ] || exit 42
n=0
for entry in ./*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  [ ! -L "$entry" ] || continue
  if [ -d "$entry" ]; then kind=d
  elif [ -f "$entry" ] && [ "$(stat -c %h "$entry")" = 1 ]; then kind=f
  else continue
  fi
  if [ "$n" -ge "$limit" ]; then printf 'more\000'; break; fi
  printf '%s\000%s\000' "$kind" "${entry#./}"
  n=$((n+1))
done
[ "$(pwd -P)" = "$path" ] || exit 42
'''
_READ_SCRIPT = r'''
set -eu
export LC_ALL=C
path=$1
limit=$2
mode=$3
[ "$(readlink -f "$path")" = "$path" ] && [ -f "$path" ] && [ ! -L "$path" ] || exit 42
# Open first, then check the actual fd before reading any bytes.
exec 3< "$path"
fd=/proc/$$/fd/3
[ "$(readlink -f "$fd")" = "$path" ] && [ -f "$fd" ] || exit 42
# Hard links could point to material outside a configured root.
[ "$(stat -L -c %h "$fd")" = 1 ] || exit 42
if [ "$mode" = download ]; then
  # Read size and mutation fingerprint in one stat, not two separate snapshots.
  before=$(stat -L -c '%s|%d|%i|%y|%z|%h' "$fd")
  size=${before%%|*}
  [ "${before##*|}" = 1 ] || exit 42
else
  size=$(stat -L -c %s "$fd")
fi
case "$size" in ''|*[!0-9]*) exit 42;; esac
if [ "$mode" = download ] && [ "$size" -gt "$limit" ]; then exit 43; fi
printf '%s\n' "$size"
head -c "$limit" <&3 | base64
[ "$(readlink -f "$fd")" = "$path" ] || exit 42
if [ "$mode" = download ]; then
  [ "$(stat -L -c '%s|%d|%i|%y|%z|%h' "$fd")" = "$before" ] || exit 44
fi
'''


def command_for(script, *args, timeout=25):
    # KubectlExecutor.exec_pod already wraps sh -c; inner positional arguments
    # avoid interpolating file names in shell syntax.
    return f"timeout {timeout} sh -c " + shlex.quote(script) + " pod-file-browser " + " ".join(shlex.quote(str(v)) for v in args)


def list_directory(connection, identity, path, roots, blocked_mounts):
    path = policy_path(path, roots, blocked_mounts)
    target = connection.target
    rc, output, _ = connection.executor.exec_pod(
        target.namespace, target.pod_name, identity["container"],
        command_for(_LIST_SCRIPT, path, MAX_ENTRIES, timeout=12), timeout=15)
    if rc:
        raise FilePolicyError("目录不存在、不允许访问，或容器缺少安全检查工具")
    if len(output) > 250000:
        raise FilePolicyError("目录响应超出安全限制")
    parts = output.split("\0")
    if parts[-1] != "":
        raise FilePolicyError("目录响应格式不完整")
    parts.pop()
    truncated = bool(parts and parts[-1] == "more")
    if truncated:
        parts.pop()
    if len(parts) % 2 or len(parts) > MAX_ENTRIES * 2:
        raise FilePolicyError("目录响应格式异常")
    entries = []
    for kind, name in zip(parts[::2], parts[1::2]):
        if kind not in ("d", "f") or not name or "/" in name:
            continue
        full = path + "/" + name
        try:
            policy_path(full, roots, blocked_mounts)
        except FilePolicyError:
            continue
        entries.append({"name": name, "path": full, "directory": kind == "d"})
    return {"entries": sorted(entries, key=lambda item: (not item["directory"], item["name"])),
            "path": path, "truncated": truncated}


def read_file(connection, identity, path, roots, blocked_mounts, *, preview=False):
    path = policy_path(path, roots, blocked_mounts)
    limit = PREVIEW_BYTES if preview else DOWNLOAD_BYTES
    target = connection.target
    rc, output, _ = connection.executor.exec_pod(
        target.namespace, target.pod_name, identity["container"],
        command_for(_READ_SCRIPT, path, limit, "preview" if preview else "download"), timeout=30)
    if rc == 43:
        raise FilePolicyError("文件超过 16 MiB 下载上限，请使用受管采集工具")
    if rc == 44:
        raise FilePolicyError("下载期间文件内容变化，请在文件稳定后重试，或使用受管采集工具")
    if rc:
        raise FilePolicyError("文件不存在、路径不安全，或容器缺少安全检查工具")
    try:
        size_line, encoded = output.split("\n", 1)
        if not re.fullmatch(r"[0-9]{1,18}", size_line):
            raise ValueError("invalid size")
        size = int(size_line)
        if len(encoded) > (limit * 2 + 1024):
            raise ValueError("oversized result")
        data = base64.b64decode("".join(encoded.splitlines()), validate=True)
        if len(data) != min(size, limit) or (not preview and size > limit):
            raise ValueError("incomplete file")
    except (ValueError, binascii.Error) as exc:
        raise FilePolicyError("文件内容变化或传输不完整，请刷新后重试") from exc
    if preview:
        try:
            # A bounded prefix can stop within the last UTF-8 character.
            # Keep strict decoding; only an incomplete trailing character is withheld.
            text = codecs.getincrementaldecoder("utf-8")(errors="strict").decode(data, final=size <= limit)
        except UnicodeDecodeError as exc:
            raise FilePolicyError("仅支持 UTF-8 文本预览，请使用下载") from exc
        if any(ord(c) < 32 and c not in "\t\r\n" for c in text):
            raise FilePolicyError("二进制文件不支持文本预览")
        return {"path": path, "text": text, "truncated": size > limit, "size": size}
    return data, PurePosixPath(path).name
