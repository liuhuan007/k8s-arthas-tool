# 部署指南

| 项目 | 内容 |
|---|---|
| 文档状态 | K8s Arthas 智能诊断平台部署指南 |
| 创建日期 | 2026-05-22 |
| 版本 | v1.0 |
| 状态 | 参考文档 |

## 1. 环境要求

### 1.1 服务器要求

| 组件 | 最低配置 | 推荐配置 |
|------|----------|----------|
| CPU | 2 核 | 4 核 |
| 内存 | 4 GB | 8 GB |
| 磁盘 | 20 GB | 50 GB |
| 操作系统 | CentOS 7+ / Ubuntu 18.04+ | CentOS 7+ / Ubuntu 20.04+ |

### 1.2 软件依赖

| 软件 | 版本要求 | 说明 |
|------|----------|------|
| Python | 3.11+ | 运行环境 |
| pip | 20.0+ | 包管理 |
| kubectl | 1.20+ | Kubernetes 命令行工具 |
| Docker | 20.10+ | 容器运行时（可选） |
| Git | 2.20+ | 版本控制 |

部署环境必须使用 Python 3.11+。

### 1.3 Kubernetes 要求

| 组件 | 要求 |
|------|------|
| Kubernetes 集群 | 1.18+ |
| kubeconfig | 有效的集群配置文件 |
| 权限 | 至少需要 Pod 读取、执行权限 |
| 网络 | 能够访问 Kubernetes API Server |

## 2. 安装部署

### 2.1 源码部署

#### 步骤 1：克隆代码

```bash
git clone https://github.com/your-repo/k8s-arthas-tool.git
cd k8s-arthas-tool
```

#### 步骤 2：创建虚拟环境

```bash
python -m venv .venv
source .venv/bin/activate  # Linux/Mac
# 或
.venv\Scripts\activate  # Windows
```

#### 步骤 3：安装依赖

```bash
pip install -r requirements.txt
```

#### 步骤 4：配置集群

```bash
# 复制集群配置模板
cp config/clusters.json.example config/clusters.json

# 编辑集群配置
vim config/clusters.json
```

集群配置示例：

```json
[
  {
    "id": "prod-cluster",
    "name": "生产集群",
    "kubeconfig": "/path/to/kubeconfig",
    "context": "production"
  },
  {
    "id": "dev-cluster",
    "name": "开发集群",
    "kubeconfig": "/path/to/kubeconfig",
    "context": "development"
  }
]
```

#### 步骤 5：初始化数据库

```bash
# 数据库会在首次启动时自动初始化
python server.py
```

#### 步骤 6：启动服务

```bash
# 前台启动
python server.py

# 后台启动
nohup python server.py > server.log 2>&1 &
```

### 2.2 Docker 部署

#### 步骤 1：构建镜像

```bash
docker build -t k8s-arthas-tool:latest .
```

#### 步骤 2：运行容器

```bash
docker run -d \
  --name k8s-arthas-tool \
  -p 5005:5005 \
  -v /path/to/kubeconfig:/app/config/kubeconfig \
  -v /path/to/clusters.json:/app/config/clusters.json \
  k8s-arthas-tool:latest
```

### 2.3 Kubernetes 部署

#### 步骤 1：创建配置

```bash
# 创建 ConfigMap
kubectl create configmap arthas-config \
  --from-file=config/clusters.json

# 创建 Secret（可选）
kubectl create secret generic arthas-secret \
  --from-literal=admin-password="$ADMIN_PASSWORD"   # 至少 8 位；勿写死弱口令
```

#### 步骤 2：部署应用

```yaml
# k8s-deployment.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: k8s-arthas-tool
spec:
  replicas: 1
  selector:
    matchLabels:
      app: k8s-arthas-tool
  template:
    metadata:
      labels:
        app: k8s-arthas-tool
    spec:
      containers:
      - name: arthas-tool
        image: k8s-arthas-tool:latest
        ports:
        - containerPort: 5005
        volumeMounts:
        - name: config
          mountPath: /app/config
        resources:
          requests:
            memory: "256Mi"
            cpu: "250m"
          limits:
            memory: "512Mi"
            cpu: "500m"
      volumes:
      - name: config
        configMap:
          name: arthas-config
```

```bash
kubectl apply -f k8s-deployment.yaml
```

#### 步骤 3：创建服务

```yaml
# k8s-service.yaml
apiVersion: v1
kind: Service
metadata:
  name: k8s-arthas-tool
spec:
  selector:
    app: k8s-arthas-tool
  ports:
  - port: 80
    targetPort: 5005
  type: LoadBalancer
```

```bash
kubectl apply -f k8s-service.yaml
```

## 3. 配置说明

### 3.1 集群配置

`config/clusters.json` 配置项：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `id` | string | 是 | 集群唯一标识 |
| `name` | string | 是 | 集群显示名称 |
| `kubeconfig` | string | 是 | kubeconfig 文件路径 |
| `context` | string | 否 | kubectl context |

