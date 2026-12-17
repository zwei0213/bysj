# 智能学习平台 (v1.0) —— 全功能技术实现拆解文档

本文档基于当前仓库源码，按**总体技术栈、契约与安全机制、AI 助教服务、学生端、教师端、管理员六大治理域**拆解各模块技术方案与源码定位。

---

## 一、总体技术栈速览

| 分层 | 核心技术选型 | 工程实现要点 |
| :--- | :--- | :--- |
| **展现层 (`platform-frontend`)** | **Vue 3 (`^3.4.38`, `<script setup>`)** + **Vite 5 (`^5.4.2`)** + **Pinia (`^2.2.2`)** + **Vue Router 4** + **`marked` / `katex` / `dompurify`** + **原生 CSS Design Tokens** | 无重型 UI 框架依赖；支持 SSE 流式 Markdown + LaTeX 公式渲染、XSS 净化、大文件分片续传与 SVG 成绩曲线 |
| **业务层 (`platform-backend`)** | **Python 3.12** + **FastAPI** + **SQLAlchemy 2.0 (24 张表)** + **Pydantic v2** + **SQLite WAL / PostgreSQL 16 (`psycopg`)** + **`PyMuPDF` / `openpyxl`** | 四层解耦（`api -> services -> clients -> models`）；支持增量表结构迁移、分片断点续传、HTTP 206 视频流与多格式文档解析 |
| **契约层 (`contracts`)** | **OpenAPI 3.1.0 YAML** | `ai-tutor-service.v1.openapi.yaml`（22 路径）与 `platform-backend.v1.openapi.yaml`（107 路径）与 FastAPI 路由 100% 对齐 |
| **AI 能力层 (`ai-tutor-service`)** | **FastAPI** + **`typing.Protocol` 策略模式** + **Qdrant (`dense + sparse` 混合检索)** + **`litellm`（OpenAI 兼容网关）** + **PyAV + DashScope Paraformer-v2** + **SQLite WAL** | 严格无业务状态；默认对接阿里云百炼（`qwen-plus` / `text-embedding-v4` / `qwen-vl-ocr` / `paraformer-v2`），支持独立 Qdrant 服务与 V2 策略挂载 |
| **安全与可观测** | **Argon2id (`pwdlib`) + 兼容 PBKDF2** + **HS256 JWT (12h/14d)** + **三角色权限矩阵** + **双密钥常量时间校验** + **HMAC-SHA256 Webhook** + **Fernet 网关密钥加密** + **Prometheus `/metrics`** | 覆盖端到端认证、滑动窗口限流、出站 SSRF IP Pinning 防护、XLSX 公式注入防御与全链路 `X-Request-ID` |
| **部署与运维** | **Docker 多阶段构建** + **Nginx 1.27** + **Docker Compose (Prod / Staging)** + **Prometheus + Alert Rules** | 非 root 容器 (`uid=10001`)、Nginx 屏蔽 `/internal/` 与 `/metrics`、Staging 可选拉起 Prometheus 监控 |

---

## 二、契约层、跨服务通信与安全机制

