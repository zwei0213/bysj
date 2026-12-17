# 智能学习平台 AI 助教服务 (v1.0) —— 算法架构与策略基线说明

> **说明**：随着平台切换为全面真实云端推理（`litellm` OpenAI 兼容网关 + 阿里云百炼 DashScope ASR/OCR + Qdrant 混合检索），原离线 64 维确定性基准脚本已从仓库移除。本文档记录当前代码库中 `ai-tutor-service` V1.0 五大策略模块与检索/护栏系统的真实实现参数与演进机制。

---

## 一、核心推理与检索基础设施

| 模块 | 当前技术实现 | 关键参数与源码位置 |
| :--- | :--- | :--- |
| **LLM 推理网关** | `litellm.acompletion`（`AI_PROVIDER=openai`） | 默认模型 `qwen-plus`；默认超时 `300.0s`；支持流式 `reasoning_content` 思考阶段与结构化 JSON 输出校验；未配置 Key 显式返回 `400 AI_API_NOT_CONFIGURED`（[llm_provider.py](../ai-tutor-service/app/providers/llm_provider.py)） |
| **向量嵌入网关** | `litellm.aembedding` | 默认模型 `text-embedding-v4`；单批 `10` 条（适配 DashScope 上限），并发信号量 `4`，超时 `20.0s`（[embedding_provider.py](../ai-tutor-service/app/providers/embedding_provider.py)） |
| **云端语音识别 (ASR)** | PyAV 提取 16kHz 单声道 WAV + DashScope `paraformer-v2` | 仅支持 `ASR_PROVIDER=dashscope`；无音轨视频降级为 `silent_video`；WAV 上限 `950 MB`；轮询超时 `300.0s`（[asr_provider.py](../ai-tutor-service/app/providers/asr_provider.py)） |
| **视觉 OCR** | `qwen-vl-ocr` 多模态提取 | 接收最多 30 张图像（Base64 ≤10MB 或公网 URL），并发信号量 `3`；业务后端针对 PDF 扫描页通过 `/v1/ocr/extractions` 交由 AI 服务识别（[ocr.py](../ai-tutor-service/app/api/v1/ocr.py)） |
| **课程隔离混合向量库** | Qdrant（嵌入式本地或远端集群）+ SQLite WAL 元数据 | 集合按 `{prefix}_{dim}d` 命名；切块 `max_chars=380, overlap=60`；同时索引 `dense` (Cosine) 与 `sparse` (`blake2b` 哈希 + 亚线性 TF + 词性权重)（[vector_store.py](../ai-tutor-service/app/services/vector_store.py)） |

---

## 二、V1.0 五大策略实现与关键阈值

### 1. 视频语义章节化 (`V1SemanticChapterizer`)
- **输入优先级**：已传入 `transcript_segments` -> `raw_transcript_text` -> `media_url` 调用 DashScope ASR。
- **长视频时间轴采样**：超过 `60` 段字幕时均匀采样至最多 `150` 段，覆盖 `0..duration_sec`。
- **TextTiling 语义波谷切分**：结合局部窗口相似度波谷与过渡词正则生成 `2~8` 个语义组块，经 LLM 提炼标题、摘要与知识点，并强制时间轴单调递增全覆盖。
- **Human-in-the-Loop 隔离**：默认 `index_immediately=False`，草稿章节转写不提前进入课程知识库，待教师在工作台校准并发布后同步入库。
- **源码**：[chapterizer.py](../ai-tutor-service/app/strategies/v1_default/chapterizer.py)

### 2. 课程隔离混合 RAG 助教 (`V1CourseRagEngine`)
- **双向安全护栏**：前置校验当前提问及最近 6 轮用户历史是否命中全局 `safety_filter.blocked_keywords` 或课程级 `forbidden_topics`；流式输出通过滑动窗口 holdback 实时脱敏。
- **混合检索与上下文提权**：当 `active_dim > 64` 且存在稠密向量时，融合得分 `0.58 * dense_sim + 0.42 * lexical_sim`；命中当前 `chapter_id` 加 `+0.14`、当前 `video_id` 加 `+0.08`、`teacher_qa` 教师回流问答加 `+0.12`。
- **多轮指代消解**：当问句长度 `<= 18` 或命中指代词正则时，自动结合上一轮实体问答构建锚点二次检索并合并 Top-3（锚点分权重 `0.98`）。
- **人工纠偏闭环与低置信度分流**：自动检索管理员纠偏样本池（`corrected` / `synced_eval`，词法相似度 `>= 0.28`）作为最高优先级参考；默认置信度阈值 `0.28`，严格模式下低于阈值返回 `needs_teacher_review=True` 触发教师收件箱流转。
- **源码**：[rag_engine.py](../ai-tutor-service/app/strategies/v1_default/rag_engine.py)

### 3. 智能结构化出题 (`V1KnowledgeQuizGenerator`)
- **三大模式**：`teacher_bank`（教师题库）、`chapter_practice`（章节自测）、`personalized_diagnostic`（个性化诊断，无学习历史返回 `400 NO_LEARNING_HISTORY`）。
- **知识锚定与校验**：从课程知识库筛选最多 `6` 个高相关片段（每段截断 300 字符）注入 Prompt，生成 `single_choice`、`multiple_choice`、`true_false` 题目并执行严格 JSON Schema、选项、答案与安全脱敏校验。
- **源码**：[quiz_generator.py](../ai-tutor-service/app/strategies/v1_default/quiz_generator.py)

### 4. 个性化学习推荐 (`V1RuleSimilarityRecommender`)
- **可解释多因子评分**：基于词法相似度（及可选稠密向量相似度），基础分 `0.50`，命中薄弱知识点（`sim >= 0.18`）最高加 `+0.40`（标记“薄弱点攻坚”），命中近期提问（`sim >= 0.14`）最高加 `+0.30`（标记“疑问延伸”），未完成加 `+0.15` / 已完成减 `-0.20`，输出 Top-K（默认 4）推荐及中文解释理由。
- **源码**：[recommender.py](../ai-tutor-service/app/strategies/v1_default/recommender.py)

### 5. 学情提问热点聚类 (`V1QuestionHotspotClusterer`)
- **混合聚类链路**：先将追问句还原至上下文问题/章节标题，若 LLM 可用则批量归纳最多 `40` 条提问；异常时自动回退至已知知识点匹配（`lexical_cosine_similarity >= 0.28`）与中英文术语提取，输出按提问数与未解答数排序的 Top-8 盲区簇。
- **源码**：[question_clusterer.py](../ai-tutor-service/app/strategies/v1_default/question_clusterer.py)

---

## 三、V2 策略演进接口

[registry.py](../ai-tutor-service/app/strategies/registry.py) 已预留 `enable_v2_harness`、`enable_v2_personalization`、`enable_v2_rsi` 三个特性开关（可通过 `PATCH /v1/ops/runtime-config` 或管理端在线切换）。后续新增 `v2_*` 策略时，实现 [interfaces.py](../ai-tutor-service/app/strategies/interfaces.py) 对应 `Protocol` 并在 `StrategyRegistry` 中按开关分发即可，无需修改路由层或业务后端契约。
