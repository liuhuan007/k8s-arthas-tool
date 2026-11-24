# HolmesGPT 集成参考（外部 Agent 接入）

对应任务书（`docs/plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md`）§2.2 的
「外部 Agent 领单分析 → 统一 Feedback 契约回传」路径。本文所有平台侧事实均已在代码中核实
（2026-11-24）；HolmesGPT 侧配置格式取自其官方文档 remote-mcp-servers。

## 结论

可行，且**平台侧零新增代码**即可完成 PoC：HolmesGPT 支持把任意 MCP Server 作为 toolset，
本平台的 `arthas-diagnosis` MCP Server（`services/mcp_server.py`，21 个工具，含 4 个为外部
Agent 设计的 `diagnosis_*` 工具）可直接被其消费。

## 平台侧现状（已核实）

| 表面 | 位置 | 内容 | 适用 |
|---|---|---|---|
| stdio MCP Server | `python services/mcp_server.py` | 21 个工具：采集类 17 个 + `diagnosis_list_sessions` / `diagnosis_get_evidence_bundle` / `diagnosis_get_scope_context` / `diagnosis_submit_analysis` | 同机/可信环境，或经 Supergateway 转 HTTP |
| REST 形 shim | `/api/mcp/v1/tools`、`/call`、`/execute` | 会话 + token 鉴权，按 token allowlist 过滤工具 | **仅当存在存活目标 Pod 时可用**：列工具前会先解析 Pod（`resolve_mcp_token_connection`），无 Pod 返回 500。取证据包/回传结论不依赖 Pod，故首选 stdio |
| token 代理 | `/mcp/<token>`、`/mcp/<token>/sse`、`/message[s]` | **仅转发 Pod 内 Arthas MCP**，需先在 Web 端连上 Pod；不是平台工具面 | HolmesGPT 直连 Pod 内 Arthas 时用 |

注意区分：`/mcp/<token>` 暴露的是 Pod 内 Arthas，不是 `diagnosis_*` 工具；
外部 Agent 要拿证据包/回传结论，走 stdio 或 REST shim。

## 接入路径

### A. stdio（推荐 PoC：同机、零代码改动）

HolmesGPT CLI 的 `~/.holmes/config.yaml`：

```yaml
mcp_servers:
  arthas_diagnosis:
    description: "K8s Arthas 诊断平台：治理化采集、结构化事实、诊断会话证据包"
    config:
      mode: stdio
      # 必须是装了 mcp>=1.0,<2 与平台依赖的解释器。裸 `python` 若已装 mcp 2.x
      # 会在启动即崩（AttributeError: ... no attribute 'list_tools'，本机实测）。
      # 例：专用 venv（python -m venv --system-site-packages 后 pip install "mcp>=1.0,<2"）。
      command: "/path/to/mcp1x-venv/bin/python"
      args: ["services/mcp_server.py"]
      env:
        DB_FILE: "/path/to/arthas.db"        # 与平台同一库（只读用途即可）
        SECRET_KEY: "{{ 与平台一致 }}"        # 模型凭据解密需要；不提供则跳过
    allowed_tools:                            # 客户端侧再收窄一次（fnmatch）
      - diagnosis_*
      - jvm_*
      - thread_*
      - profiler_cpu
    health_check_tool: diagnosis_list_sessions  # 只读、无必填参数，启动即验活
    llm_instructions: >
      用 diagnosis_list_sessions 发现待分析会话；用 diagnosis_get_evidence_bundle
      拉取脱敏证据包（*_facts）做根因分析；结论必须经 diagnosis_submit_analysis
      回传，且 supporting_evidence_ids 只能引用证据包中真实存在的 evidence_id。
      不要绕过证据包直接对生产 Pod 发起采样。
```

