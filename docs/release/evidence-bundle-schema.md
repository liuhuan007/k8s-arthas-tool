# [Phase 6.5](../specs/release-baseline.md) Evidence Bundle Schema

## 1. 目标

Evidence bundle 为一次 [Phase 6.5](../specs/release-baseline.md) 真实发布验收提供可复算、可脱敏、可反查的证据索引。权威实现为 [`tools/collect_release_evidence.py`](../../tools/collect_release_evidence.py)，schema 标识固定为：

```json
{"schema": "evidence-v1"}
```

bundle 证明测试和真实外部执行的事实，不存储凭据，不替代产品数据库或审计日志。

## 2. 目录结构

推荐结构：

```text
evidence/
  <YYYYMMDDTHHMMSSZ>/
    kubernetes/
      pod-snapshot.json
    agent/
      session.json
      analysis.json
      plan.json
      events.json
      evidence.json
      report.json
    artifacts/
      cpu-profile.collapsed
      cpu-profile-facts.json
    manifest.json
```

文件名必须是相对路径，禁止绝对路径、`..` 或逃逸 bundle root。

## 3. manifest 顶层字段

| 字段 | 类型 | 必需 | 说明 |
|---|---|---:|---|
| `schema` | string | 是 | 固定 `evidence-v1` |
| `created_at` | string | 是 | ISO 8601 UTC |
| `status` | string | 是 | `PASS`、`FAIL` 或 `BLOCKED` |
| `reason_code` | string | 是 | 稳定、无敏感信息的结果码 |
| `runtime` | string | 否 | `builtin` 或 `agentscope` |
| `identifiers` | object | 是 | session/action/run/Pod 等公开安全锚点 |
| `missing_prerequisites` | array[string] | 是 | BLOCKED 的缺失项 |
| `failed_invariants` | array[string] | 是 | FAIL 的不变量名称 |
| `files` | array[object] | 是 | 文件索引与哈希 |

`identifiers.run_ids` 必须来自 API 对外 run id，并满足 `task_logs.id == API run_id == Evidence source run ref`。不得通过直接读 DB 为 harness 补造 ID。

## 4. files 条目

每个文件条目：

```json
{
  "path": "agent/report.json",
  "sha256": "<64 lowercase hex>",
  "size": 1234,
  "source": "public-api",
  "media_type": "json",
  "redaction_status": "passed"
}
```

字段规则：

- `path`：相对 bundle root 的 POSIX 路径。
- `sha256`：文件字节的 SHA-256，小写十六进制。
- `size`：字节数。
- `source`：如 `public-api`、`kubectl`、`public-api-artifact`。
- `media_type`：`json`、`text` 或 `file`。
- `redaction_status`：当前版本固定为 `passed`；未通过不得写 manifest。

`manifest.json` 自身不放入 `files`，避免递归哈希。

## 5. 敏感信息规则

以下 key 或等价变体必须递归替换为 `[REDACTED]`：

- password
- secret
- token
- api key
- authorization
- cookie
- connection id

以下内联值不得出现：

- Bearer token
- private key block
- 登录密码或 provider credential
- kubeconfig 内容
- 原始 connection id
- 包含凭据的 raw command/stdout/stderr

JSON 先递归 redaction 再落盘。HTML、JSON、log、text、NDJSON、YAML 等文本文件在加入 bundle 前必须执行 secret scan。发现敏感材料时抛出 `SecretDetectedError` 并使发布失败。

Profiler HTML 只能保存公共 API 返回的、经过环境保证不含 secret 的 artifact。不得收集私有服务日志或工作目录中的未脱敏 HTML。

## 6. 状态语义

### PASS

仅当真实 G5 完成所有不变量、manifest 哈希可复算且 secret scan 通过时使用。退出码为 `0`。

### FAIL

外部环境已可用，但计划、run、确认幂等、Evidence、报告、热点方法或 artifact 契约失败。退出码为 `1`。

### BLOCKED

缺少真实前置条件，无法形成发布证明。退出码为 `2`。BLOCKED bundle 应保留 reason code 和缺失项，但不得包含伪造 run/Evidence。

## 7. 完整性复核

权威复核函数：

```python
from pathlib import Path
from tools.collect_release_evidence import verify_manifest

assert verify_manifest(Path("evidence/<timestamp>/manifest.json"))
```

审计步骤：

1. 解析 manifest schema 与 status。
2. 逐项确认文件存在且位于 bundle root 内。
3. 重新计算 SHA-256 并与 manifest 比较。
4. 复核 secret scan。
5. 对齐 session、action、run、Evidence 和 report source refs。
6. 对 PASS bundle 打开 Profiler HTML，并确认热点方法证据存在。

任何文件缺失、哈希 mismatch、敏感信息或 ID 链不一致都使 bundle 无效。

## 8. 保存与访问

- CI artifact 使用受保护的 release workflow 上传。
- 保存周期由发布/审计策略决定；删除前必须确认有其他合规归档。
- bundle 访问权限至少等同发布日志权限，Profiler artifact 不应公开匿名访问。
- 不将运行生成的 bundle、数据库、日志或私有 artifact 提交到 Git。
