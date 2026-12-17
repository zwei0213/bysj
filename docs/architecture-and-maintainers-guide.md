# 系统架构与维护指南 (v1.0)

本文档面向后续接手开发与维护的研发人员，说明本项目的物理隔离边界、分层架构、辅助 Skills 以及二次开发速查路径。

---

## 一、双服务分层架构

1. **业务前端 (`platform-frontend/`)**：
   - Vue 3 (`<script setup>`) + Vite 5 + Pinia + Vue Router 4。
   - `src/api/client.js` 统一处理响应信封解包、401 Refresh Token 无感续期、`X-Request-ID` 注入、SSE 流式读取（`apiStreamRequest`）与 XHR 分片上传进度（`apiPutChunkWithProgress`）。
   - `src/api/modules/{common,student,teacher,admin}.js` 按角色收敛接口调用；`src/views/` 按 `student/`、`teacher/`、`admin/` 划分页面与子面板。
2. **业务后端 (`platform-backend/`)**：
   - FastAPI + SQLAlchemy 2.0 + Pydantic v2，采用 `api/ -> services/ -> clients/ -> models/` 四层解耦：
     - `app/api/v1/`（`auth_and_public.py`、`student.py`、`teacher.py`、`admin.py`、`media.py`）与 `app/api/internal/webhooks.py`：薄路由参数校验与权限守卫；
     - `app/services/`：按域拆分为 `admin/`（5 个子模块）、`student/`（3 个子模块）、`teacher/`（4 个子模块），外加 `catalog_service.py`、`bootstrap_service.py`、`file_parser_service.py`、`storage_service.py`、`xlsx_service.py`、`audit_helper.py`（`admin_service.py`/`student_service.py`/`teacher_service.py` 保留为兼容转导门面）；
     - `app/clients/ai_service_client.py`：跨服务唯一防腐层，基于复用 `httpx.AsyncClient` 连接池透传 `X-Request-ID`、`X-Caller-Role`、`X-Caller-ID` 与双平面密钥；
     - `app/models/`：24 张 SQLAlchemy 2.0 实体表（`account.py`、`course.py`、`tutor.py`、`assessment.py`、`governance.py`，统一经 `entities.py` 导出），启动时通过 `Base.metadata.create_all` 与 `app/core/migrations.py` 增量迁移维护表结构。
3. **AI 助教微服务 (`ai-tutor-service/`)**：
   - FastAPI 独立无业务状态服务，`app/api/v1/`（`X-Service-Key`）与 `app/api/ops/routes.py`（`X-Ops-Key`）双平面隔离。
   - `app/providers/`：`LlmProviderClient`（基于 `litellm` 对接 OpenAI 兼容网关）、`EmbeddingProviderClient`（批量 10 条异步向量化）、`CascadingAsrClient`（PyAV 提取 16kHz 音轨 + 阿里云百炼 DashScope Paraformer-v2 云端转写）。
   - `app/services/`：`vector_store.py`（Qdrant `dense + sparse` 混合检索 + SQLite WAL 元数据）、`job_manager.py`（SQLite WAL 作业队列 + Webhook HMAC 回调）、`telemetry_store.py`（SQLite WAL 用量遥测、纠偏样本池与 Fernet 加密运行时网关配置）。
   - `app/strategies/`：定义五大 `Protocol` 接口（`interfaces.py`），通过 `StrategyRegistry`（`registry.py`）分发当前全部 `v1_default` 实现。

---

## 二、项目内置开发 Skills

位于 `.agents/skills/`，供编程 Agent 与开发者遵循统一工程规范：

- [`api-contract-governance`](../.agents/skills/api-contract-governance/SKILL.md)：先改 `contracts/*.v1.openapi.yaml` -> 保持 `/v1` 向后兼容 -> 双平面密钥隔离 -> 校验 `app.openapi()` 零漂移。
- [`ai-strategy-extension`](../.agents/skills/ai-strategy-extension/SKILL.md)：在 `ai-tutor-service/app/strategies/` 下新增 `v2_*` 策略目录实现 `interfaces.py` 协议，并通过 `FeatureFlags`（`enable_v2_harness`、`enable_v2_personalization`、`enable_v2_rsi`）切换。
- [`fullstack-feature-slice`](../.agents/skills/fullstack-feature-slice/SKILL.md)：按 `Entity/Enum -> Migration -> Schema -> ACL Client -> Service -> Router -> Frontend API/View` 垂直切片新增功能并执行前端构建校验。

---

## 三、二次开发速查表

| 修改诉求 | 所属服务 | 修改位置 | 跨服务影响 |
| :--- | :--- | :--- | :--- |
| 切换云端大模型 / Embedding / OCR | AI 服务 / 运维后台 | 修改 `.env` 中 `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_*_MODEL`，或直接在管理端「AI 与安全设置」热更新（逻辑在 `ai-tutor-service/app/providers/`） | **无影响** |
| 切换嵌入式 Qdrant 为独立集群 | AI 服务 | 配置 `QDRANT_URL` 与 `QDRANT_API_KEY`（逻辑在 `ai-tutor-service/app/services/vector_store.py`） | **无影响** |
| 挂载 V2 算法模块 | AI 服务 | 在 `ai-tutor-service/app/strategies/` 新建 `v2_*` 实现 `interfaces.py`，并在 `registry.py` 绑定 `feature_flags` | **无影响** |
| 切换业务库 SQLite <-> PostgreSQL | 业务后端 | 修改 `platform-backend/.env` 中 `DATABASE_URL=postgresql+psycopg://...`；新增字段同步在 `app/core/migrations.py` 补充增量迁移 | **无影响** |
| 新增学生/教师/管理端业务功能 | 业务后端 / 前端 | 后端改 `app/models/`、`app/core/migrations.py`、`app/schemas/`、`app/services/<role>/`、`app/api/v1/`；前端改 `src/api/modules/` 与 `src/views/<role>/` | 不涉及新 AI 能力则**无影响** |
| 调整跨服务 HTTP 字段契约 | 双端联调 | 先更新 `contracts/ai-tutor-service.v1.openapi.yaml`，再同步 `platform-backend/app/clients/ai_service_client.py` 与 `ai-tutor-service/app/api/` | 需同步校验两端 `app.openapi()` |
