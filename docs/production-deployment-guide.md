# 智能学习平台 (Smart Learning Platform v1.0) — 部署、监控与运维手册

本文档面向本地联调、Staging 预发与生产服务器部署场景，说明容器编排拓扑、密钥初始化、大模型/Qdrant 配置、HTTPS 证书接入、Prometheus 监控及 PostgreSQL 备份恢复 SOP。

---

## 一、容器拓扑与安全隔离架构

主编排文件 [docker-compose.yml](../docker-compose.yml) 定义了两个桥接网络与四个核心服务：

- **`public_edge`（接入平面）**：连接 `platform-frontend`（Nginx 1.27，对外映射 `${HTTP_PORT:-80}:80`）与 `platform-backend`。Nginx 自动屏蔽 `/internal/` 与 `/metrics`（返回 `403`），并为 `/api/`（`client_max_body_size 10240M`、关闭请求/响应缓冲以支持大文件上传与 SSE 流式传输、超时 `300s`）与 `/media/`（透传 `Range`/`If-Range` 支持 HTTP 206 视频拖拽）提供反向代理。
- **`backend_internal`（内网平面）**：承载 `postgres`（`postgres:16-alpine`，容器名 `slp-postgres`）、`ai-tutor-service`（`slp-ai-tutor-service`，监听 `8001`）与 `platform-backend`（`slp-platform-backend`，监听 `8000`）。
  - `postgres` 与 `ai-tutor-service` **不暴露任何宿主机端口**；
  - `ai-tutor-service` 与 `postgres` **零连接**，其异步任务队列（`async_jobs.db`）、知识库元数据（`knowledge_index.db`）、遥测与加密配置（`ops_telemetry.db`）及嵌入式 Qdrant 数据（`qdrant_data/`）均落盘在 `ai_runtime_data` 卷（`/srv/ai-tutor-service/.ai_runtime_data`）；
  - 两个 Python 容器均以非 root 用户 `appuser (uid=10001)` 运行，并内置 `HEALTHCHECK` 探针与 `restart: unless-stopped` 策略。
  - **重要说明**：因 `platform-backend` 的滑动窗口限流器与热更新配额暂存进程内内存，生产/Staging 默认保持 `UVICORN_WORKERS=1`。

---

## 二、正式上线四步部署流程

前置环境：已安装 **Docker Engine >= 24.0**、**Docker Compose Plugin v2** 及 **Python 3**。

### 第 1 步：生成 256-bit 安全密钥与初始管理员密码

```bash
python3 scripts/init-prod-env.py \
  --domain https://learn.your-company.com \
  --admin-user admin \
  --admin-email ops@your-company.com
```

脚本会在根目录生成 `.env`（支持 `--force` 覆盖已有配置），并在终端**一次性打印随机生成的初始超级管理员密码**（`Adm!...`）。

> **生产启动安全校验 (`validate_production_security`)**：当 `APP_ENV=production` 时，双后端启动阶段会强制校验 `JWT_SECRET`、`AI_SERVICE_KEY`、`AI_OPS_KEY`、`WEBHOOK_SIGNING_SECRET` 不得为默认占位值且长度 `>= 24`、`AI_SERVICE_KEY != AI_OPS_KEY`、以及 `CORS_ALLOWED_ORIGINS` 不含 `*`（`platform-backend` 还要求空库初始化时 `BOOTSTRAP_ADMIN_PASSWORD` 非空且 `>= 8` 位），任一不满足将拒绝启动。

### 第 2 步：配置大模型、ASR 与向量库参数

编辑根目录 `.env`（也可启动后登录管理端「AI 与安全设置」在线热更新并加密保存至 `ops_telemetry.db`）。默认配置已对齐 **阿里云百炼 DashScope**（单 Key 即可驱动对话、向量嵌入、Paraformer-v2 语音识别与 `qwen-vl-ocr` 扫描件 OCR）：

```ini
AI_PROVIDER=openai
OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxx
OPENAI_MODEL=qwen-plus
OPENAI_EMBEDDING_MODEL=text-embedding-v4
OPENAI_ASR_MODEL=paraformer-v2
OPENAI_OCR_MODEL=qwen-vl-ocr
DASHSCOPE_API_BASE=https://dashscope.aliyuncs.com
DASHSCOPE_API_KEY=sk-xxxxxxxxxxxxxxxxxxxxxxxx
ASR_PROVIDER=dashscope
```

- **可选切换远端 Qdrant**：若需独立向量库集群，在 `.env` 补充 `QDRANT_URL=http://qdrant:6333` 与 `QDRANT_API_KEY=...`（留空则自动使用本地嵌入式 Qdrant + SQLite WAL）。
- **上传与超时参数**：默认 `MAX_VIDEO_UPLOAD_MB=10240`、`MAX_MEDIA_DOWNLOAD_MB=10240`、`MAX_DOCUMENT_UPLOAD_MB=100`、`AI_HTTP_TIMEOUT_SECONDS=300.0`、`LLM_TIMEOUT_SECONDS=300.0`、`DASHSCOPE_ASR_TIMEOUT_SECONDS=300.0`（注意 `init-prod-env.py` 生成的 `.env` 模板中 `MAX_VIDEO_UPLOAD_MB` 默认写为 `2048`，大视频场景可按需调大至 `10240`）。