| 机制 / 功能点 | 具体技术与实现细节 | 关键源码位置 |
| :--- | :--- | :--- |
| **OpenAPI 契约同步** | 使用 OpenAPI 3.1.0 YAML 定义全部路径、Schema、鉴权 Scheme 与错误结构，与两边 FastAPI `app.openapi()` 完全一致 | [ai-tutor-service.v1.openapi.yaml](../contracts/ai-tutor-service.v1.openapi.yaml)、[platform-backend.v1.openapi.yaml](../contracts/platform-backend.v1.openapi.yaml) |
| **统一信封与异常拦截** | FastAPI 全局异常处理将 `PlatformError`/`AppError`、`RequestValidationError` (422)、`StarletteHTTPException` 统一输出为 `{error: {code, message, details, request_id}}`；成功响应由 `ok_response` 包装为 `{data, meta}` | [ai-tutor-service/app/core/errors.py](../ai-tutor-service/app/core/errors.py)、[platform-backend/app/core/errors.py](../platform-backend/app/core/errors.py) |
| **全链路 `X-Request-ID`** | 前端 `makeRequestId()` 生成 `web_*`，后端中间件生成 `req_<12hex>`，经 `AiServiceClient` 透传至 AI 服务与 Webhook 回调 | [platform-backend/app/main.py](../platform-backend/app/main.py)、[client.js](../platform-frontend/src/api/client.js) |
| **双平面密钥隔离** | AI 服务 `/v1/*` 依赖 `verify_service_key`（`X-Service-Key`），`/v1/ops/*` 依赖 `verify_ops_key`（`X-Ops-Key`），采用 `secrets.compare_digest` 校验；生产启动强制两密钥不同且长度 ≥24 | [ai-tutor-service/app/core/security.py](../ai-tutor-service/app/core/security.py)、[ai-tutor-service/app/core/config.py](../ai-tutor-service/app/core/config.py) |
| **异步作业与幂等 Webhook** | `job_manager.py` 以 SQLite WAL (`async_jobs.db`) 持久化任务，受 `asyncio.Semaphore(MAX_CONCURRENT_JOBS)` 控制并发；支持 24h `Idempotency-Key` 去重；回调附带 `X-Webhook-Timestamp` 与 `X-Webhook-Signature`（HMAC-SHA256），最多重试 3 次；后端 `WebhookReceipt` 主键去重 + 300s 时间窗防重放 | [job_manager.py](../ai-tutor-service/app/services/job_manager.py)、[webhooks.py](../platform-backend/app/api/internal/webhooks.py) |
| **SSRF 防护与 DNS Pinning** | `url_safety.py` 拦截云元数据主机、链路本地/CGNAT 地址及生产环境私网/回环 IP（`ALLOWED_INTERNAL_HOSTS` 白名单除外），并通过固定解析 IP + Host/SNI 绑定防止 DNS Rebinding | [url_safety.py](../ai-tutor-service/app/core/url_safety.py)、[storage_service.py](../platform-backend/app/services/storage_service.py) |
| **防腐层连接池与超限/超时治理** | `AiServiceClient` 复用 `httpx.AsyncClient`（最大 32 连接），回环地址禁用代理探测，断连自动重建重试 1 次；默认超时 300s，运维探针 6s，推理类故障显式抛 `502`，推荐/聚类/运维查询支持降级兜底 | [ai_service_client.py](../platform-backend/app/clients/ai_service_client.py) |

---

## 三、AI 助教服务（`ai-tutor-service`）技术拆解

