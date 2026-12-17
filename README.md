# 知心智学 · 智能学习平台 (v1.0)

本仓库包含智能学习平台的完整前后端与独立 AI 助教微服务，采用 **AI-as-a-Service（AI 能力服务化）** 与 **Contract-First（契约先行）** 架构设计，支持 Docker Compose 容器化部署（含 Staging 编排与 Prometheus 监控）及 Windows 本地联调。

---

## 一、核心架构与特性

1. **双服务物理隔离与契约解耦（AI-as-a-Service）**：
   - **业务系统 (`platform-backend/` + `platform-frontend/`)**：基于 FastAPI + SQLAlchemy 2.0（24 张业务表，支持 SQLite WAL / PostgreSQL 16）与 Vue 3 + Vite + Pinia。负责组织与 RBAC 权限矩阵、课程生命周期与分类、多版本视频章节提纲、题库与组卷考试、错题本、学习行为事件与时间戳笔记、站内通知、工单与操作审计日志；内置本地对象存储与受控媒体分发（支持 HTTP `206 Partial Content` 视频拖拽播放及大文件分片断点续传）。
   - **AI 助教服务 (`ai-tutor-service/`)**：无业务状态的独立推理微服务（22 个 HTTP 端点）。内置 **Qdrant 混合检索引擎**（`dense` 稠密向量 + `sparse` 词法稀疏向量，支持本地嵌入式或远端 Qdrant，元数据落盘 SQLite WAL）、并发受控异步作业队列（`MAX_CONCURRENT_JOBS=2`，重启中断恢复）、**LiteLLM** OpenAI 兼容网关（默认对接阿里云百炼 DashScope：`qwen-plus` / `text-embedding-v4` / `qwen-vl-ocr`）以及 **DashScope Paraformer-v2 云端 ASR**（PyAV 提取 16kHz 单声道音轨 + 临时 OSS 上传）。业务平面（`X-Service-Key`）与运营平面（`X-Ops-Key`）物理隔离。
   - **接口契约 (`contracts/`)**：提供 `platform-backend.v1.openapi.yaml`（107 个路径）与 `ai-tutor-service.v1.openapi.yaml`（22 个路径）两份 OpenAPI 3.1.0 规范文档，与两端代码路由 100% 对齐。
2. **认证、权限审批与安全机制**：
   - **空库冷启动初始化**：首次空库启动自动创建根组织节点（`平台总部管理中心`）、默认三角色权限矩阵与唯一超级管理员（由 `scripts/init-prod-env.py` 生成 256-bit 强密钥与初始强密码）；`APP_ENV=production` 启动阶段强制执行 `validate_production_security()` 校验密钥强度、业务/运营密钥隔离及 CORS 配置。
   - **完整账号与安全体系**：支持门户自助注册（学生注册即用，教师注册默认进入**待管理员审核**队列）、Argon2id 密码哈希（兼容存量 PBKDF2）、HS256 JWT Access（12h）+ Refresh Token（14d）无感续期、内存滑动窗口限流（登录/注册/刷新及角色级 AI 配额）、在线修改密码，以及管理端/教师端 **XLSX/CSV 批量导入**。
   - **容器与网关加固**：非 root 容器运行（`uid=10001`）、容器级 `/healthz` 健康检查、Nginx 屏蔽 `/internal/*` 与 `/metrics`（返回 `403`）、Webhook HMAC-SHA256 签名 + 300 秒时间戳防重放与 `WebhookReceipt` 幂等落库、出站 URL SSRF 防护与 DNS Pinning。
3. **Human-in-the-Loop（教师校准闭环）与 V2 策略扩展点**：
   - AI 生成的视频章节提纲（`draft_review`）与批量试题（`pending_review`）必须经教师在工作台人工校准/审核发布后才对学生可见；低置信度问答自动转入教师「未解答收件箱」，教师作答后支持一键回流课程向量知识库并可选置顶为 FAQ。
   - `ai-tutor-service/app/strategies/` 定义五大 `Protocol` 策略接口与 `FeatureFlags`（`enable_v2_harness`、`enable_v2_personalization`、`enable_v2_rsi`），当前全部运行 `v1_default` 实现，预留 V2 演进挂载点。

---

## 二、目录结构与文档导航

```text
├── AGENTS.md                                    # 架构边界与 API 工程规范
├── .agents/skills/                              # 辅助开发 Agent Skills
├── contracts/                                   # OpenAPI 3.1.0 契约文档（两端 100% 同步）
├── ai-tutor-service/                            # 独立 AI 助教与推理微服务 (Port 8001)
├── platform-backend/                            # 业务后端服务 (Port 8000, SQLite / PostgreSQL)
├── platform-frontend/                           # 前端门户与三端工作台 (Vue 3 + Nginx)
├── deploy/monitoring/                           # Prometheus 采集与告警规则配置
├── scripts/                                     # 密钥初始化 (init-prod-env.py) 与本地启动 (start-dev.ps1)
├── docs/
│   ├── production-deployment-guide.md           # Docker Compose / Staging / HTTPS / 监控与备份运维手册
│   ├── api-redesign-specification.md            # HTTP API 工程规范与全量平面说明
│   ├── feature-technology-breakdown.md          # 全平台各模块技术选型、数据模型与实现拆解
│   ├── architecture-and-maintainers-guide.md    # 代码分层架构与二次开发维护指南
│   └── ai-v1-evaluation-report.md               # AI 助教服务 V1.0 策略参数与能力评估说明
├── docker-compose.yml                           # 生产编排 (PostgreSQL 16 + 双后端 + Nginx)
└── docker-compose.staging.yml                   # Staging 覆盖编排 (含 Prometheus 监控 profile)
```

---

## 三、部署与启动指南

### 1. 服务器 Docker Compose 部署（推荐）

完整服务器上线步骤、Staging 编排、HTTPS 证书配置、Prometheus 监控与 PostgreSQL 备份方案详见 **[docs/production-deployment-guide.md](./docs/production-deployment-guide.md)**：

```bash
# 1. 生成 256-bit 随机生产密钥与初始超级管理员强密码（首次运行将在终端打印初始密码）
python3 scripts/init-prod-env.py --domain https://learn.your-company.com

# 2. 编辑 .env 填入有效的 OPENAI_API_KEY / DASHSCOPE_API_KEY 后，一键构建并启动集群
docker compose up --build -d
```

### 2. Windows 本地联调启动

前置条件：项目根目录已准备 `.venv` Python 虚拟环境，且 `platform-frontend/` 已通过 `pnpm install` 安装前端依赖。

```powershell
# 自动生成本地 .env（含默认 admin 密码输出），并依次拉起 8001 / 8000 / 5173 三端服务
.\scripts\start-dev.ps1
```

启动后访问 `http://localhost:5173`：
- 使用终端打印的初始超级管理员账号（默认 `admin`）登录管理后台，在「AI 与安全设置」中配置大模型 API Key，并审批教师资质、导入账号或审核课程上架；
- 师生也可直接在门户登录页切换至 **「注册新账号」** 自助注册（学生注册即用，教师注册后需管理员审核通过）。

### 3. 契约与构建快速校验

```powershell
# 前端生产构建校验
pnpm --dir platform-frontend build
```
