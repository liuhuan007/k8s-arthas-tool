# 部署与启动检查

本指南适用于 Python 3.11+、Flask、SQLite 单实例。先验证本地登录和就绪状态，再配置集群。部署细节以[发布手册](../release/release-runbook.md)和[单实例清单](../../deploy/k8s/single-instance.yaml)为准。

## 1. 启动前准备

| 检查项 | 做法 |
|---|---|
| Python 与依赖 | 在项目根目录运行 `python tools/check_python_runtime.py`，确认安装依赖和启动使用同一解释器 |
| 会话密钥 | 由受控环境注入稳定的 `SECRET_KEY`，至少 16 个字符，重启后保持一致 |
| 管理员 | 首次空库初始化需要 `ADMIN_PASSWORD`，至少 8 个字符。账号 `admin` 没有内置默认密码 |
| 数据目录 | 检查 `DB_FILE`、`OUTPUT_DIR`、`CONFIG_DIR` 指向预期位置。原库结构不兼容时先停机核实 |
| Kubernetes | 服务运行账户能调用 kubectl。确认上下文、命名空间、容器及最小授权，参考 [RBAC 清单](../../rbac.yaml) |

不要把口令、令牌或 kubeconfig 写进代码、命令示例、日志和验收包。已有账号不会因修改引导密码而自动重置。

## 2. Windows 本地启动