| 功能模块 | 核心实现技术与算法细节 | 关键源码位置 |
| :--- | :--- | :--- |
| **五大策略协议与注册表** | 定义 `ChapterizerStrategy`、`KnowledgeRagStrategy`、`AssessmentGeneratorStrategy`、`RecommenderStrategy`、`QuestionClusterStrategy` 五个 `Protocol`，通过 `StrategyRegistry` 统一管理并向 `/v1/ops/health` 暴露 `feature_flags` 状态 | [interfaces.py](../ai-tutor-service/app/strategies/interfaces.py)、[registry.py](../ai-tutor-service/app/strategies/registry.py) |
| **LiteLLM 多模型网关** | `LlmProviderClient` 基于 `litellm.acompletion` 对接 OpenAI 兼容网关（`AI_PROVIDER=openai`），支持同步文本、结构化 JSON（自动剥离 Markdown 代码块并校验）、SSE 流式（兼容 `reasoning_content` 思考阶段状态）与视觉 OCR（`qwen-vl-ocr`）；未配置 Key 时显式抛 `AI_API_NOT_CONFIGURED` | [llm_provider.py](../ai-tutor-service/app/providers/llm_provider.py)、[embedding_provider.py](../ai-tutor-service/app/providers/embedding_provider.py) |
| **视频语音识别 (ASR) 与语义章节化** | 1. **DashScope ASR (`CascadingAsrClient`)**：通过 **PyAV (`av`)** 免外部 `ffmpeg` 提取 16kHz 单声道 WAV 并探测时长（无音轨返回 `silent_video`），经阿里云百炼 `getPolicy` 上传临时 OSS 并轮询 `paraformer-v2` 获取毫秒级字幕（上限 950MB WAV）；<br>2. **TextTiling 语义切分 (`V1SemanticChapterizer`)**：超 60 段字幕按时间轴均匀采样至最多 150 段，结合词法/向量相似度波谷与过渡词正则切分为 2~8 章，调用 LLM 生成标题/提要/知识点并强制时间轴单调全覆盖；仅当 `index_immediately=True` 时才写入知识库 | [asr_provider.py](../ai-tutor-service/app/providers/asr_provider.py)、[chapterizer.py](../ai-tutor-service/app/strategies/v1_default/chapterizer.py) |
| **课程隔离 Qdrant 混合检索引擎** | 支持本地嵌入式 Qdrant（`.ai_runtime_data/qdrant_data/`，开启 SQLite WAL）或远端 `QDRANT_URL`，元数据落盘 `knowledge_index.db`。文档按 380 字符（重叠 60）语义分块；同时写入 `dense`（Cosine 稠密向量）与 `sparse`（`blake2b` 哈希 + 亚线性 TF + 词性权重）；查询按 `course_id` 物理过滤并融合 `0.58 * dense + 0.42 * lexical`，支持 `chapter_id` (+0.14)、`video_id` (+0.08) 与 `teacher_qa` (+0.12) 上下文提权 | [vector_store.py](../ai-tutor-service/app/services/vector_store.py)、[text_utils.py](../ai-tutor-service/app/core/text_utils.py) |
| **RAG 助教问答、流式生成与护栏** | 支持同步与 `/v1/tutor/replies/stream` SSE 流式；前置输入+最近 6 轮历史敏感词与课程 `forbidden_topics` 拦截；短问句/指代词自动触发历史锚点二次检索融合；命中管理员纠偏样本池（`corrected`/`synced_eval`，相似度 ≥0.28）自动注入权威参考；低置信度（`< 0.28`）在严格模式下返回 `needs_teacher_review=True`；流式输出采用滑动窗口 holdback 实时脱敏 | [rag_engine.py](../ai-tutor-service/app/strategies/v1_default/rag_engine.py) |
| **智能出题、推荐与提问聚类** | 1. **出题 (`V1KnowledgeQuizGenerator`)**：支持 `teacher_bank` / `chapter_practice` / `personalized_diagnostic`（无学习历史报 `NO_LEARNING_HISTORY`），检索最多 6 个锚定片段生成单选/多选/判断并校验 Schema；<br>2. **推荐 (`V1RuleSimilarityRecommender`)**：基础分 0.50 + 薄弱点匹配（最高 +0.40）+ 近期提问匹配（最高 +0.30）+ 未完成加权（+0.15 / 已完成 -0.20）；<br>3. **聚类 (`V1QuestionHotspotClusterer`)**：消解追问指代后优先由 LLM 批量归纳（上限 40 条），异常时回退已知知识点匹配与词法短语提取 | [quiz_generator.py](../ai-tutor-service/app/strategies/v1_default/quiz_generator.py)、[recommender.py](../ai-tutor-service/app/strategies/v1_default/recommender.py)、[question_clusterer.py](../ai-tutor-service/app/strategies/v1_default/question_clusterer.py) |
| **遥测、纠偏样本池与加密热配置** | `ops_telemetry.db` 记录每次推理耗时、Token 与估算费用；`runtime_kv` 使用由 `AI_OPS_KEY` 派生的 **Fernet** 密钥加密存储模型网关敏感配置，支持重启自动恢复与管理端在线热更新 | [telemetry_store.py](../ai-tutor-service/app/services/telemetry_store.py) |

