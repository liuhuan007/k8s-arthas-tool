# [Phase 6.5](../specs/release-baseline.md) 真实 CPU E2E 运行手册

## 1. 目的与证据等级

本手册用于执行 [Phase 6.5](../specs/release-baseline.md) 的真实 G5：外部 Kubernetes 上运行可预测 Java CPU 热点，通过已部署平台的公共 HTTP API 完成 session、analyze、固定五步 plan、四个低风险 run、Profiler 确认、Evidence、报告和 collapsed 产物验证。

[`tests/test_cpu_release_e2e_contract.py`](../../tests/test_cpu_release_e2e_contract.py) 使用 fake transport，只验证 harness 状态机、退出码、脱敏和 manifest 校验，不能作为 G5 PASS 证据。进程内 Task Center integration 也不能冒充外部 Kubernetes/Arthas 验收。

## 2. 退出码

- `PASS`：退出码 `0`；所有真实前置和不变量均通过。
- `FAIL`：退出码 `1`；外部环境可访问，但产品行为或证据违反契约。
- `BLOCKED`：退出码 `2`；缺少 Kubernetes、唯一 Ready Java Pod、Java 进程、平台 readiness、凭据、Arthas/Task Center runner、Profiler 能力或 artifact 下载条件。

Protected release workflow 对 `1` 和 `2` 都必须失败。只有 manifest 中 `status=PASS` 才能发布。

## 3. 必需环境变量

从 protected environment 注入：

- `E2E_BASE_URL`
- `E2E_USERNAME`
- `E2E_PASSWORD`
- `E2E_KUBE_CONTEXT`：仅用于 `kubectl --context` 选择集群访问上下文
- `E2E_CLUSTER_NAME`：平台内部稳定 service scope 的集群名，不能用 kube context 代替
- `E2E_NAMESPACE`
- `E2E_SERVICE_NAME`
- `E2E_CONTAINER_NAME`
- `CPU_E2E_WORKLOAD_IMAGE` 必须与 Pod 规格里的镜像引用完全一致。发布流水线从同名受保护环境变量读取，建议使用不可变摘要。
- `E2E_EXPECTED_HOT_METHOD_REGEX`，默认 `com\.example\.HotCpuApplication\.spinCpu`
- `E2E_EVIDENCE_DIR`
- `E2E_RUNTIME`，正式发布验收先使用 `builtin`
- 可选 `E2E_TIMEOUT_SECONDS`

不得把密码、token、kubeconfig 或私有 registry credential 写入 [`e2e/release/cpu-high.env.example`](../../e2e/release/cpu-high.env.example) 或 evidence bundle。

## 4. 构建与部署热点 workload

源码和清单：

- [`e2e/release/cpu-hotspot/HotCpuApplication.java`](../../e2e/release/cpu-hotspot/HotCpuApplication.java)
- `e2e/release/cpu-hotspot/Dockerfile`
- [`e2e/release/cpu-hotspot/deployment.yaml`](../../e2e/release/cpu-hotspot/deployment.yaml)

构建并推送：

```bash
# 构建上下文必须是仓库根：镜像要 COPY 仓库内 vendored 的 tools/arthas/arthas-boot.jar
docker build -t "$CPU_E2E_WORKLOAD_IMAGE" -f e2e/release/cpu-hotspot/Dockerfile .
docker push "$CPU_E2E_WORKLOAD_IMAGE"
```

渲染镜像变量并部署到目标 namespace。示例：

```bash
python -c "import os,pathlib; p=pathlib.Path('e2e/release/cpu-hotspot/deployment.yaml'); print(p.read_text().replace('${CPU_E2E_WORKLOAD_IMAGE}', os.environ['CPU_E2E_WORKLOAD_IMAGE']))" \
  | kubectl --context "$E2E_KUBE_CONTEXT" -n "$E2E_NAMESPACE" apply -f -
kubectl --context "$E2E_KUBE_CONTEXT" -n "$E2E_NAMESPACE" rollout status deployment/cpu-hotspot
```

workload 固定单副本、`Recreate`、非 root、只读根文件系统。发布前确认 service label 与 `E2E_SERVICE_NAME` 一致，并且恰好一个 Pod 为 Ready。

三个容易踩的耦合（都由 [`tests/test_release_manifest_contract.py`](../../tests/test_release_manifest_contract.py) 守住）：

