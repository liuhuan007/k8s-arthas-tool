"""Linux-only contract smoke on a private short-lived JVM and a local Arthas distribution."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, build_opener, ProxyHandler


def run(home, root, *, release=False):
    dist = root / "arthas"
    shutil.copytree(home, dist, ignore=shutil.ignore_patterns("arthas.properties", "logs", "arthas-output"))
    env = dict(PATH=os.environ["PATH"], HOME=str(root), LANG="C.UTF-8")
    with socket.socket() as s, socket.socket() as telnet:
        telnet.bind(("127.0.0.1", 0))
        telnet_port = telnet.getsockname()[1]
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    if release:
        source = Path(__file__).resolve().parents[1] / "e2e/release/cpu-hotspot/HotCpuApplication.java"
        main = "com.example.HotCpuApplication"
        method = "HotCpuApplication.spinCpu"
        duration = 30
    else:
        main = "PilotSampler"
        method = "PilotSampler.hot"
        duration = 2
        source = root / "PilotSampler.java"
        source.write_text("""
            public class PilotSampler {
                static volatile long total;
                static void hot() { for (int i = 0; i < 500000; i++) total += i; }
                public static void main(String[] args) throws Exception {
                    long end = System.nanoTime() + 65000000000L;
                    while (System.nanoTime() < end) { hot(); Thread.sleep(2); }
                }
            }
        """)
    subprocess.run(["javac", "-d", str(root), str(source)], check=True, cwd=root, env=env, timeout=15)
    java = ["java", "-Duser.home=" + str(root), "-XX:ActiveProcessorCount=1", "-Xmx128m"]
    target = subprocess.Popen(java + ["-cp", str(root), main], cwd=root, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.7)
        assert target.poll() is None
        command = java + [
            "-jar", str(dist / "arthas-boot.jar"), "--arthas-home", str(dist),
            "--target-ip", "127.0.0.1", "--http-port", str(port), "--telnet-port", str(telnet_port),
            "--attach-only", str(target.pid),
        ]
        boot = subprocess.run(command, cwd=root, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=25)
        if boot.returncode:
            raise RuntimeError(boot.stdout.decode(errors="replace")[-600:])
        client = build_opener(ProxyHandler({}))

        def execute(command):
            assert target.poll() is None
            request = Request("http://127.0.0.1:%d/api" % port,
                              data=json.dumps(dict(action="exec", command=command, execTimeout="8000")).encode(),
                              headers={"Content-Type": "application/json"})
            with client.open(request, timeout=12) as response:
                data = response.read().decode()
            envelope = json.loads(data)
            body = envelope.get("body", {})
            assert envelope.get("state") == "SUCCEEDED" and not body.get("timeExpired")
            assert all(row.get("statusCode", 0) == 0 for row in body.get("results", []))
            if command == "profiler status":
                print(json.dumps({"state": envelope["state"], "body": body}), flush=True)

        time.sleep(1)
        execute("profiler status")
        execute("profiler start --event cpu")
        time.sleep(duration)
        execute("profiler status")
        path = root / "cpu.collapsed"
        execute("profiler stop --format collapsed --file " + str(path))
        execute("profiler status")
        assert path.is_file() and path.stat().st_size > 0, "no collapsed artifact"
        lines = path.read_text(errors="replace").splitlines()
        assert any(method in line for line in lines), "missing fixture samples"
        print(json.dumps({"collapsed": path.read_text(), "bytes": path.stat().st_size,
                          "duration": duration, "method": method}))
    finally:
        target.terminate()
        try:
            target.wait(timeout=5)
        except subprocess.TimeoutExpired:
            target.kill()
            target.wait()


def verify(capture):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backend.core.profiler import profiler_state
    from services.evidence_parsers.cpu_profile import parse_collapsed_stacks

    rows = [json.loads(line) for line in capture.read_text(encoding="utf-8-sig").splitlines()]
    states = [profiler_state(row) for row in rows[:-1]]
    assert states == ["idle", "running", "idle"], states
    facts = parse_collapsed_stacks(rows[-1]["collapsed"], event="cpu")
    if rows[-1].get("duration") == 30:
        from tools.run_cpu_release_e2e import HarnessConfig, _hot_method_in_facts
        assert _hot_method_in_facts(facts.to_dict(), HarnessConfig().expected_hot_method_regex)
    else:
        assert facts.total_samples > 0 and any("PilotSampler" in item.method for item in facts.top_total_methods)
    print(json.dumps({"states": states, "bytes": rows[-1]["bytes"], "samples": facts.total_samples,
                      "stack_count": facts.stack_count, "hot": facts.top_self_methods[0].method}))


if __name__ == "__main__":
    if sys.argv[1] == "--verify":
        verify(Path(sys.argv[2]))
        sys.exit(0)
    with tempfile.TemporaryDirectory(prefix="arthas-pilot-") as directory:
        run(Path(sys.argv[1]).resolve(), Path(directory), release="--release-workload" in sys.argv)