---

## 四、学生端功能技术拆解

| 功能模块 | 前端实现 (`platform-frontend`) | 后端实现 (`platform-backend`) | 关键源码位置 |
| :--- | :--- | :--- | :--- |
| **认证、注册与通知中心** | `LoginView.vue` 登录/自助注册；`AppShell.vue` 顶部通知中心（未读角标、单条/一键已读）、工单弹窗、修改密码、多公告轮播 | Argon2id 密码校验、HS256 JWT (12h Access / 14d Refresh)、滑动窗口限流、`UserNotification` 站内通知 | [security.py](../platform-backend/app/core/security.py)、[auth.js](../platform-frontend/src/stores/auth.js)、[AppShell.vue](../platform-frontend/src/components/AppShell.vue) |
| **课程目录、选课与个人仪表盘** | `StudentCatalogView.vue` 分类标签/关键词/精选检索与服务端分页；`StudentHubView.vue` 4 宫格 KPI、学习建议卡片与 **640×180 SVG 成绩曲线** | `Course` 状态/精选过滤、`Enrollment` 幂等选课、`LearningEvent` 时长/打卡聚合及调用 AI 推荐接口 | [StudentCatalogView.vue](../platform-frontend/src/views/student/StudentCatalogView.vue)、[StudentHubView.vue](../platform-frontend/src/views/student/StudentHubView.vue)、[study.py](../platform-backend/app/services/student/study.py) |
| **视频播放、提纲、文字稿与笔记** | `VideoChapterPlayer.vue`：HTML5 `<video>`（0.75x~2.0x 倍速、章节进度条刻度、无媒体源计时阅读模式）、15s 学习心跳与快进/回看上报、可搜索文字稿跳秒、时间戳笔记与重点书签 CRUD | `GET /api/v1/videos/{id}/playback` 签发限时签名媒体 URL 并严格校验 `outline_status == "published"`；`/media/*` 支持 HTTP `206` 范围流；`VideoNote` 按时间戳持久化 | [VideoChapterPlayer.vue](../platform-frontend/src/components/VideoChapterPlayer.vue)、[media.py](../platform-backend/app/api/v1/media.py) |
| **SSE 流式 AI 助教与引用溯源** | `AiTutorPanel.vue`：多会话线程管理、收藏视图切换、SSE 流式打字机（支持中断与同步回退）、`marked + katex + DOMPurify`（带 200 条 LRU 缓存）渲染公式与代码、点击视频出处跨视频跳秒/点击讲义出处展开高亮片段、点赞/点踩/举报/收藏 | `TutorThread` / `TutorMessage` 持久化、注入 `CourseTutorConfig`、流式代理 AI `/v1/tutor/replies/stream`（写锁先释放再流式）、低置信度入 `UnansweredQuestion`、点踩/举报入 `QualitySample` 并同步 AI | [AiTutorPanel.vue](../platform-frontend/src/components/AiTutorPanel.vue)、[markdown.js](../platform-frontend/src/utils/markdown.js)、[tutor.py](../platform-backend/app/services/student/tutor.py) |
| **自测、个性化诊断与教师组卷考试** | `CourseStudyView.vue` + `QuizRunnerModal.vue`：承载章节练习、个性化测验、错题重练与教师限时组卷考试（倒计时、交卷原位解析、跳回关联章节） | `QuizSession` 支持 4 种类型；考前剥离答案；交卷采用线程锁 + 原子条件更新防并发重交；自动批改并更新 `WrongQuestionRecord` | [QuizRunnerModal.vue](../platform-frontend/src/components/QuizRunnerModal.vue)、[assessments.py](../platform-backend/app/services/student/assessments.py) |
| **错题本管理** | `WrongBookView.vue`：按课程/知识点检索、仅看未掌握过滤、在线保存复盘笔记、一键发起错题重练、跳回视频章节 | `WrongQuestionRecord` 按知识点+题干幂等累加 `wrong_count`，重练答对自动标记 `is_mastered=True` | [WrongBookView.vue](../platform-frontend/src/views/student/WrongBookView.vue) |

