# 知心智学 · 智能学习平台 (v1.0)

本仓库包含智能学习平台的完整前后端与独立 AI 助教微服务，采用 **AI-as-a-Service** 与 **Contract-First（契约先行）** 架构设计，支持 Docker Compose 容器化部署与本地联调。

---

## 一、核心架构与特性

1. **双服务物理隔离与契约解耦（AI-as-a-Service）**：
   - **业务系统 (`platform-backend/` + `platform-frontend/`)**：负责业务数据库（用户/组织/RBAC、课程/班级、多版本章节提纲、题库/试卷/错题本、学习行为日志、时间戳笔记、工单与操作审计日志）与媒体文件存储（支持 HTTP `206 Partial Content` 视频拖动播放与分片上传）。
   - **AI 助教服务 (`ai-tutor-service/`)**：无业务状态的独立推理微服务；内置 **Qdrant 混合检索引擎（稠密 Embedding 向量 + 稀疏词法混合排序）+ SQLite WAL 元数据存储**、并发受控异步作业队列（进程重启断点恢复）与级联语音识别流水线（云端 DashScope / OpenAI ASR 与本地 `Faster-Whisper`）；业务接口（`X-Service-Key`）与运营接口（`X-Ops-Key`）双平面密钥隔离。
   - **接口契约 (`contracts/`)**：OpenAPI 3.1 规范文档与本地联调 Mock Server。
2. **认证、权限审批与安全机制**：
   - **空库冷启动初始化**：首次空库启动仅初始化根组织节点与唯一超级管理员（由 `scripts/init-prod-env.py` 生成 256-bit 随机强密钥与初始密码），启动阶段强制执行 `validate_production_security()` 拦截弱口令与非法 CORS 配置。
   - **完整账号生命周期**：支持门户自助注册（学生注册即用；教师注册默认进入**待管理员审核**队列）、JWT Access + Refresh Token 无感续期、滑动窗口登录防爆破限流、在线修改密码，以及管理端 **CSV/XLSX 批量导入师生账号**。
   - **容器与网关加固**：非 root 容器运行（`uid=10001`）、容器级健康检查、Nginx 公网屏蔽 `/internal/*` 与 `/metrics`、Webhook HMAC-SHA256 签名 + 300 秒时间戳防重放校验。
3. **Human-in-the-Loop（教师校准闭环）与 V2 策略扩展点**：
   - AI 生成的视频章节提纲与批量试题默认处于待审状态，经教师在工作台校准/审核发布后才对学生可见；低置信度问题自动转入教师「未解答收件箱」，教师作答后一键回流课程向量知识库。
   - `ai-tutor-service/app/strategies/` 预留五大 `Protocol` 策略接口与 `FeatureFlags`，支持平滑挂载 V2 评测、个性化引擎与自进化模块。

---

## 二、目录结构与文档导航

```text
├── AGENTS.md                                    # 架构边界与 API 工程规范说明
├── .agents/skills/                              # 辅助开发 Agent Skills
├── contracts/                                   # OpenAPI 3.1 契约文档 + 联调 Mock Server
├── ai-tutor-service/                            # 独立 AI 助教与推理微服务
├── platform-backend/                            # 业务后端服务 (PostgreSQL / SQLAlchemy 2.0)
├── platform-frontend/                           # 前端门户、学生端、教师工作台与管理后台 (Vue 3 + Nginx)
├── tests/                                       # 安全校验、双端契约 E2E 与真实音视频/文档全链路测试
├── scripts/                                     # 密钥生成工具 (init-prod-env.py)、本地启动与全量验收脚本
├── docs/
│   ├── production-deployment-guide.md           # 服务器部署、HTTPS、GPU 加速与备份运维手册
│   ├── api-redesign-specification.md            # HTTP API 工程规范说明
│   ├── feature-technology-breakdown.md          # 全平台各模块技术选型与实现拆解
│   └── architecture-and-maintainers-guide.md    # 代码架构与二次开发维护指南
└── docker-compose.yml                           # PostgreSQL 16 + 双后端 + Nginx 容器编排
```

---

## 三、部署与启动指南

### 1. 服务器 Docker Compose 部署（推荐）

完整服务器上线步骤、HTTPS 配置与 PostgreSQL 备份方案详见 **[docs/production-deployment-guide.md](./docs/production-deployment-guide.md)**：

```bash
# 1. 生成 256-bit 随机生产密钥与初始超级管理员强密码（请妥善保存终端输出的初始密码）
python3 scripts/init-prod-env.py --domain https://learn.your-company.com

# 2. 一键构建并启动 PostgreSQL 16 + AI 助教服务 + 业务后端 + Nginx 网关
docker compose up --build -d
```

### 2. Windows 本地联调启动

```powershell
# 自动生成本地 .env 密钥（首次运行将在终端输出初始 admin 密码），并拉起三端服务
.\scripts\start-dev.ps1
```

启动后访问 `http://localhost:5173`：
- 使用终端打印的初始超级管理员账号（`admin`）登录管理后台，审批教师资质、批量导入账号或管理课程上架；
- 师生也可直接在门户登录页切换至 **「注册新账号」** 自助注册（教师注册后由管理员一键审核开通）。

### 3. 运行自动化生产验收套件

```powershell
.\scripts\verify-all.ps1
```
