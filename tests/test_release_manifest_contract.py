import json
import re
from pathlib import Path

import yaml

from backend.core.arthas_agent import ARTHAS_DEFAULT_JAR


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "deploy" / "k8s" / "single-instance.yaml"
CPU_WORKLOAD_MANIFEST = ROOT / "e2e" / "release" / "cpu-hotspot" / "deployment.yaml"
CPU_WORKLOAD_DOCKERFILE = ROOT / "e2e" / "release" / "cpu-hotspot" / "Dockerfile"
CPU_WORKLOAD_SOURCE = ROOT / "e2e" / "release" / "cpu-hotspot" / "HotCpuApplication.java"


def _documents():
    return [document for document in yaml.safe_load_all(MANIFEST.read_text("utf-8")) if document]


def test_manifest_is_single_instance_recreate_only():
    documents = _documents()
    deployments = [item for item in documents if item.get("kind") == "Deployment"]
    assert len(deployments) == 1
    deployment = deployments[0]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    assert not [item for item in documents if item.get("kind") == "HorizontalPodAutoscaler"]


def test_manifest_persists_database_and_profiler_output_and_has_probes():
    deployment = next(item for item in _documents() if item.get("kind") == "Deployment")
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    container = containers[0]
    assert container["name"] == "application"
    assert container["readinessProbe"]["httpGet"]["path"] == "/api/health"
    assert container["livenessProbe"]["httpGet"]["path"] == "/api/live"
    assert {item["mountPath"] for item in container["volumeMounts"]} == {"/app/data"}
    env = {item["name"]: item for item in container["env"]}
    assert env["DB_FILE"]["value"] == "/app/data/db/arthas.db"
    assert env["OUTPUT_DIR"]["value"] == "/app/data/profiler"
    assert env["AGENT_ROLE_RUNTIME"]["value"] == "builtin"
    assert "secretKeyRef" in env["SECRET_KEY"]["valueFrom"]
    assert "secretKeyRef" in env["ADMIN_PASSWORD"]["valueFrom"]


def test_image_and_pod_keep_default_roles_available_on_empty_volume():
    docker = (ROOT / "Dockerfile").read_text("utf-8")
    assert re.search(r"^COPY .*llms\.txt .*", docker, re.M)
    assert "COPY data/config ./data/config" in docker
    rules = (ROOT / ".dockerignore").read_text("utf-8").splitlines()
    assert rules.index("**") < rules.index("!llms.txt")
    assert rules.index("data/*") < rules.index("!data/config") < rules.index("data/config/*")
    assert [rule for rule in rules if rule.startswith("!data/config/")] == [
        "!data/config/agents",
        "!data/config/agents/**",
        "!data/config/external_links.json",
        "!data/config/ldap.example.json",
    ]
    assert rules.index("data/config/*") < rules.index("!data/config/agents")
    deployment = next(item for item in _documents() if item.get("kind") == "Deployment")
    spec = deployment["spec"]["template"]["spec"]
    uid, gid = map(int, re.search(r"^USER (\d+):(\d+)$", docker, re.M).groups())
    assert uid > 0 and gid == spec["securityContext"]["fsGroup"] > 0
    init, = spec["initContainers"]
    assert init["image"] == spec["containers"][0]["image"]
    assert init["command"] == ["python", "tools/initialize_pod_config.py"]
    assert init["volumeMounts"] == [{"name": "data", "mountPath": "/volume"}]


def test_seed_pod_config_never_overwrites_or_copies_site_credentials(tmp_path):
    from tools.initialize_pod_config import initialize

    source = tmp_path / "defaults"
    target = tmp_path / "volume"
    target.mkdir()
    (source / "agents").mkdir(parents=True)
    (source / "agents" / "role.yaml").write_text("default")
    (source / "ldap.json").write_text("private")
    initialize(source, target)
    role = target / "config" / "agents" / "role.yaml"
    assert role.read_text() == "default"
    assert not (target / "config" / "ldap.json").exists()
    role.write_text("custom")
    initialize(source, target)
    assert role.read_text() == "custom"


def test_manifest_uses_secret_references_without_placeholder_secret_values():
    documents = _documents()
    assert not [item for item in documents if item.get("kind") == "Secret"]
    deployment = next(item for item in documents if item.get("kind") == "Deployment")
    env = {
        item["name"]: item
        for item in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    for secret_name in ("SECRET_KEY", "ADMIN_PASSWORD"):
        assert "value" not in env[secret_name]
        reference = env[secret_name]["valueFrom"]["secretKeyRef"]
        assert reference["name"] == "k8s-arthas-secrets"
        assert reference["key"] == secret_name


def test_manifest_does_not_configure_multiple_workers():
    content = MANIFEST.read_text("utf-8").lower()
    for forbidden in ("gunicorn", "--workers", "web_concurrency", "horizontalpodautoscaler"):
        assert forbidden not in content


def test_cpu_hotspot_workload_is_single_replica_recreate_and_secret_free():
    documents = [
        document
        for document in yaml.safe_load_all(
            CPU_WORKLOAD_MANIFEST.read_text(encoding="utf-8")
        )
        if document
    ]
    deployment = next(item for item in documents if item.get("kind") == "Deployment")
    service = next(item for item in documents if item.get("kind") == "Service")
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "${CPU_E2E_WORKLOAD_IMAGE}"
    assert container["name"] == "cpu-hotspot"
    # readiness probe 用 grep 防自匹配惯用法 '[c]om...'，归一化后再断言
    probe_command = container["readinessProbe"]["exec"]["command"][-1]
    assert "com.example.HotCpuApplication" in probe_command.replace("[c]", "c")
    assert service["spec"]["selector"] == {"app": "cpu-hotspot"}
    serialized = CPU_WORKLOAD_MANIFEST.read_text(encoding="utf-8").lower()
    assert not any(marker in serialized for marker in ("secretkeyref", "password", "token="))


def test_cpu_hotspot_image_has_predictable_method_and_non_root_runtime():
    source = CPU_WORKLOAD_SOURCE.read_text(encoding="utf-8")
    dockerfile = CPU_WORKLOAD_DOCKERFILE.read_text(encoding="utf-8")
    assert "package com.example;" in source
    assert "public static long spinCpu" in source
    assert "USER" in dockerfile
    assert "HotCpuApplication" in dockerfile


def _cpu_container():
    documents = [
        document
        for document in yaml.safe_load_all(
            CPU_WORKLOAD_MANIFEST.read_text(encoding="utf-8")
        )
        if document
    ]
    deployment = next(item for item in documents if item.get("kind") == "Deployment")
    spec = deployment["spec"]["template"]["spec"]
    return spec, spec["containers"][0]


def _entrypoint_argv() -> str:
    dockerfile = CPU_WORKLOAD_DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"^ENTRYPOINT\s+(\[.*\])\s*$", dockerfile, re.MULTILINE)
    assert match, "Dockerfile must declare an exec-form ENTRYPOINT"
    return " ".join(json.loads(match.group(1)))