- **ENTRYPOINT 必须用 `-cp <jar> <主类>` 启动，不能用 `-jar`**：readiness 探针 grep 的是主类名，而 `java -jar` 不会把主类写进 argv，Pod 会永远 NotReady，harness 停在 `ready_java_pod_not_unique`。
- **镜像必须自带 `/app/arthas/arthas-boot.jar`**：只读根文件系统下平台无法在运行时投递 Arthas，缺了就 attach 失败。构建时从仓库内 `tools/arthas/arthas-boot.jar` COPY 进去，因此构建上下文必须是仓库根。
- **`/tmp` 必须是 emptyDir 且 `HOME=/tmp`**：Arthas attach 日志、JVM hsperfdata 与 profiler 产物（`/tmp/arthas-profiler-*`）全写在 `/tmp`，只读根下不给挂载点就会失败。

就绪探针使用镜像内的 `procps`。验收脚本读取容器内 `/proc`，依赖 `sh`、`awk` 和 `tr`。它只接受唯一 Java 进程，且要求启动参数使用镜像规定的 `-cp /app/cpu-hotspot.jar com.example.HotCpuApplication`。原始命令行不会离开容器。

### 4.1 只读核对目标

设置[第 3 节](#3-必需环境变量)的集群上下文、平台集群名、命名空间、服务名、容器名和预期镜像。仅检查目标时无需平台账号密码。命令使用 kubectl 查询 Pod 并在指定容器内只读核对 JVM，不调用平台、挂载 Agent 或启动采样。

```bash
python tools/run_cpu_release_e2e.py --check-target
```

`TARGET_READY` 只代表本次目标检查成功，退出码为 0，不写发布清单。核对返回的 Pod UID、容器 ID、PID 和启动时钟。检查通过后仍需按第 5、6 节验证平台并单独确认主动采样范围。

| 拒绝原因 | 排查动作 |
|---|---|
| `prerequisites_missing` | 按返回的缺项补齐配置，必须显式指定 Kubernetes 上下文。检查热点表达式语法，禁止匹配空字符串。 |
| `ready_java_pod_not_unique` | 核对标签、命名空间、容器和 Ready 副本数。 |
| `workload_image_mismatch` | 核对实际部署的镜像和发布环境配置。此时不会执行容器内探测。 |
| `probe_tool_missing`、`java_identity_unreadable` | 检查工具可用性与进程文件读取权限。 |
| `java_process_missing`、`java_process_not_unique` | 检查是否选错容器或存在额外 JVM。 |
| `hotspot_class_mismatch` | 核对热点工作负载入口，禁止将普通业务 JVM 代作验收目标。 |
| `java_identity_changed`、`java_process_unavailable` | 核对进程重启、kubectl exec 权限和超时情况。 |

## 5. Arthas 与平台前置

在运行 harness 前验证：

1. 平台 `/api/health` 返回 READY。
2. 平台部署为单实例。
3. 目标 Java Pod 唯一 Ready，容器内存在 Java 进程。
4. 平台用户有权访问目标 scope。
5. MCP/能力注册包含并允许：
   - `jvm_dashboard`
   - `thread_top`
   - `thread_stack`
   - `jvm_info`
   - `profiler_cpu`
6. Task Center 能真实执行 Arthas 命令。
7. Profiler 能生成可通过公共 API 下载的 collapsed 产物与解析事实 sidecar。

缺少任一项时，不得注入 mock runner；harness 应生成 `BLOCKED` manifest 并退出 `2`。

## 6. 执行

```bash
python tools/check_python_runtime.py
make e2e-cpu-real
```

harness 只允许：

- 使用 `kubectl` 检查目标快照；
- 使用公共 HTTP API 登录和操作 Agent session；
- 通过公共 artifact endpoint 下载 collapsed 产物。

不得导入产品数据库层、直接查询 `task_logs`、monkeypatch 执行器或替换 fake transport。

## 7. 固定验收不变量

固定计划顺序：

```text
jvm_dashboard -> thread_top -> thread_stack -> jvm_info -> profiler_cpu
```

必须满足：

- 前四步低风险自动执行并各自产生真实 run。
- Profiler 为中风险，固定 `duration=30`、`event=cpu`，停在 `needs_confirmation`。
- 确认请求 body 为空对象；服务端重读 persisted action。
- 重复确认返回同一 Profiler `run_id`，不创建第二个 run。
- `task_logs.id == API run_id == Evidence.run_id/source run ref`。
- Profiler 产生非空、可解析的 collapsed 产物；harness 从确认响应取得 `profiler_task_id`，并通过公共 `/api/profile/<profiler_task_id>/download` 下载，禁止把 Evidence 内部 `data/profiler/...` 路径当作 URL。harness 用 `services/evidence_parsers` 解析该产物，并要求 top self 方法命中 `E2E_EXPECTED_HOT_METHOD_REGEX`，解析事实以 `artifacts/cpu-profile-facts.json` 入 bundle。
- 确认前核对计划中的集群、命名空间、Pod、容器。确认前与采样后重查唯一 Ready 实例，要求 Pod UID、容器 ID、Java PID 和进程启动时钟均与预检相同。采样证据的目标也要与预检一致。平台返回 UID 时同时核对。三次外部观察只能证明检查时刻的身份，采样命令仍需由平台在提交时核对目标。
- 同一次运行必须有唯一的 collapsed 主文件引用。对照引用中的运行目录、字节数和 SHA-256，再由下载内容重算样本数、栈数、首位自身采样热点、占比和未解析比例，逐项核对 Evidence。出现 profiler_artifact_mismatch 或 profiler_facts_mismatch 时先保留文件和任务记录，停止报告与案例候选生成。
- 单次 CPU 采样至少 100 个样本，首位方法的自身采样占比至少 20%，且首位方法须匹配预期表达式。仅在后续排名或调用栈中出现不通过。该阈值用于本试点筛选证据，不能单独证明根因。
- 报告的 `evidence_run_ids` 须覆盖前四步及本次采样，缺项返回 `report_run_binding_invalid`。根因列表中须有已获支持的 `business_thread_hotspot` 或 `hypothesis-cpu`，置信度为 1 至 100 的整数，无反证，`evidence_ids` 与 `supporting_evidence_ids` 一致且仅引用本次证据，包含本次 CPU 采样。否则返回 `report_hotspot_unsupported`。两种失败均在请求案例候选前停止。
- 每条报告事实的引用必须存在于本次五个运行的证据中。热点方法必须出现在直接引用 CPU 采样证据的事实正文中。支持 JVM 斜杠和点号两种类名写法。仅元数据或其他任务出现方法名时验收失败。
- 报告响应必须从 `report.report_json` 解包，并分离 `facts`、`inferences`、`unresolved_items`；每个 fact 有 Evidence source。报告投影与 `report_json` 的 `generation_mode` 都必须是 `model_gateway`，且两层 `version` 都必须为 `1`；确定性兜底报告、非首版报告、无 Evidence 来源的 fact，以及未在 facts 中命中固定热点方法的报告均判定为 `FAIL`。
- stable service scope 下，harness 调用 `/memory-candidates` 两次验证候选始终为 `pending_review`、同一 candidate ID 且第二次不重复追加；不得自动 confirmed。
- 公共输出和 bundle 不含 password、secret、token、authorization、cookie 或 connection id。

## 8. Evidence bundle

默认写入：

```text
$E2E_EVIDENCE_DIR/<UTC timestamp>/
```

至少包括：

- Kubernetes 目标快照，仅保留集群名、命名空间、Pod 名与 UID、容器名与 ID
- session / analysis / plan
- events / Evidence / report
- Profiler collapsed 产物与解析事实 sidecar
- `manifest.json`

复核哈希：

```bash
python -c "from pathlib import Path; from tools.collect_release_evidence import verify_manifest; p=sorted(Path('$E2E_EVIDENCE_DIR').glob('*/manifest.json'))[-1]; assert verify_manifest(p); print(p)"
```

字段与保存规则见 [`evidence-bundle-schema.md`](evidence-bundle-schema.md)。

## 9. BLOCKED 排查

常见 reason code：

- `prerequisites_missing`
- `platform_unreachable`
- `platform_not_ready`
- `kubernetes_unavailable`
- `ready_java_pod_not_unique`
- `java_process_unavailable`

`BLOCKED` 表示没有足够真实证据，不是产品 PASS。补齐外部条件后重新运行，不得手工编辑 manifest 的状态。
