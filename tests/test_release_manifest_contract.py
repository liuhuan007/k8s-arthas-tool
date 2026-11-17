from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "deploy" / "k8s" / "phase65-single-instance.yaml"
CPU_WORKLOAD_MANIFEST = ROOT / "e2e" / "release" / "cpu-hotspot" / "deployment.yaml"
CPU_WORKLOAD_DOCKERFILE = ROOT / "e2e" / "release" / "cpu-hotspot" / "Dockerfile"
CPU_WORKLOAD_SOURCE = ROOT / "e2e" / "release" / "cpu-hotspot" / "HotCpuApplication.java"


def _documents():
    return [document for document in yaml.safe_load_all(MANIFEST.read_text("utf-8")) if document]


def test_phase65_manifest_is_single_instance_recreate_only():
    documents = _documents()
    deployments = [item for item in documents if item.get("kind") == "Deployment"]
    assert len(deployments) == 1
    deployment = deployments[0]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    assert not [item for item in documents if item.get("kind") == "HorizontalPodAutoscaler"]


def test_phase65_manifest_persists_database_and_profiler_output_and_has_probes():
    deployment = next(item for item in _documents() if item.get("kind") == "Deployment")
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    container = containers[0]
    assert container["name"] == "application"
    assert container["readinessProbe"]["httpGet"]["path"] == "/api/health"
    assert container["livenessProbe"]["httpGet"]["path"] == "/api/health"
    assert {item["mountPath"] for item in container["volumeMounts"]} == {"/app/data"}
    env = {item["name"]: item for item in container["env"]}
    assert env["DB_FILE"]["value"] == "/app/data/db/arthas.db"
    assert env["OUTPUT_DIR"]["value"] == "/app/data/profiler"
    assert env["AGENT_ROLE_RUNTIME"]["value"] == "builtin"
    assert "secretKeyRef" in env["SECRET_KEY"]["valueFrom"]
    assert "secretKeyRef" in env["ADMIN_PASSWORD"]["valueFrom"]


def test_phase65_manifest_uses_secret_references_without_placeholder_secret_values():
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
        assert reference["name"] == "k8s-arthas-phase65-secrets"
        assert reference["key"] == secret_name


def test_phase65_manifest_does_not_configure_multiple_workers():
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
    assert "com.example.phase65.HotCpuApplication" in probe_command.replace("[c]", "c")
    assert service["spec"]["selector"] == {"app": "phase65-cpu-hotspot"}
    serialized = CPU_WORKLOAD_MANIFEST.read_text(encoding="utf-8").lower()
    assert not any(marker in serialized for marker in ("secretkeyref", "password", "token="))


def test_cpu_hotspot_image_has_predictable_method_and_non_root_runtime():
    source = CPU_WORKLOAD_SOURCE.read_text(encoding="utf-8")
    dockerfile = CPU_WORKLOAD_DOCKERFILE.read_text(encoding="utf-8")
    assert "package com.example.phase65;" in source
    assert "public static long spinCpu" in source
    assert "USER" in dockerfile
    assert "HotCpuApplication" in dockerfile
