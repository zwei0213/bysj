# API 工程规范设计说明 (v1.0)

本文档说明智能学习平台业务后端（`platform-backend`，107 个 HTTP 路径）与 AI 助教服务（`ai-tutor-service`，22 个 HTTP 路径）的 RESTful HTTP 接口规范，与 [contracts/platform-backend.v1.openapi.yaml](../contracts/platform-backend.v1.openapi.yaml) 及 [contracts/ai-tutor-service.v1.openapi.yaml](../contracts/ai-tutor-service.v1.openapi.yaml) 保持 100% 同步。

---

## 一、接口设计约束说明

1. **资源导向命名**：统一采用复数名词资源集合（如 `/v1/jobs`、`/v1/tutor/replies`、`/api/v1/quiz-sessions`），避免在 URL 中混入动词；重试、重建、发布、下架等状态命令建模为子资源创建（如 `POST /v1/ops/jobs/{job_id}/retries`、`POST /api/v1/teacher/exams/{exam_id}/publications`）。
2. **同类能力接口统一建模**：普通智能出题（`teacher_bank` / `chapter_practice`）与个性化薄弱点出题（`personalized_diagnostic`）共享 `POST /v1/assessments/generations` 契约，通过 `mode` 与无状态 `learner_profile` 区分。
3. **鉴权平面物理拆分**：
   - 终端业务平面（`platform-backend /api/v1/*`）：`Authorization: Bearer <JWT>` + `require_roles` + `require_permission` 细粒度权限矩阵；
   - AI 业务平面（`ai-tutor-service /v1/*`）：`X-Service-Key`；
   - AI 运营治理平面（`ai-tutor-service /v1/ops/*`）：`X-Ops-Key`（启动校验强制与 `AI_SERVICE_KEY` 不同）；
   - 内部回调平面（`platform-backend /internal/v1/webhooks/*`）：`X-Webhook-Signature`（HMAC-SHA256）+ `X-Webhook-Timestamp`（300 秒防重放窗口）+ `Idempotency-Key`。
4. **公网边界隔离**：`platform-frontend/nginx.conf` 显式屏蔽 `/internal/` 与 `/metrics`（直接返回 `403`）。

---

## 二、服务接口平面总览

### 2.1 AI 助教服务接口（`ai-tutor-service`，共 22 个路径）

| 平面 | 方法与规范路径 | 鉴权 | 核心用途与协议要点 |
| :--- | :--- | :--- | :--- |
| 探针与指标 | `GET /healthz`、`GET /metrics` | 无 | 存活探针与 Prometheus 文本指标（调用量、Token、降级次数、作业状态分布） |
| 异步作业 | `POST /v1/jobs`、`GET /v1/jobs/{job_id}` | `X-Service-Key` | 提交 `video_chapterization` / `knowledge_index_build` 作业（支持 `Idempotency-Key` 24h 去重，返回 `202 Accepted` + `Location`）与状态轮询 |
| 章节与 OCR | `POST /v1/chapters/regenerations`、`POST /v1/ocr/extractions` | `X-Service-Key` | 按时间窗重生成单章提纲；批量图像/扫描 PDF 页面 OCR 文本提取（支持 `data:image/*` Base64 ≤10MB 或公网 URL，最多 30 页） |
| 课程知识库 | `PUT /v1/knowledge-bases/{course_id}/documents/{document_id}`、`DELETE .../documents/{document_id}` | `X-Service-Key` | 幂等 Upsert（覆盖讲义、视频发布转写稿、教师回流问答）与按文档清理向量切片 |
| AI 助教问答 | `POST /v1/tutor/replies`、`POST /v1/tutor/replies/stream` | `X-Service-Key` | 课程隔离混合 RAG 问答；`/stream` 返回 `text/event-stream` SSE 事件流（`status` / `delta` / `done` / `error`） |
| 智能出题/推荐/聚类 | `POST /v1/assessments/generations`、`POST /v1/recommendations/generations`、`POST /v1/analytics/question-clusters` | `X-Service-Key` | 无状态结构化出题、学习路径推荐、高频提问热点聚类 |
| 运营监控平面 | `GET /v1/ops/health`、`GET /v1/ops/jobs`、`POST /v1/ops/jobs/{job_id}/retries`、`GET /v1/ops/knowledge-bases`、`GET /v1/ops/knowledge-bases/{course_id}`、`POST /v1/ops/knowledge-bases/{course_id}/rebuilds`、`GET /v1/ops/metrics/usage` | `X-Ops-Key` | 探活、任务队列检索与 `202` 重试、知识库健康状态机与 `202` 重建、按能力维度的延迟/Token/估算成本统计 |
| 运营质量与配置 | `GET / POST /v1/ops/feedback-samples`、`DELETE /v1/ops/feedback-samples/{sample_id}`、`GET / PATCH /v1/ops/runtime-config` | `X-Ops-Key` | 抽检/纠偏样本池管理；运行时阈值、敏感词、限流配额、V2 特性开关与加密模型网关热更新 |

