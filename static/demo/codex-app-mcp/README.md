# Codex App MCP 演示

Codex 里可用的形态是 **插件内置 MCP Server + MCP Apps UI**：插件通过 `mcp.json` 拉起一个
本地 stdio MCP Server，工具再用 `_meta.ui.resourceUri` 绑定一个可交互的 HTML 界面。
它不是另一个叫 "App MCP" 的独立协议，而是 MCP + MCP Apps 扩展在 Codex 插件里的组合用法。

本 demo 无 npm 依赖、无 CDN，Node 18+ 即可运行。

## 目录结构

```text
codex-app-mcp/
├── .agents/plugins/marketplace.json        # 本地 marketplace 清单
├── plugins/codex-diagnosis-app/
│   ├── plugin.json                         # 插件元数据
│   ├── mcp.json                            # stdio MCP Server 声明
│   ├── server.mjs                          # MCP Server（JSON-RPC 2.0 over stdio）
│   ├── data/incidents.json                 # 演示数据（4 条 K8s 诊断事件）
│   └── ui/incident-board.html              # MCP Apps UI（单文件，原生 JS）
├── index.html                              # Mock Host 演示页（实时桥接日志）
├── verify.mjs                              # 40 项协议/清单自检
└── README.md
```

## 工具清单

| 工具 | 类型 | 说明 |
| --- | --- | --- |
| `list_incidents` | read | 按 severity / status 过滤，返回摘要与统计 |
| `search_incidents` | read | 标题、服务、Pod、影响面、假设的自由文本检索 |
| `get_incident` | read | 单事件详情：信号、假设、建议、检查项、时间线 |
| `toggle_checklist_item` | write | 翻转检查项，返回更新后的事件快照 |
| `render_incident_board` | render | 唯一绑定 UI 的工具，返回完整事件板数据 |

设计上采用 **data tool / render tool 分离**：只有渲染工具挂
`_meta.ui.resourceUri = ui://codex-diagnosis/incident-board.html`，其余工具即使所在宿主
不支持 UI，也能返回完整的 `content` + `structuredContent` 供模型直接消费。

## UI 桥接流程

```text
① Host → App   ui/initialize                      握手，返回 hostInfo / hostContext
② App  → Host  ui/notifications/initialized        确认就绪
③ Host → App   ui/notifications/tool-result        推送 render_incident_board 数据
④ App  → Host  tools/call { get_incident }         点列表项拉详情
⑤ App  → Host  tools/call { toggle_checklist_item } 勾选检查项，服务端状态回写
⑥ App  → Host  tools/call { render_incident_board } REFRESH
⑦ App  → Host  ui/message                           ASK CODEX，把后续问题送回对话
```

UI 资源 MIME 必须是 `text/html;profile=mcp-app`。页面在 iframe 中若 1.6s 内收不到
`ui/initialize` 响应，会自动降级为本地预览（`fetch("../data/incidents.json")`），
因此同一份 HTML 既能跑在 Codex 宿主里，也能直接双击/独立标签页打开。

## 本地预览

项目根目录启动服务后访问：

```text
http://127.0.0.1:5005/demo/codex-app-mcp/index.html
```

统一入口：`http://127.0.0.1:5005/demo.html`

演示页自身充当 Mock Host：转发 `ui/initialize`、自动推送 `tool-result`、
在浏览器端实现 5 个工具，并把双向 JSON-RPC 消息实时打在右侧日志里。
按钮 `PREVIEW ONLY` / `POP OUT` 会新开独立预览页（`?preview=1`）。

### 线框图例

演示页默认开启线框标注（`WIREFRAME ON`，可点击关闭）：

- 实线灰框 + 左上角标签 `MCP APPS UI · iframe`：iframe 里的 Incident Board 就是真正的 MCP Apps UI 资源，由宿主按 `text/html;profile=mcp-app` 渲染。
- 虚线灰框：右侧 Bridge 事件流、MCP Tools、安装命令等区域只是浏览器端复刻的 Mock Host 演示壳，不属于 MCP Apps，真实宿主由 Codex 自己实现。

## 在 Codex 中安装

```powershell
cd E:\tmp\k8s-arthas-tool\static\demo\codex-app-mcp
codex plugin marketplace add .
codex plugin add codex-diagnosis-app@codex-app-mcp-demo
```

安装后可在 Codex 中让它调用 `render_incident_board`，工具返回的 UI 资源会以
MCP Apps 面板呈现。无 UI 能力的宿主（CLI / IDE）仍可调用全部 5 个工具。

## 自检

```powershell
node verify.mjs
```

覆盖清单 schema、initialize 能力协商、5 个工具的 input/output schema、UI 资源 MIME、
bridge 关键字、每个工具的 `structuredContent`、错误码（`-32602` / `-32601`）
以及 stdout 必须保持纯 JSON-RPC。

## 已知限制

- 演示状态保存在 Server 进程内存中，重启后回到 `data/incidents.json` 初始值。
- 为保持零依赖，没有实现认证、持久化和多会话隔离。
- Mock Host 的工具实现是浏览器端复刻，仅用于展示协议时序；真实调用以 `server.mjs` 为准。