---

## 五、教师端功能技术拆解

| 功能模块 | 所用具体技术与实现方式 | 关键源码位置 |
| :--- | :--- | :--- |
| **课程管理、班级与花名册导入** | 课程草稿/提审/结课/归档生命周期、封面上传（≤10MB）、教学班级 CRUD；支持文本或 **`.xlsx`/`.csv`** 批量导入学生并自动建号分班 | [CourseResourcesPanel.vue](../platform-frontend/src/views/teacher/panels/CourseResourcesPanel.vue)、[CourseRosterSection.vue](../platform-frontend/src/views/teacher/components/CourseRosterSection.vue)、[courses.py](../platform-backend/app/services/teacher/courses.py) |
| **视频分片断点续传与文档多格式解析** | 1. **分片上传 (`CourseVideoBatchUploader.vue`)**：文件 `>5MB` 自动分片（2MB/4MB/16MB），`ChunkUploadSession` 持久化已收分片，`sessionStorage` 断点续传 + 最多 6 次指数退避重试 + 断网重连自动续传，合并后 PyAV 探测时长并触发 AI 章节化；<br>2. **文档解析 (`file_parser_service.py`)**：PDF 优先 `PyMuPDF + pymupdf4llm` 提取 Markdown（失败回退 `pypdf`），对 `<15` 字符扫描页经 HTTP 调用 AI 服务 `/v1/ocr/extractions`（150 DPI，≤20 页/批）；支持 `PPTX`（含备注）、`DOCX`、`MD/TXT/CSV`、`SRT/VTT` | [CourseVideoBatchUploader.vue](../platform-frontend/src/views/teacher/components/CourseVideoBatchUploader.vue)、[file_parser_service.py](../platform-backend/app/services/file_parser_service.py)、[media_and_outlines.py](../platform-backend/app/services/teacher/media_and_outlines.py) |
| **AI 提纲人工校准与版本发布** | 3 秒轮询/Webhook 同步 AI 章节任务；前端支持拖拽排序、增删、中点二分拆分、合并、单章 AI 重生成；每次保存生成不可变 `OutlineVersion` 快照，点击发布后先同步章节转写切片至 AI 知识库再向学生端解锁 | [OutlineCalibrationPanel.vue](../platform-frontend/src/views/teacher/panels/OutlineCalibrationPanel.vue) |
| **题库审核与正式组卷 (`TeacherExamPanel`)** | AI 批量出题默认入库 `pending_review`，支持人工编辑/采纳/淘汰及手动录入；教师从 `approved` 题库勾选组建 `CourseExam`，配置考试时间窗、时长、最大作答次数与目标班级并发布 | [QuestionBankPanel.vue](../platform-frontend/src/views/teacher/panels/QuestionBankPanel.vue)、[TeacherExamPanel.vue](../platform-frontend/src/views/teacher/components/TeacherExamPanel.vue)、[assessments.py](../platform-backend/app/services/teacher/assessments.py) |
| **收件箱回流、助教策略与学情看板** | 未解答收件箱作答后一键写入 `teacher_qa_{id}` 进向量库并可选置顶 `CourseFaq`；配置课程级严格模式/超纲开关/语气/禁答词；学情看板汇总薄弱知识点、分数分布、单题正确率、AI 提问热点聚类及 **60 秒分桶观看热力图** | [TeacherOpsAnalyticsPanel.vue](../platform-frontend/src/views/teacher/panels/TeacherOpsAnalyticsPanel.vue)、[inbox_and_analytics.py](../platform-backend/app/services/teacher/inbox_and_analytics.py) |