### 2.2 工程业务后端接口（`platform-backend`，共 107 个路径）

| 平面 / 路由模块 | 路径前缀 | 鉴权机制 | 核心资源范围 |
| :--- | :--- | :--- | :--- |
| 探针与媒体分发 | `/healthz`、`/metrics`、`/media/{category}/{filename}` | `/metrics` 可选 `METRICS_REQUIRE_AUTH`；`/media` 校验签名 URL / JWT / `X-Service-Key` | 数据库探活、Prometheus 指标、受控媒体流（支持 **HTTP `206 Partial Content`** 字节范围拖拽与 SVG `sandbox` 防护） |
| 内部回调平面 | `/internal/v1/webhooks/ai-jobs` | HMAC-SHA256 + Timestamp + `Idempotency-Key` | 接收 AI 异步章节化回调并基于 `WebhookReceipt` 幂等落库草稿版本 |
| 认证与公共域 (`auth_and_public.py`) | `/api/v1/auth/*`、`/api/v1/users/me*`、`/api/v1/categories`、`/api/v1/announcements`、`/api/v1/courses*`、`/api/v1/support-tickets` | 公开或 Bearer JWT + 权限矩阵 | 登录/自助注册/Refresh、改密、站内通知（单条/全部已读）、分类与公告、课程浏览与选课、工单提交 |
| 学生学习域 (`student.py`) | `/api/v1/videos/{id}/playback`、`/api/v1/courses/{id}/tutor-threads*`、`/api/v1/tutor-threads/*`、`/api/v1/tutor-messages/*`、`/api/v1/courses/{id}/exams`、`/api/v1/quiz-sessions*`、`/api/v1/users/me/*` | Bearer JWT + 角色/权限 + AI 配额 | 播放地址与已发布提纲、学习事件心跳、时间戳笔记/书签、多轮及 **SSE 流式** AI 助教、消息反馈/收藏、测验与正式考试、错题本、个人仪表盘与推荐 |
| 教师教学域 (`teacher.py`) | `/api/v1/teacher/*` | Bearer JWT (`teacher` 已审批 / `admin`) + 权限矩阵 | 课程与封面、班级与 `.xlsx/.csv` 花名册导入、视频外链/直传/**分片断点续传 (`init`/`chunks`/`complete`)**、AI 提纲版本校准与发布、讲义解析入库、题库与人工审题、组卷与发布、未解答收件箱（回流 KB + FAQ）、助教边界配置、学情看板与热度热力图 |
| 平台治理域 (`admin.py`) | `/api/v1/admin/*` | Bearer JWT (`admin`) + 权限矩阵 | 域 1 组织树/用户/`.xlsx` 导入/教师审核/三角色权限矩阵/批量分班；域 2 分类/课程审核/资源特权预览/合规下架/过期清理；域 3 AI 作业与索引运维；域 4 随机抽检/样本处置/AI 热配置；域 5 平台总览/弃学预警/CSV 与 XLSX 报表导出；域 6 公告/工单/审计日志/系统状态探针 |

---

## 三、统一协议细节规范

### 3.1 统一响应信封（Envelope）

**成功响应 (`200` / `201` / `202`)**：
```json
{
  "data": { "id": "crs_deep_learning", "title": "深度学习与大模型导论" },
  "meta": {
    "request_id": "req_9f82c1d4a7b3",
    "timestamp": "2026-12-16T09:30:00Z",
    "pagination": {
      "page": 1,
      "page_size": 20,
      "total": 42,
      "total_pages": 3
    }
  }
}
```
> 注：非分页接口省略 `pagination` 字段；SSE 流式接口（`/stream`）与 `/metrics` 不使用 JSON 信封。

**错误响应 (`4xx` / `5xx`)**：
```json
{
  "error": {
    "code": "OUTLINE_NOT_PUBLISHED",
    "message": "该视频章节提纲尚未经教师审核发布，学生端暂不可见",
    "details": [
      { "field": "video_id", "reason": "current status is draft_review" }
    ],
    "request_id": "req_9f82c1d4a7b3"
  }
}
```

### 3.2 HTTP 状态码约定

| 状态码 | 适用场景 |
| :--- | :--- |
| `200 OK` | 同步查询、更新、同步推理、SSE 流式响应建连 |
| `201 Created` | 同步创建持久化资源（如新建课程、保存提纲版本、新建笔记、提交测验、运营写入样本） |
| `202 Accepted` | 提交异步长耗时任务（视频章节化、索引重建、任务重试），响应头附带 `Location` |
| `400 Bad Request` | 业务前置条件不满足、缺少 API Key 配置（`AI_API_NOT_CONFIGURED`）或无学习历史（`NO_LEARNING_HISTORY`） |
| `401 Unauthorized` | 缺少凭证、JWT 过期、或 `X-Service-Key` / `X-Ops-Key` / Webhook 签名无效 |
| `403 Forbidden` | 角色权限不足、权限矩阵关闭（`FORBIDDEN_PERMISSION`）或待审核教师（`TEACHER_PENDING_APPROVAL`） |
| `404 Not Found` | 目标资源不存在 |
| `409 Conflict` | 资源唯一键冲突、幂等键参数冲突（`IDEMPOTENCY_CONFLICT`）或并发状态冲突 |
| `422 Unprocessable Entity` | 请求体或参数 Pydantic 校验失败（附带字段级 `details`） |
| `429 Too Many Requests` | 触发登录/注册/刷新限流或角色级 AI 调用配额（`RATE_LIMIT_EXCEEDED`） |
| `502 Bad Gateway` | 业务后端调用上游 AI 服务失败或 AI 服务调用大模型/ASR/Embedding 失败 |
| `503 Service Unavailable` | 数据库探活不可用（`DATABASE_UNAVAILABLE`） |

### 3.3 幂等性、超时与错误/降级行为

1. **幂等键 (`Idempotency-Key`)**：
   - `ai-tutor-service` 的 `POST /v1/jobs` 支持 `Idempotency-Key`（24 小时 TTL）；同 `job_type` + `course_id` 重复提交直接返回已有作业，参数冲突返回 `409 IDEMPOTENCY_CONFLICT`。
   - `platform-backend` 的 `POST /internal/v1/webhooks/ai-jobs` 基于 `WebhookReceipt` 主键表去重，确保重复回调绝对幂等。
2. **超时控制与显式错误边界**：
   - 跨服务默认超时为 `AI_HTTP_TIMEOUT_SECONDS=300.0`（同步章节重生成、RAG 问答/流式、AI 出题最低 `310s`；AI 服务侧 `LLM_TIMEOUT_SECONDS=300.0`、`DASHSCOPE_ASR_TIMEOUT_SECONDS=300.0`、`OCR=120s`）；管理后台运维探针接口使用 `min(default, 6s)` 快速超时。
   - **真实推理契约（无静默本地假回复）**：当 `OPENAI_API_KEY` / `DASHSCOPE_API_KEY` 未配置时，AI 问答/出题/向量嵌入/ASR 显式返回 `400 AI_API_NOT_CONFIGURED`；上游模型异常返回 `502 AI_PROVIDER_CALL_FAILED`。仅推荐、提问聚类、OCR、作业状态查询与管理端运维面板在 AI 服务不可达时由 `AiServiceClient` 返回降级空集合或降级状态，保障学生看课、记笔记与已有题库考试不受影响。
3. **全链路追踪**：`platform-backend` 与 `ai-tutor-service` 均在 HTTP 中间件读取或生成 `X-Request-ID`（`req_<12hex>`），前端注入 `web_*`，跨服务与 Webhook 回调全程透传。
