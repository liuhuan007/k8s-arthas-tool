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
    build = next(line for line in text.splitlines() if "make docker-smoke-builtin IMAGE=" in line)
    image = build.split("IMAGE=", 1)[1].split()[0] + "-builtin"
    archive = "/tmp/k8s-arthas-tool-builtin.tar"
    assert f"docker save {image} -o {archive}" in text
    assert f"docker-archive:{archive}" in text
    assert f"--input {archive}" in text


def test_trivy_fails_on_critical_findings():
    text = _step_texts("docker-builtin")
    trivy_line = next(line for line in text.splitlines() if "trivy image" in line)
    assert "--exit-code 42" in trivy_line, "trivy must fail the build, not just report"
    assert "--severity CRITICAL" in trivy_line, "at minimum CRITICAL must block"
    assert "--ignore-unfixed" in trivy_line, "only fixable findings should block"
    assert "--input" in trivy_line, "trivy must scan the archive, not resolve via the daemon"


def test_trivy_is_pinned_and_installed_before_scan():
    steps = _jobs()["docker-builtin"]["steps"]
    install_index = next(i for i, step in enumerate(steps)
                         if step.get("name") == "Install pinned Trivy")
    scan_index = next(i for i, step in enumerate(steps)
                      if "trivy image" in step.get("run", ""))
    assert install_index < scan_index
    install = steps[install_index]["run"]
    assert "/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz" in install
    assert "c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6" in install
    assert "sha256sum --check --strict" in install
    assert install.index("sha256sum --check --strict") < install.index("tar -xzf")
    assert "GITHUB_PATH" in install


def test_trivy_scan_distinguishes_findings_from_execution_errors():
    text = _step_texts("docker-builtin")
    assert "trivy --version" in text
    assert "|| scan_status=$?" in text
    assert 'case "$scan_status" in' in text
    assert "exit 42" in text
    assert 'exit "$scan_status"' in text
    assert "test -s trivy-report.json" in text
    assert "Trivy scan failed to execute successfully" in text


def test_sbom_is_uploaded_as_an_artifact():
    job = _jobs()["docker-builtin"]
    uploads = [s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact")]
    assert uploads, "SBOM must be uploaded"
    assert any("sbom" in str(s.get("with", {}).get("path", "")).lower() for s in uploads)


def test_k8s_manifest_is_validated_without_a_cluster_in_ci():
    jobs = _jobs()
    job = jobs["k8s-manifest"]
    # Scanner/build failures must never prevent the independent schema gate.
    assert not job.get("needs")
    assert not job.get("if")
    assert not job.get("continue-on-error")
    steps = job["steps"]
    assert not any(step.get("if") or step.get("continue-on-error") for step in steps)
    assert not any("kubeconform" in step.get("run", "") for step in jobs["docker-builtin"]["steps"])
    install_index = next(i for i, step in enumerate(steps)
                         if step.get("name") == "Install pinned Kubeconform")
    check_index = next(i for i, step in enumerate(steps)
                       if "kubeconform -strict" in step.get("run", ""))
    assert install_index < check_index
    install = steps[install_index]["run"]
    assert "/releases/download/v0.8.0/kubeconform-linux-amd64.tar.gz" in install
    assert "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883" in install
    assert "sha256sum --check --strict" in install
    assert install.index("sha256sum --check --strict") < install.index("tar -xzf")
    check = steps[check_index]["run"]
    assert "-kubernetes-version 1.36.3" in check
    assert "d1c4696e4196b30341bd6831f1eaead0585ce936" in check
    assert "-ignore-missing-schemas" not in check
    assert "deploy/k8s/single-instance.yaml" in check


def test_manifest_passes_client_side_sanity():
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")) if d]
    kinds = [d["kind"] for d in docs]
    assert kinds == ["PersistentVolumeClaim", "Deployment", "Service"]
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "k8s-arthas-tool:latest"
    assert container["readinessProbe"]["httpGet"]["path"] == "/api/health"
    assert container["livenessProbe"]["httpGet"]["path"] == "/api/live"