### 第 3 步：构建并启动生产集群

```bash
docker compose up --build -d
docker compose ps
```

确认 `slp-postgres`、`slp-ai-tutor-service`、`slp-platform-backend`、`slp-platform-frontend` 均为 `Up (healthy)`。

### 第 4 步：首次登录与业务初始化

1. 使用第 1 步输出的 `admin` 账号与初始强密码登录管理后台，立即在右上角 **「修改密码」** 更换口令；
2. 在 **「组织与账号权限」** 创建院系/年级/班级树，批量导入师生账号或审核自助注册的教师；
3. 教师上传课程视频（`>5MB` 自动分片断点续传）与讲义后，校准并发布 AI 章节提纲，由管理员审核上架课程。

---

## 三、Staging 编排与 Prometheus 监控

仓库提供 [docker-compose.staging.yml](../docker-compose.staging.yml) 与 [.env.staging.example](../.env.staging.example)，默认使用独立数据卷（`staging_*`）、端口 `STAGING_HTTP_PORT=8088`、开启 `ENABLE_V2_HARNESS=true`，并支持通过 `--profile monitoring` 拉起 Prometheus（`prom/prometheus:v2.54.1`，端口 `${PROMETHEUS_PORT:-9090}:9090`）：

```bash
cp .env.staging.example .env.staging
# 填入真实密钥与 API Key 后启动（含 Prometheus）
docker compose --env-file .env.staging -f docker-compose.yml -f docker-compose.staging.yml --profile monitoring up --build -d
```

- **采集配置** ([deploy/monitoring/prometheus.yml](../deploy/monitoring/prometheus.yml))：每 `15s` 抓取 `platform-backend:8000/metrics` 与 `ai-tutor-service:8001/metrics`（如开启 `METRICS_REQUIRE_AUTH=true`，需在采集端配置 `X-Ops-Key` 或管理员 Bearer Token）。
- **告警规则** ([deploy/monitoring/alert_rules.yml](../deploy/monitoring/alert_rules.yml))：内置 `PlatformBackendDown`、`AiTutorServiceDown`、`AiDegradedCallSpike`（5 分钟降级调用 >5）与 `AiAsyncJobFailures`（失败作业 >3）四条告警规则。

---

## 四、HTTPS / SSL 证书配置

1. **云厂商 SLB / Cloudflare / 宿主机 Caddy 卸载（推荐）**：前置终止 TLS 并反代至 `${HTTP_PORT:-80}`，确保 `.env` 中 `CORS_ALLOWED_ORIGINS` 配置为 `https://learn.your-company.com`。
2. **容器 Nginx 直接终止 TLS**：将 `fullchain.pem` 与 `privkey.pem` 挂载至 `platform-frontend` 容器 `/etc/nginx/certs/`，并将 [platform-frontend/nginx.ssl.conf](../platform-frontend/nginx.ssl.conf) 挂载为 `/etc/nginx/conf.d/default.conf`（开启 `443:443` 端口映射，HTTP 自动 301 跳转 HTTPS 并启用 HSTS）。

---

## 五、Windows 本地开发联调

前置条件：根目录存在 `.venv`（已安装 `ai-tutor-service/requirements.txt` 与 `platform-backend/requirements.txt`），且 `platform-frontend/` 已执行 `pnpm install`。

```powershell
.\scripts\start-dev.ps1
```

脚本自动执行 `init-prod-env.py --local` 生成本地 `.env`（业务库使用 SQLite `platform-backend/platform_data.db`），依次在新窗口拉起：
- `ai-tutor-service`: `http://127.0.0.1:8001`（等待 `/healthz` 就绪，最长 25 秒）
- `platform-backend`: `http://127.0.0.1:8000`
- `platform-frontend`: `http://localhost:5173`（Vite 代理 `/api`、`/internal`、`/media` 至 `127.0.0.1:8000`）

---

## 六、数据备份、恢复与滚动升级 SOP

### 1. 持久化数据卷

| Docker Volume | 归属服务 | 存储内容 | 备份优先级 |
| :--- | :--- | :--- | :--- |
| `postgres_data` | `postgres` | 24 张业务表全量数据 | **最高（每日定时热备）** |
| `platform_media_data` | `platform-backend` | 课程视频、封面、字幕与讲义原件 | **高（增量同步至异地/对象存储）** |
| `ai_runtime_data` | `ai-tutor-service` | Qdrant 本地索引、异步任务库与遥测/样本库 | **中（支持从管理端一键重建索引）** |

### 2. PostgreSQL 热备与恢复

```bash
# 在线热备
docker exec slp-postgres pg_dump -U slp_user -Fc smart_learning > backup_$(date +%F).dump

# 灾难恢复
cat backup_2026-12-16.dump | docker exec -i slp-postgres pg_restore -U slp_user -d smart_learning --clean --if-exists
```

### 3. 平滑滚动升级

```bash
git pull origin main
# 单独热更新 AI 服务（业务后端不中断）
docker compose up --build -d ai-tutor-service
# 或全量更新
docker compose up --build -d
```