### 3.2 服务配置

[`server.py`](../../server.py) 支持的环境变量：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `5005` | 监听端口 |
| `DEBUG` | `False` | 调试模式 |
| `SECRET_KEY` | 随机生成 | Flask Secret Key |
| `DATABASE_URL` | `arthas.db` | 数据库路径 |

### 3.3 安全配置

#### 用户管理

- 引导管理员：用户名 `admin`，密码取自 `ADMIN_PASSWORD` 环境变量（至少 8 位）
- **不存在内置默认密码**：未提供 `ADMIN_PASSWORD` 的全新安装会 fail closed 并报 `admin_password_required`
- 首次登录后建议修改密码
- 支持 RBAC 角色控制（admin/user）

#### 审计日志

- 所有操作自动记录审计日志
- 支持查询操作历史
- 日志保留 90 天

## 4. 功能验证

### 4.1 基础功能测试

```bash
# 1. 访问主页
curl http://localhost:5005/

# 2. 登录测试（路由为 /api/auth/login；密码即部署时设置的 ADMIN_PASSWORD）
curl -X POST http://localhost:5005/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "<ADMIN_PASSWORD>", "auth_type": "local"}'

# 3. 集群列表
curl http://localhost:5005/api/clusters

# 4. Pod 列表
curl http://localhost:5005/api/clusters/prod-cluster/namespaces/default/pods
```

### 4.2 连接测试

```bash
# 1. 连接 Pod
curl -X POST http://localhost:5005/api/pod/connect \
  -H "Content-Type: application/json" \
  -d '{
    "cluster_name": "prod-cluster",
    "namespace": "default",
    "pod_name": "my-pod",
    "container": "my-container",
    "java_pid": "1"
  }'

# 2. 连接列表
curl http://localhost:5005/api/pod/connections

# 3. 连接健康检查
curl http://localhost:5005/api/arthas/connections/<connection_id>/ping
```

### 4.3 诊断测试

```bash
# 1. 执行 Arthas 命令
curl -X POST http://localhost:5005/api/arthas/exec \
  -H "Content-Type: application/json" \
  -d '{
    "connection_id": "<connection_id>",
    "command": "thread -n 3"
  }'

# 2. 执行诊断模板
curl -X POST http://localhost:5005/api/diagnosis/execute \
  -H "Content-Type: application/json" \
  -d '{
    "capability_id": 1,
    "connection_id": "<connection_id>",
    "params": {}
  }'
```

## 5. 运维管理

### 5.1 日志查看

```bash
# 查看服务日志
tail -f server.log

# 查看审计日志
curl http://localhost:5005/api/audit-logs

# 查看任务日志
curl http://localhost:5005/api/tasks/<task_id>/logs
```

### 5.2 数据库维护

```bash
# 备份数据库
cp arthas.db arthas.db.backup.$(date +%Y%m%d)

# 清理历史数据
sqlite3 arthas.db "
DELETE FROM arthas_commands WHERE timestamp < datetime('now', '-30 days');
DELETE FROM profiler_tasks WHERE created_at < datetime('now', '-30 days');
DELETE FROM audit_logs WHERE timestamp < datetime('now', '-90 days');
"
```

### 5.3 性能监控

```bash
# 查看系统资源
top -p $(pgrep -f "python server.py")

# 查看网络连接
netstat -tlnp | grep 5005

# 查看磁盘使用
df -h
du -sh arthas.db
```

## 6. 故障排除

### 6.1 常见问题

| 问题 | 可能原因 | 解决方案 |
|------|----------|----------|
| 服务启动失败 | 端口被占用 | 修改端口或停止占用进程 |
| 连接集群失败 | kubeconfig 无效 | 检查 kubeconfig 配置 |
| Pod 连接失败 | 网络不通 | 检查网络和防火墙 |
| Arthas 启动失败 | JDK 版本不兼容 | 检查 JDK 版本 |
| 数据库错误 | 文件权限问题 | 检查文件权限 |

### 6.2 日志分析

```bash
# 查看错误日志
grep -i error server.log

# 查看访问日志
grep -i "POST\|GET" server.log | tail -20

# 查看慢查询
grep -i "slow\|timeout" server.log
```

### 6.3 性能优化

1. **数据库优化**
   - 启用 WAL 模式
   - 添加必要索引
   - 定期清理历史数据

2. **内存优化**
   - 限制并发连接数
   - 及时释放资源
   - 监控内存使用

3. **网络优化**
   - 使用本地 kubeconfig
   - 配置合理的超时时间
   - 使用连接池

## 7. 安全建议

### 7.1 网络安全

- 使用 HTTPS 加密传输
- 限制访问 IP 范围
- 配置防火墙规则

### 7.2 认证授权

- 修改默认管理员密码
- 使用强密码策略
- 定期更换密码
- 配置多因素认证（可选）

### 7.3 数据安全

