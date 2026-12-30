"""供应链收尾契约：CI 必须生成 SBOM、扫描镜像、校验 k8s 清单。"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
MANIFEST = ROOT / "deploy" / "k8s" / "single-instance.yaml"


def _jobs():
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]


def _step_texts(job_name):
    steps = _jobs()[job_name]["steps"]
    return "\n".join(
        "\n".join([str(s.get("run", "")), str(s.get("uses", "")), str(s.get("with", ""))])
        for s in steps
    )


def test_builtin_image_job_generates_sbom_and_scans_it():
    text = _step_texts("docker-builtin")
    assert "anchore/sbom-action@v" in text, "SBOM must use the real anchore/sbom-action"
    assert "syft-action" not in text, "anchore/syft-action does not exist (404); it is sbom-action"
    assert "trivy" in text, "builtin image job must scan the image with trivy"
    # Must scan the image the smoke target actually builds (IMAGE + "-builtin"),
    # via an exported archive: stereoscope cannot read containerd on the runner.
    assert "k8s-arthas-tool:builtin" in text
    assert "docker save" in text
    assert "docker-archive:" in text
    assert "--input" in text


def test_trivy_fails_on_critical_findings():
    text = _step_texts("docker-builtin")
    trivy_line = next(line for line in text.splitlines() if "trivy image" in line)
    assert "--exit-code 1" in trivy_line, "trivy must fail the build, not just report"
    assert "--severity CRITICAL" in trivy_line, "at minimum CRITICAL must block"
    assert "--ignore-unfixed" in trivy_line, "only fixable findings should block"
    assert "--input" in trivy_line, "trivy must scan the archive, not resolve via the daemon"


def test_sbom_is_uploaded_as_an_artifact():
    job = _jobs()["docker-builtin"]
    uploads = [s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact")]
    assert uploads, "SBOM must be uploaded"
    assert any("sbom" in str(s.get("with", {}).get("path", "")).lower() for s in uploads)


def test_k8s_manifest_is_dry_run_in_ci():
    text = _step_texts("docker-builtin")
    assert "kubectl apply --dry-run=client" in text, "manifest must be validated with a client dry-run"
    assert "deploy/k8s/single-instance.yaml" in text


def test_manifest_passes_client_side_sanity():
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")) if d]
    kinds = [d["kind"] for d in docs]
    assert kinds == ["PersistentVolumeClaim", "Deployment", "Service"]
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "k8s-arthas-tool:latest"
    assert container["readinessProbe"]["httpGet"]["path"] == "/api/health"
    assert container["livenessProbe"]["httpGet"]["path"] == "/api/live"