运行前提：该环境装的是 **`mcp>=1.0,<2`**（`requirements.txt` 已钉住——`create_mcp_server`
用的是 1.x 的 `Server` 装饰器 API，2.x 移除了该 API，启动即崩；移植 2.x 属框架大版本决策），
且 `DB_FILE` 指向合规数据库（平台对漂移库 fail-closed，见 P0-02）。stdio 面已在本机用
MCP 官方客户端完成端到端握手验证（2026-11-24）：`initialize` → `tools/list`（21 工具）→
实调 `diagnosis_list_sessions` 返回合法 JSON。

### B. K8s/服务端：Supergateway 包装 或 平台原生 HTTP 端点

- HolmesGPT 官方对 stdio 在 K8s 的方案是 [Supergateway](https://github.com/supercorp-ai/supergateway)：
  独立 Pod 把 stdio 转成 `streamable-http`，Holmes 用 `mode: streamable-http` + `url` 连接。
- 平台目前**没有**原生 streamable-http 工具端点（`/mcp/<token>` 只是 Arthas 转发）——
  若要免 Supergateway，需要新增，属任务书 Milestone 2.5 的范围。

## 回传闭环（Feedback 契约）

`diagnosis_submit_analysis` 字段与平台校验（`services/agent_harness/evidence_hub.py`）：
`session_id` + `agent_name`（外部 Agent 标识）+ `summary` / `root_cause` /
`hypotheses` / `inferences` / `recommendations` + `supporting_evidence_ids`
（平台按会话内真实 Evidence 校验：命中的进 `verified_evidence_ids`，**伪造/过期的
进 `unverified_evidence_ids` 隔离，不会混入已验证集**）+ `suggested_actions`
（每项必须是 `{execution_source, source_id, params, reason}`，仅声明受治理能力；
`params` 含 command/sql 等危险键会被整条丢弃；落库时强制
`requires_human_confirmation=true`，人工确认后才执行）。

等价 REST：`POST /api/agent/sessions/<session_id>/feedback`（`api/agent.py`，登录态）。

**闭环已实测（2026-11-24，stdio + fixture 会话）**：`diagnosis_get_evidence_bundle`
拉回含 `ev-real-1` 的证据包；随后以 `["ev-real-1","ev-fabricated-2"]` 回传 →
`verified=["ev-real-1"]`、`unverified=["ev-fabricated-2"]`、合法 suggested_action
保留 1 条；未知会话则返回结构化 `{"ok": false, "error": "session not found..."}`，
不崩溃。即「外部 Agent 无法把伪造证据洗入已验证集」这条治理属性经真实调用成立。

## 治理边界（接入前必读）

1. **stdio 面不带 token 白名单**——它暴露全部 21 个工具，只适合可信同机/内网；
   要服务端白名单治理，走 token 面或等 Milestone 2.5 的 resources 端点。
2. HolmesGPT 自带的 `kubernetes` 等 toolset 会绕过平台治理链直连集群，
   建议只启用本平台 toolset，把取数约束在平台已治理的证据内。
3. HolmesGPT 用自己的 LLM 配置，不走平台 model gateway；结论一律按
   `external_mcp` 来源入库，不混入内置角色输出（P0-09 分层）。
4. 集群/服务名含中文时平台侧 scope 匹配依赖 437dab6 的修复（UTF-8 字节比较），
   升级到该提交之后的版本再接入；计划阶段的 memory 目录段校验同样依赖 5504ae5。
5. REST shim 无存活 Pod 时 `/api/mcp/v1/tools` 返回未处理 500（应为结构化 4xx/503）；
   该路径在 mcp_proxy 活跃开发区，此处仅记录，不修。

## 未就绪项

- 触发方向（平台 → HolmesGPT 自动领单）：任务书 T2.6 的 webhook / SSE 尚未实现，
  目前只能 `holmes ask` 手动触发，或由外部告警源（AlertManager 等）触发。
- HolmesGPT 侧版本需支持 `mcp_servers` 新格式（url 在 config 段内）与 `allowed_tools`。
