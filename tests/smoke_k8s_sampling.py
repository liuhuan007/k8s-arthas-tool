"""Opt-in single-target pilot. Default is read-only. No cluster selection from ambient defaults."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.core.arthas_client import command_result
from backend.core.connection import ArthasConnection
from backend.core.kubectl import KubectlExecutor
from backend.core.models import PodTarget
from backend.core.profiler import ProfilerWorkflow, profiler_state
from backend.pod_monitor import _poll_point
from services.evidence_parsers.cpu_profile import parse_collapsed_file


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def probe_disk(agent):
    rc, output, err = agent._exec("df -Pk /tmp", timeout=10)
    if rc:
        if "timeout" in err.lower() or "超时" in err:
            raise RuntimeError("disk_probe_timeout")
        raise RuntimeError(f"disk_probe_failed (rc={rc})")
    fields = output.strip().splitlines()[-1].split() if output.strip() else []
    require(len(fields) >= 6 and fields[-3].isdigit(), "disk_probe_invalid")
    free = int(fields[-3])
    require(free > 262144, f"disk_low ({free} KiB)")
    return free


def main(args):
    runner = KubectlExecutor("", args.context)
    t = PodTarget(args.context, args.namespace, args.pod, args.container)
    conn = ArthasConnection(runner, t)
    signature = args.uid, args.pid, args.start_ticks
    agent = conn.agent_mgr
    timeline = []

    def check_target():
        pod = runner.get_pod_json(t.namespace, t.pod_name)
        require(pod and pod["metadata"]["uid"] == args.uid and not pod["metadata"].get("deletionTimestamp"),
                "pod identity changed")
        statuses = [c for c in pod["status"]["containerStatuses"] if c["name"] == t.container]
        require(len(statuses) == 1 and statuses[0]["ready"] and
                statuses[0]["restartCount"] == args.restarts, "container no longer healthy")
        rc, raw, _ = agent._exec(f"cat /proc/{args.pid}/stat", timeout=4)
        require(rc == 0 and int(raw.rpartition(')')[2].split()[19]) == args.start_ticks, "JVM changed")

    def metrics(stage):
        point = _poll_point(runner, t.namespace, t.pod_name, t.container)
        require(point["pod_info"]["uid"] == args.uid, "stale metrics")
        free = probe_disk(agent)
        sample = dict(stage=stage, cpu_m=point["cpu_m"], memory=point["mem_bytes"],
                      free_kib=free, ts=point["ts"])
        timeline.append(sample)
        print(json.dumps(sample), flush=True)
        require(sample["cpu_m"] is not None and sample["memory"], "metrics_unavailable")
        require(sample["cpu_m"] < args.max_cpu_m
                and sample["memory"] < args.max_memory_mib * 1048576,
                "pilot resource threshold exceeded")

    def listeners():
        rc, result, _ = agent._exec(
            """awk '$4=="0A" && $2 ~ /:(2173|0E4A)$/ {print $2}' /proc/net/tcp /proc/net/tcp6""")
        require(rc == 0, "cannot inspect listeners")
        return result.strip()

    check_target()
    require(conn.connect_pod()[0], "pod connection failed")
    require(agent.find_java_pid(force=True) == args.pid, "different Java process selected")
    require(not listeners(), "existing listener, no attach permitted")
    rc, _, _ = agent._exec("test -r /app/arthas/arthas-core.jar && test -r /app/arthas/arthas-boot.jar "
                           "&& test -w /tmp && command -v stat && command -v tar && command -v sha256sum")
    require(rc == 0, "local Arthas distribution or transfer tools unavailable")
    metrics("before")
    fixture = "/etc/hostname"
    stamp = ProfilerWorkflow._remote_file_stamp(runner, t, fixture)
    require(stamp and int(stamp.split(":")[0]) <= 1024, "unexpected hostname file")
    with tempfile.TemporaryDirectory(prefix="pilot-transfer-") as folder:
        local = Path(folder) / "probe"
        rc, _, _ = runner.cp_from_pod(t.namespace, t.pod_name, t.container, fixture, str(local))
        require(rc == 0 and local.stat().st_size == int(stamp.split(":")[0]), "transfer failed")
        digest = hashlib.sha256(local.read_bytes()).hexdigest()
        require(ProfilerWorkflow._remote_file_stamp(runner, t, fixture, expected_digest=digest) == stamp,
                "transfer checksum mismatch")
        print("PASS read-only transfer and remote checksum", local.stat().st_size, "bytes", flush=True)
    check_target()
    print("PASS pinned Pod, Java PID, start ticks, exec, metrics, disk and offline distribution", flush=True)
    if not args.confirm_cpu_10s:
        if args.verify_java_port is not None:
            require(1 <= args.verify_java_port <= 65535, "invalid listener port")
            # A pre-existing Java listener can exercise the identity probe without attaching Arthas.
            listener = PodTarget(args.context, args.namespace, args.pod, args.container,
                                 arthas_http_port=args.verify_java_port)
            probe = ArthasConnection(runner, listener)
            probe.java_pid = args.pid
            began = time.monotonic()
            require(probe._jvm_identity() == signature, "listener not owned by expected JVM")
            print("PASS read-only Java listener identity, elapsed_ms", round((time.monotonic() - began) * 1000))
            check_target()
        return

    flow = ProfilerWorkflow(conn)
    done = threading.Event()
    abort = []
    started = False
    attempts = []
    remote = []
    tunnel = None
    watcher = None
    attached = False

    def monitor():
        try:
            while not done.wait(2):
                check_target()
                if started and not remote:
                    metrics("during")
        except Exception as exc:
            abort.append(type(exc).__name__)
            flow.cancel()

    try:
        require(not listeners(), "listener appeared")
        check_target()
        # Never run the normal discovery/attach fallback on an unverified replacement.
        rc, out, _ = agent._exec(
            f"""test "$(awk '{{print $22}}' /proc/{args.pid}/stat)" = {args.start_ticks} &&
            java -Xms16m -Xmx64m -XX:+UseSerialGC -jar /app/arthas/arthas-boot.jar
            --arthas-home /app/arthas --target-ip 127.0.0.1 --http-port 8563
            --telnet-port 3658 --attach-only {args.pid}""".replace("\n", " "), timeout=30)
        require(rc == 0, "offline attachment failed")
        attached = True
        conn.java_pid = args.pid
        for _ in range(4):
            if agent.http_owner_pid() == args.pid:
                break
            time.sleep(0.5)
        require(conn._jvm_identity() == signature, "listener ownership mismatch")
        conn._bound_jvm = signature
        require(conn.ensure_jvm_transport(args.uid), "cannot establish verified tunnel")
        tunnel = conn._pf_proc
        client = conn.client
        print("PASS bound JVM and tunnel", client.fetch_version(), flush=True)
        require(profiler_state(client.exec_once("profiler status")) == "idle", "sampler not idle")
        original = client.exec_once

        def tracked(command, **options):
            nonlocal started
            if command == "profiler status" and not attempts:
                check_target()
            if command.startswith("profiler start"):
                require(not abort and conn._pf_proc is tunnel and tunnel.poll() is None, "invalid transport")
                require(not attempts and command == "profiler start --event cpu", "unexpected start")
                attempts.append(time.monotonic())
                print("CPU start submitted once", flush=True)
            if command.startswith("profiler stop"):
                require(re.fullmatch(r"profiler stop --format collapsed --file /tmp/arthas-profiler-cpu-[0-9]{14}-[0-9a-f]{12}\.collapsed", command),
                        "unexpected output")
                remote.append(command.split()[-1])
                print("stop submitted after %.2fs" % (time.monotonic() - attempts[0]), flush=True)
            response = original(command, **options)
            if command.startswith("profiler start"):
                started = command_result(response).get("state") == "SUCCEEDED"
            return response

        # A repair would replace the instrumented client and bypass the single-attempt guard.
        def pinned_connect():
            require(conn.client is client and conn._pf_proc is tunnel and tunnel.poll() is None,
                    "pilot tunnel changed")
            require(conn._jvm_identity() == signature, "pilot target changed")
            return True, "verified pilot connection"

        client.exec_once = tracked
        conn.connect = pinned_connect
        check_target()
        metrics("attached")
        watcher = threading.Thread(target=monitor, daemon=True)
        watcher.start()
        with tempfile.TemporaryDirectory(prefix="pilot-") as folder:
            result = flow.run(10, "collapsed", folder, mode="profiler", event="cpu")
            done.set()
            watcher.join(15)
            print(json.dumps({"sampling_timing": flow.result.get("sampling_timing")}), flush=True)
            require(not abort and not watcher.is_alive(), "monitor aborted pilot")
            require(len(attempts) == 1 and len(remote) == 1,
                    "unexpected command count: " + str(result.get("message", ""))[:100])
            require(profiler_state(client.exec_once("profiler status")) == "idle", "sampler still active")
            require(result["status"] == "completed", "workflow failed: " + str(result.get("message"))[:120])
            path = Path(result["local_file"])
            facts = parse_collapsed_file(path, event="cpu")
            print(json.dumps(dict(bytes=path.stat().st_size, samples=facts.total_samples,
                                  stacks=facts.stack_count, unresolved=facts.unresolved_percent,
                                  methods=facts.distinct_methods,
                                  top_self_percent=[item.percent for item in facts.top_self_methods[:3]],
                                  sha256=result["source_sha256"])), flush=True)
    finally:
        done.set()
        if watcher is not None and watcher.is_alive():
            watcher.join(15)
        try:
            if attached and conn._jvm_identity() == signature:
                if started and not remote and conn.client is client:
                    status = profiler_state(conn.client.exec_once("profiler status", timeout_ms=3000))
                    if status == "running":
                        original("profiler stop", timeout_ms=5000)
                rc, _, _ = agent._exec("curl -sf --max-time 4 -H 'Content-Type: application/json' "
                                       """-d '{"action":"exec","command":"stop"}' http://127.0.0.1:8563/api""")
                print("Agent shutdown requested", rc, flush=True)
                if remote:
                    check_target()
                    require(agent._exec("rm -f -- " + remote[0])[0] == 0, "cleanup failed")
        finally:
            conn.disconnect()
        time.sleep(2)
        check_target()
        require(not listeners() and (tunnel is None or tunnel.poll() is not None), "check cleanup")
        if remote:
            require(agent._exec("test ! -e " + remote[0])[0] == 0, "artifact cleanup failed")
        print("PASS cleanup, unchanged JVM, no listeners or tunnel", flush=True)
        metrics("after")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("context", "namespace", "pod", "container", "uid"):
        parser.add_argument("--" + key, required=True)
    for key in ("pid", "start-ticks", "restarts", "max-cpu-m", "max-memory-mib"):
        parser.add_argument("--" + key, required=True, type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--confirm-cpu-10s", action="store_true")
    mode.add_argument("--verify-java-port", type=int, help="read /proc for an existing Java listener, no attach")
    main(parser.parse_args())
