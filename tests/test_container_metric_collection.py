"""Run the actual fixed collector shell against temporary proc/cgroup trees.

No kubeconfig, Kubernetes call, real /proc, real cgroup or host disks are read.
The runner rewrites fixed paths to fixtures; df is a fixture executable.
"""
import os
import shutil
import subprocess

import pytest

from backend.pod_monitor import collect_container_metrics

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("sh"), reason="requires POSIX sh")


class ShellFixtureRunner:
    def __init__(self, root):
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.write("proc/self/mountinfo", "36 35 0:40 / / rw,relatime - overlay overlay rw\n")
        self.write("proc/net/dev", "Inter-| Receive | Transmit\n face | bytes | bytes\n")
        self.write("sys/fs/cgroup/memory.current", "0\n")
        self.write("sys/fs/cgroup/memory.max", "max\n")
        self.set_df()
        self.calls = []

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def set_df(self, root_present=True):
        # With no root row, another mount must not impersonate "/".
        script = """#!/bin/sh
echo 'Filesystem Size Used Avail Capacity Mounted on'
if [ "${2:-}" = '/' ]; then
  %s
else
  echo 'other 10G 9G 1G 90%% /data'
  %s
fi
""" % (
            "echo 'overlay 20G 2G 18G 10% /'" if root_present else "exit 1",
            "echo 'overlay 20G 2G 18G 10% /'" if root_present else ":",
        )
        self.write("bin/df", script).chmod(0o755)

    def process(self, pid, name, *, ticks=None, threads="1"):
        self.write(f"proc/{pid}/status", f"Name:\t{name}\nState:\tS (sleeping)\nPPid:\t1\nThreads:\t{threads}\n")
        self.write(f"proc/{pid}/cmdline", "java\0-app\0")
        if ticks is not None:
            # fields 4..13, then utime/stime (14, 15); comm may contain spaces or ')'.
            fields = ["1"] * 10 + [str(ticks[0]), str(ticks[1])] + ["0"] * 10
            self.write(f"proc/{pid}/stat", f"{pid} ({name}) S " + " ".join(fields) + "\n")

    def exec_pod(self, ns, pod, container, cmd_str, timeout=10):
        self.calls.append((ns, pod, container))
        cmd = cmd_str.replace("/sys/fs/cgroup", str(self.root / "sys/fs/cgroup"))
        cmd = cmd.replace("/proc/", str(self.root / "proc") + "/")
        result = subprocess.run(["sh", "-c", cmd], text=True, capture_output=True, timeout=timeout,
                                env={"PATH": str(self.bin) + ":" + os.defpath, "LC_ALL": "C"})
        return result.returncode, result.stdout, result.stderr


@pytest.fixture
def runner(tmp_path):
    fixture = ShellFixtureRunner(tmp_path)
    fixture.process(1, "java", ticks=(0, 0))
    return fixture


def collect(runner):
    return collect_container_metrics(runner, "ns", "pod", "app")


@pytest.mark.parametrize("path, content, expected", [
    ("cpu/cpu.stat", "nr_periods 50\nnr_throttled 2\nthrottled_time 1250000000\n", 1250000000),
    ("cpu,cpuacct/cpu.stat", "nr_periods 50\nnr_throttled 2\nthrottled_time 1250000000\n", 1250000000),
    ("cpu.stat", "usage_usec 7000000\nuser_usec 6000000\nsystem_usec 1000000\nnr_periods 50\nnr_throttled 2\nthrottled_usec 1250000\nnr_bursts 0\n", 1250000000),
])
def test_v1_v2_throttling_has_one_nanosecond_contract(runner, path, content, expected):
    runner.write("sys/fs/cgroup/" + path, content)
    data = collect(runner)
    assert data["cpu_nr_periods"] == 50 and data["cpu_nr_throttled"] == 2
    assert data["cpu_throttled_time"] == expected


@pytest.mark.parametrize("field,status", [("throttled_usec", "0"), ("throttled_time", "0"),
                                          ("throttled_usec", "-1"), ("throttled_time", "-1")])
def test_zero_counter_distinct_from_invalid_negative(runner, field, status):
    runner.write("sys/fs/cgroup/cpu.stat", f"nr_periods 0\nnr_throttled 0\n{field} {status}\n")
    data = collect(runner)
    assert data["cpu_nr_throttled"] == 0
    if status == "0":
        assert data["cpu_throttled_time"] == 0
    else:
        assert "cpu_throttled_time" not in data


@pytest.mark.parametrize("fd_count", [None, 0, 3])
def test_fd_failure_is_not_zero(runner, fd_count):
    if fd_count is not None:
        folder = runner.root / "proc/1/fd"
        folder.mkdir()
        for i in range(fd_count):
            (folder / str(i)).touch()
    data = collect(runner)
    if fd_count is None:
        assert "open_fds" not in data
    else:
        assert data["open_fds"] == fd_count


def test_stat_comm_spaces_parentheses_and_disappeared_file(runner):
    runner.process(10, "pool worker ) x", ticks=(150, 25))
    runner.process(11, "gone")
    data = collect(runner)
    by_pid = {item["pid"]: item for item in data["processes"]}
    assert by_pid["10"]["cpu_ticks"] == 175
    assert by_pid["1"]["cpu_ticks"] == 0
    assert by_pid["11"]["cpu_ticks"] is None
    assert [item["pid"] for item in data["processes"]] == ["10", "1", "11"]


def test_partial_stat_is_unknown_not_zero(runner):
    runner.process(10, "java", ticks=(1, 2))
    runner.write("proc/10/stat", "10 (java) S 1 2")
    assert next(item for item in collect(runner)["processes"] if item["pid"] == "10")["cpu_ticks"] is None


def test_root_disk_not_substituted_with_unrelated_mount(runner):
    runner.set_df(root_present=False)
    result = collect(runner)
    assert [mount["mount"] for mount in result["disk_mounts"]] == ["/data"]
    assert "disk_use_pct" not in result


def test_root_disk_and_v2_unlimited_memory(runner):
    data = collect(runner)
    assert data["disk_use_pct"] == "10%"
    assert data["cgroup_mem_usage_bytes"] == 0
    assert data["cgroup_mem_limit_unbounded"] is True
    assert "cgroup_mem_limit_bytes" not in data


def test_conflicting_throttle_units_and_invalid_period_counts_are_not_published(runner):
    runner.write("sys/fs/cgroup/cpu.stat",
                 "nr_periods -2\nnr_throttled 0\nthrottled_time 1000\nthrottled_usec 2\n")
    data = collect(runner)
    assert "cpu_nr_periods" not in data
    assert data["cpu_nr_throttled"] == 0
    assert "cpu_throttled_time" not in data