---

## 六、管理端（七个功能面板 / 六大治理域）技术拆解

| 管理域 / 前端面板 | 所用具体技术与实现方式 | 关键源码位置 |
| :--- | :--- | :--- |
| **域 1：组织、用户与权限矩阵 (`AdminOrgUsersPanel`)** | `Organization` 邻接表树形 CRUD（删除节点成员自动上移父节点）；用户 CRUD、`.xlsx/.csv` 批量导入、教师资质审核（通过/驳回并自动发站内通知）；`AdminOrgTreeAndAssign` 批量分班；`AdminPermissionsMatrix` 动态配置三角色 19 项权限（锁定管理员核心治理权防误锁） | [AdminOrgUsersPanel.vue](../platform-frontend/src/views/admin/panels/AdminOrgUsersPanel.vue)、[org_and_users.py](../platform-backend/app/services/admin/org_and_users.py) |
| **域 2：课程治理与合规下架 (`AdminCourseGovPanel`)** | 课程分类 CRUD 与排序可见性控制；课程审核上架/驳回/下架/加精、存储配额与有效期设置、一键归档过期课程；资源抽屉支持特权签名预览视频与讲义正文，合规下架时同步清理 AI 向量切片 | [AdminCourseGovPanel.vue](../platform-frontend/src/views/admin/panels/AdminCourseGovPanel.vue)、[course_governance.py](../platform-backend/app/services/admin/course_governance.py) |
| **域 3：AI 生产监控台 (`AdminAiOpsPanel`)** | 经 `AiServiceClient` 携带 `X-Ops-Key` 代理调用 `/v1/ops/*`：筛选异步作业队列并重试失败任务、聚合本地课程与 AI 知识库索引健康度并一键重建、展示各能力调用量/平均延迟/Token/估算成本 | [AdminAiOpsPanel.vue](../platform-frontend/src/views/admin/panels/AdminAiOpsPanel.vue)、[ai_ops_and_quality.py](../platform-backend/app/services/admin/ai_ops_and_quality.py) |
| **域 4：AI 质量抽检与网关热配置 (`AdminAiQualityPanel`, `AdminAiSettingsPanel`)** | 按比例随机抽取问答/提纲/试题生成抽检候选，处置样本（`corrected` 同步 AI 纠偏池、`blocked` 联动屏蔽学生端原消息）；在线配置百炼/OpenAI 网关地址、密钥、模型、置信度阈值、角色限流配额与双向敏感词 | [AdminAiQualityPanel.vue](../platform-frontend/src/views/admin/panels/AdminAiQualityPanel.vue)、[AdminAiSettingsPanel.vue](../platform-frontend/src/views/admin/panels/AdminAiSettingsPanel.vue) |
| **域 5：平台总览与报表导出 (`AdminOverviewPanel`)** | 聚合全平台活跃度、AI 问答与测验完成率、热门/AI 活跃/弃学风险课程排行及进度 `<20%` 学生预警名单；支持多条件导出防公式注入的 **`.csv`（UTF-8 BOM）** 与 **`.xlsx`** 报表 | [AdminOverviewPanel.vue](../platform-frontend/src/views/admin/panels/AdminOverviewPanel.vue)、[overview_and_reports.py](../platform-backend/app/services/admin/overview_and_reports.py)、[xlsx_service.py](../platform-backend/app/services/xlsx_service.py) |
| **域 6：系统运营与审计 (`AdminSystemOpsPanel`)** | 角色定向公告 CRUD、工单分派与办结通知、全量关键写操作 `AuditLog` 多维检索，以及实时探查后端运行时长、数据库延迟、存储磁盘占用与 AI 服务健康的系统状态面板 | [AdminSystemOpsPanel.vue](../platform-frontend/src/views/admin/panels/AdminSystemOpsPanel.vue)、[system_ops.py](../platform-backend/app/services/admin/system_ops.py) |