使用已配置凭据的 PowerShell，在仓库根目录运行。已有虚拟环境可复用，安装步骤只需在首次配置或依赖变化后执行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\check_python_runtime.py
.\.venv\Scripts\python.exe server.py --host 127.0.0.1 --port 5005
```

保持启动窗口打开。在另一窗口核对服务状态。

```powershell
Invoke-RestMethod http://127.0.0.1:5005/api/live
Invoke-RestMethod http://127.0.0.1:5005/api/health
```

打开 [本地工作台](http://127.0.0.1:5005/)，使用已配置的凭据登录。先选择有权限的集群，再做[首次 Pod 连接](../specs/02-connection-center.md)。验证平台启动无需挂载 JVM。

## 3. 容器与 Kubernetes

使用仓库 [Dockerfile](../../Dockerfile) 和 [Makefile](../../Makefile)构建。核对清单中的应用镜像、初始化镜像和目标架构，确保版本一致。部署前在目标命名空间准备 `k8s-arthas-secrets`，包含 `SECRET_KEY` 和 `ADMIN_PASSWORD`，确认数据卷、初始化配置和应用写权限。

只运行一个实例。存活探针使用 `/api/live`，就绪探针使用 `/api/health`。Pod 列表显示 Running 仍需检查就绪状态、登录与受限账号的访问范围。具体准入条件见[发布门禁](../specs/release-baseline.md)。

## 4. 启动排障与回退

| 现象 | 优先检查 |
|---|---|
| 无启动日志或端口不可达 | 核对当前目录、Python 路径、标准错误和退出码，确认 5005 端口由预期进程监听 |
| `secret_key_required` | 检查当前服务进程是否收到密钥及长度是否足够，不输出密钥值 |
| `admin_password_required` | 确认是否误用了空库路径，以及当前进程是否收到初始化口令 |
| `schema_contract_mismatch` | 停止启动，保留原库和 WAL 等旁文件。查[数据库处理边界](database-migration-guide.md)，不自动删库或更改表 |
| 存活但未就绪 | 查询健康详情，检查数据库、输出目录、剩余空间与启动检查日志 |
| 登录后看不到目标 | 先核对用户集群和命名空间授权，再核对 kubectl 上下文和 Kubernetes 权限 |

回退前暂停新增采集，检查远端在途任务。保留可恢复的数据副本、配置和原版本。恢复匹配的程序与静态资源后重新检查探针、认证、授权和历史工件。数据库重建与应用版本回退分开操作。

## 5. 附录：CI/CD 流水线、凭证清单与容量成本

以下为历史规划参数，供部署评估使用。分支策略、预算、供应商和审批要求由实际部署方确认。当前构建和验证步骤见 [CI](../../.github/workflows/ci.yml) 与[发布工作流](../../.github/workflows/release-gate.yml)。

### 5.1 代码仓库与分支

| 项 | 规范 / 值 | 说明 |
| --- | --- | --- |
| 代码仓库地址 | 当前项目 Git 仓库 | 禁止把密钥、kubeconfig 和构建产物提交仓库 |
| 分支管理 | main 保护分支；feature/*、fix/*、release/* | 生产仅从保护分支 Tag 发布 |
| 合并规范 | PR 至少 1 名 Owner 审批；安全/部署变更需对应 Owner 复核；CI 全绿 | 禁止直接 push main |
| 标签规范 | v主版本.次版本.修订号 | 镜像同时记录 Tag 与 commit 短 SHA |
| 变更追踪 | PR 关联需求/缺陷/工单，DDL、RBAC、网络、密钥变更单独标记 | 高风险变更双人复核 |

### 5.2 流水线（CI / CD）八阶段

| 阶段 | 触发条件 | 关键动作 | 失败处理 |
| --- | --- | --- | --- |
| 1. 构建准备 | PR/Tag | checkout；固定 Python 和基础镜像 digest；依赖 lock/hash | 任一漂移阻断 |
| 2. 代码扫描 | 构建准备后 | flake8/静态分析；复杂度；secret scanning | 高危/密钥命中阻断 |
| 3. 安全扫描 | 代码扫描后 | SAST、SCA、许可证、IaC、RBAC/NetworkPolicy 扫描 | 严重/高危 0；中危需风险接受 |
| 4. 测试 | 扫描通过 | pytest 单元/集成/契约；WAL、owner、Scope、SafetyGate、SSE、MCP、AgentScope 测试 | 通过率 100%；阻断 |
| 5. 制品打包 | 测试通过 | 复制定制 wheel；校验 SHA；固定 kubectl 版本/checksum；构建非 root 镜像；生成 SBOM | wheel/kubectl/镜像校验失败阻断 |
| 6. 制品签名与仓库 | 镜像构建后 | 镜像扫描、签名、推送；生成 provenance | 高危漏洞或签名失败阻断 |
| 7. 部署 dev/int/uat | 合并/人工触发 | GitOps/Helm/Kustomize 渲染；策略校验；串行更新；冒烟、备份恢复验证 | 自动回滚上一 digest；保留现场 |
| 8. 部署 prod | 变更窗口 + 人工审批 | 备份；冻结写入；串行替换单 Pod；探针、关键旅程、日志告警观察 | 触发门禁即回滚；P0 由 On-call 决定 |

当前 .github/workflows/ci.yml 只有 lint、pytest 和非阻断 Docker 构建；正式发布前须升级为上述八阶段，并把 Docker 构建从 continue-on-error: true 改为阻断。

### 5.3 构建产物与制品管理

| 配置项 | 配置值 / 规则 | 说明 |
| --- | --- | --- |
| 产物类型 | OCI 容器镜像、SBOM、签名、部署清单、AgentScope 定制 wheel、kubectl 二进制校验清单 | 全部可追溯 |
| 镜像命名 | registry/arthas/k8s-arthas-tool:v版本-提交短SHA | 部署引用不可变 digest |
| 制品保留期 | prod 12 个月且至少 20 个版本；uat 6 个月；dev/int 90 天 | 满足回滚与审计 |
| 签名与校验 | AgentScope SHA=ec4fe650e0e666687bf44343cead524ac8a1b1d871061bb3bf06d148f463ecf8 | [`tools/verify_agentscope_contract.py`](../../tools/verify_agentscope_contract.py) 强校验 |

供应链整改门禁：AgentScope 不得通过公共索引直接安装；构建上下文使用离线 wheel，先 SHA 校验再安装并运行合同脚本。固定 python:3.11 不可变 digest；固定 kubectl 版本并校验官方 SHA256/signature。创建 UID/GID 10001 运行用户；生产镜像不包含 kubeconfig、Secret、测试数据库或明文 Token。

### 5.4 凭证与密钥清单

| 凭证编号 | 类型 | 存储方式 | 所有人 | 用途 |
| --- | --- | --- | --- | --- |
| CRED-01 | K3-SVC Flask Secret | KMS/Vault + CSI；180 天轮换双 key | 应用 Owner/安全 | Session 签名；prod 缺失则 fail closed |
| CRED-02 | K3-SVC LDAP Bind | KMS/Vault；90 天轮换 | 身份平台/安全 | 可选 LDAP 认证；生产强制 TLS |
| CRED-03 | K3-SVC SA Token/kubeconfig | 短期投射 Token 或只读 0600 Secret/CSI | SRE/集群 Owner | KAPI 访问；默认 namespace Role |
| CRED-04 | K5-API MCP Token | HMAC 摘要检索；过渡密文 KMS 包封 | 用户/应用 Owner | MCP 受控调用；默认 30 天最长 90 天 |
| CRED-05 | K5-API 模型/第三方 Key | KMS/Vault 字段级 AEAD | Agent Owner/安全 | 模型与远程 MCP 调用 |
| CRED-06 | K1-DB 备份 DEK | KMS/Vault 包封；90 天或每批 | SRE/安全 | SQLite 备份加密 |
| CRED-07 | K2-AKSK | 优先无长期密钥；必要时 Vault 托管 | 云平台 Owner | WORM/日志/KMS 调用 |
| CRED-08 | TLS 证书私钥 | 证书管理/KMS/Secret CSI | 安全/SRE | 入口与跨子网重加密；90 天基线 |

生产管理员必须 MFA；初始管理员一次性密码经安全通道交付，首次登录仅允许改密/MFA/登出，完成后撤销旧会话。密码不少于 12 位，四类字符至少三类，失败 5 次锁定 30 分钟。

### 5.5 容量规划要点

- 单实例为明确边界：应用 Pod 单实例压测承载 >=100 QPS 且 50 连接/10 诊断/5 Agent；当前 2C4G，生产 4C8G，触发后 8C16G 纵向扩容，仍单副本。
- 扩容触发：CPU>70% 或内存>75% 持续 5 分钟；P95>2s。多副本（外置 DB/锁/协调）为独立 Gate，约 2~4 人月，不提前引入 Redis/Kafka。
- 容量水位红线：CPU/内存 >95% 限流降级；业务 PV >95% 停止 Profiler/导出；在线连接 >=48（MVP 配额 50）拒绝新建；诊断并发 10 排队/拒绝；Agent 并发超配拒绝。
- 若成本或容量推算导致超预算 20% 以上，不得通过减少日志保留、取消 WORM、开放多副本或缩小备份来降配；须业务/安全/SRE 共同裁决。

### 5.6 成本计算（规划预算，非报价）

| 成本分项 | 月度预算（元） | 年度预算（元） | 估算内容 |
| --- | ---: | ---: | --- |
| 计算 | 3,200 | 38,400 | dev/int/uat/prod 节点与配额 |
| 业务与备份存储 | 700 | 8,400 | 业务 PV、300GiB 备份、快照与 IO |
| 网络与入口 | 900 | 10,800 | LB/Ingress、100Mbps 规划带宽、私网互联 |
| 安全 | 900 | 10,800 | WAF/DDoS、KMS/Vault、堡垒机分摊 |
| 可观测 | 1,100 | 13,200 | 5GiB/天日志、180 天热索引、APM、WORM 归档 |
| 制品与 CI | 300 | 3,600 | Registry、SBOM/签名、流水线 |
| 合计 | 7,100 | 85,200 | 不含一次性建设、人力和跨地域灾备 |
| 含 15% 储备 | 8,165 | 97,980 | G5 规划上限；真实账单待人工确认 |

成本优化顺序：优先复用企业 K8s/KMS/日志/堡垒机/Registry 并做隔离；再优化日志字段与压缩；最后评估包年折扣。不得以降低安全与审计保留期、取消备份、让 prod 共享非生产凭证或启用公网 KAPI 作为降本手段。