- 定期备份数据库
- 加密敏感数据
- 限制日志保留时间
- 监控异常操作

## 8. 升级指南

### 8.1 版本升级

```bash
# 1. 备份数据
cp arthas.db arthas.db.backup

# 2. 拉取最新代码
git pull origin main

# 3. 更新依赖
pip install -r requirements.txt

# 4. 重启服务
# 如果使用 systemd
sudo systemctl restart arthas-tool

# 如果使用 Docker
docker restart k8s-arthas-tool
```

### 8.2 数据库迁移

```bash
# 数据库迁移会在启动时自动执行
python server.py

# 检查迁移状态
sqlite3 arthas.db "SELECT * FROM schema_version;"
```

## 9. 回滚指南

### 9.1 代码回滚

```bash
# 1. 停止服务
# 2. 切换到旧版本
git checkout <old-version>
# 3. 重启服务
python server.py
```

### 9.2 数据库回滚

```bash
# 1. 停止服务
# 2. 恢复数据库备份
cp arthas.db.backup arthas.db
# 3. 重启服务
python server.py
```

## 10. 联系支持

### 10.1 问题反馈

- GitHub Issues: https://github.com/your-repo/k8s-arthas-tool/issues
- 邮件支持: support@yourcompany.com

### 10.2 文档更新

- 文档仓库: https://github.com/your-repo/k8s-arthas-tool/docs
- 更新日志: CHANGELOG.md


## 11. 附录：CI/CD 流水线、凭证清单与容量成本

> 本节来自历史设计归档（`docs/archive/output/部署设计.md` [§4](deployment-guide.md#4-重启服务)/[§7.2](deployment-guide.md#72-认证授权)/[§8](deployment-guide.md#8-升级指南)），经评审后并入部署指南。厂商/镜像仓库/预算为规划值，实际落地须替换并由对应 Owner 复核。

### 11.1 代码仓库与分支

| 项 | 规范 / 值 | 说明 |
| --- | --- | --- |
| 代码仓库地址 | 当前项目 Git 仓库 | 禁止把密钥、kubeconfig 和构建产物提交仓库 |
| 分支管理 | main 保护分支；feature/*、fix/*、release/* | 生产仅从保护分支 Tag 发布 |
| 合并规范 | PR 至少 1 名 Owner 审批；安全/部署变更需对应 Owner 复核；CI 全绿 | 禁止直接 push main |
| 标签规范 | v主版本.次版本.修订号 | 镜像同时记录 Tag 与 commit 短 SHA |
| 变更追踪 | PR 关联需求/缺陷/工单，DDL、RBAC、网络、密钥变更单独标记 | 高风险变更双人复核 |

### 11.2 流水线（CI / CD）八阶段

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

### 11.3 构建产物与制品管理

| 配置项 | 配置值 / 规则 | 说明 |
| --- | --- | --- |
| 产物类型 | OCI 容器镜像、SBOM、签名、部署清单、AgentScope 定制 wheel、kubectl 二进制校验清单 | 全部可追溯 |
| 镜像命名 | registry/arthas/k8s-arthas-tool:v版本-提交短SHA | 部署引用不可变 digest |
| 制品保留期 | prod 12 个月且至少 20 个版本；uat 6 个月；dev/int 90 天 | 满足回滚与审计 |
| 签名与校验 | AgentScope SHA=ec4fe650e0e666687bf44343cead524ac8a1b1d871061bb3bf06d148f463ecf8 | [`tools/verify_agentscope_contract.py`](../../tools/verify_agentscope_contract.py) 强校验 |

供应链整改门禁：AgentScope 不得通过公共索引直接安装；构建上下文使用离线 wheel，先 SHA 校验再安装并运行合同脚本。固定 python:3.11 不可变 digest；固定 kubectl 版本并校验官方 SHA256/signature。创建 UID/GID 10001 运行用户；生产镜像不包含 kubeconfig、Secret、测试数据库或明文 Token。

### 11.4 凭证与密钥清单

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

### 11.5 容量规划要点

- 单实例为明确边界：应用 Pod 单实例压测承载 >=100 QPS 且 50 连接/10 诊断/5 Agent；当前 2C4G，生产 4C8G，触发后 8C16G 纵向扩容，仍单副本。
- 扩容触发：CPU>70% 或内存>75% 持续 5 分钟；P95>2s。多副本（外置 DB/锁/协调）为独立 Gate，约 2~4 人月，不提前引入 Redis/Kafka。
- 容量水位红线：CPU/内存 >95% 限流降级；业务 PV >95% 停止 Profiler/导出；在线连接 >=48（MVP 配额 50）拒绝新建；诊断并发 10 排队/拒绝；Agent 并发超配拒绝。
- 若成本或容量推算导致超预算 20% 以上，不得通过减少日志保留、取消 WORM、开放多副本或缩小备份来降配；须业务/安全/SRE 共同裁决。

### 11.6 成本计算（规划预算，非报价）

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