def _probe_regex(container: dict) -> re.Pattern[str]:
    command = container["readinessProbe"]["exec"]["command"][-1]
    pattern = re.search(r"grep '([^']+)'", command).group(1)
    # 还原 '[c]om...' 防自匹配惯用法，得到容器内 grep 真正使用的正则
    return re.compile(re.sub(r"\[(\w)\]", r"\1", pattern))


def test_readiness_probe_matches_the_actual_container_command_line():
    """探针 grep 的是主类名；`java -jar` 不会把主类写进 argv，Pod 将永远 NotReady。"""
    _, container = _cpu_container()
    argv = _entrypoint_argv()
    assert container["securityContext"]["runAsNonRoot"] is True
    assert re.search(r"^USER [1-9][0-9]*:[1-9][0-9]*$", CPU_WORKLOAD_DOCKERFILE.read_text(), re.M)
    assert "!" + CPU_WORKLOAD_SOURCE.relative_to(ROOT).as_posix() in (
        ROOT / ".dockerignore"
    ).read_text().splitlines()
    assert _probe_regex(container).search(argv), (
        f"readiness probe cannot match ENTRYPOINT argv: {argv!r}"
    )


def test_release_probe_checks_only_the_workload_jvm(tmp_path):
    import os
    import shutil
    import subprocess
    from tools.run_cpu_release_e2e import _HOTSPOT_PROBE

    shell = Path(shutil.which("git")).parents[1] / "bin" / "sh.exe" if os.name == "nt" else "/bin/sh"
    probe = _HOTSPOT_PROBE.replace("/proc/", "./proc/")
    proc = tmp_path / "proc" / "11"
    proc.mkdir(parents=True)
    (proc / "comm").write_bytes(b"java\n")
    (proc / "stat").write_bytes(b"11 (java) S " + b"0 " * 18 + b"2906890263\n")

    def check(argv):
        (proc / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        result = subprocess.run([shell, "-c", probe], cwd=tmp_path, capture_output=True, timeout=10, check=True)
        assert not result.stderr
        return result.stdout.strip()

    argv = _entrypoint_argv().split()
    assert check(argv) == b"11 2906890263"
    assert check(["java", "-jar", "unrelated.jar", argv[-1]]) == b"hotspot_class_mismatch"
    assert check(["java", "-Dtoken=private", "-jar", "unrelated.jar"]) == b"hotspot_class_mismatch"
    other = tmp_path / "proc" / "12"
    other.mkdir()
    (other / "comm").write_bytes(b"java\n")
    assert check(argv) == b"java_process_not_unique"


def test_image_bundles_arthas_launcher_at_a_detection_path():
    """只读根文件系统下平台无法在运行时投递 arthas-boot.jar，必须烧进镜像。"""
    dockerfile = CPU_WORKLOAD_DOCKERFILE.read_text(encoding="utf-8")
    copies = re.findall(r"^COPY\s+(?:--\S+\s+)*(\S+)\s+(\S+)\s*$", dockerfile, re.MULTILINE)
    destinations = {destination for _, destination in copies}
    assert ARTHAS_DEFAULT_JAR in destinations
    source = next(source for source, destination in copies if destination == ARTHAS_DEFAULT_JAR)
    assert (ROOT / source).is_file(), f"vendored Arthas launcher is missing: {source}"


def test_probe_and_harness_can_find_ps_in_the_image():
    """探针与 harness 都 exec `ps`；显式装 procps，不依赖基础镜像是否恰好自带。"""
    dockerfile = CPU_WORKLOAD_DOCKERFILE.read_text(encoding="utf-8")
    joined = dockerfile.replace("\\\n", " ")
    run_lines = re.findall(r"^RUN\s+(.*)$", joined, re.MULTILINE)
    assert any("procps" in line for line in run_lines)


def test_read_only_root_pairs_with_a_writable_tmp_and_home():
    """Arthas attach 日志、hsperfdata 与 profiler 产物都写在 /tmp，HOME 也必须指向它。"""
    spec, container = _cpu_container()
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {item["mountPath"]: item["name"] for item in container["volumeMounts"]}
    assert "/tmp" in mounts
    volumes = {item["name"]: item for item in spec["volumes"]}
    assert volumes[mounts["/tmp"]].get("emptyDir") is not None
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    assert env.get("HOME") == "/tmp"
