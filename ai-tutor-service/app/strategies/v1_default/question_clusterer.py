from collections import defaultdict
import logging
import re
import time
from typing import Any
from app.core.errors import AppError
from app.core.text_utils import lexical_cosine_similarity
from app.providers.llm_provider import llm_client
from app.services.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)

_FOLLOWUP_RE = re.compile(
    r"^(用更通俗的方式讲一遍|举个例子|请提炼刚才|请针对刚才|通俗解释|举例说明|总结要点|再讲一遍|继续|详细说说)"
)
_READING_WRAPPER_RE = re.compile(r"^我在(?:阅读|学习|观看|复习)[「《]([^」》]+)[」》][^：:]*[：:]?\s*(.*)$")
_META_NOISE_RE = re.compile(
    r"^(我在阅读|请提炼|请针对|刚才回|用更通俗|举个例子|课程综合概念|有个问题|请帮我|解释一下)$"
)
_STRIP_PHRASES = (
    "我在阅读",
    "有个问题",
    "时看到",
    "请结合讲义",
    "帮我解释",
    "请提炼",
    "请针对",
    "刚才回答",
    "刚才的",
    "核心要点",
    "具体例子",
    "用更通俗的方式讲一遍",
    "用更通俗",
    "方式讲一遍",
    "举个例子",
    "请问一下",
    "请问",
    "什么是",
    "什么叫",
    "怎么理解",
    "为什么",
    "怎么",
    "如何",
    "解释一下",
    "讲解一下",
    "讲解",
    "老师",
    "助教",
    "这个",
    "那个",
    "这里",
    "意思",
    "可以",
    "能不能",
    "一下",
)


def _strip_meta_wrapper(text: str) -> tuple[str, str]:
    """剥离前端选段提问套话，返回 (净化后问题正文, 引用标题)。"""
    raw = (text or "").strip()
    quoted = ""
    m = _READING_WRAPPER_RE.match(raw)
    if m:
        quoted = m.group(1).strip()
        raw = m.group(2).strip()
    return raw, quoted


def _is_meta_noise(label: str) -> bool:
    s = (label or "").strip()
    if len(s) < 2:
        return True
    if _META_NOISE_RE.match(s) or _FOLLOWUP_RE.match(s):
        return True
    return any(tok in s for tok in ("我在阅读", "刚才回", "刚才的", "更通俗", "举个例", "提炼"))


class V1QuestionHotspotClusterer:
    """
    V1 学情看板提问热点聚类策略：
    - 识别追问短语（如“用更通俗的方式讲一遍”“请提炼刚才回答…”）并回溯同会话前置实体提问；
    - 剥离选段阅读模板套话，优先对齐课程知识点、已发布章节标题及讲义/大纲核心概念；
    - 配置了大模型时通过单次结构化归类提炼 2-8 字学科盲区主题，未配置时回退至词法相似度+领域词提取。
    """

    strategy_name = "v1_keyword_semantic_clusterer"

    async def cluster_questions(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        course_id: str = payload.get("course_id", "unknown")
        questions: list[dict[str, Any]] = payload.get("questions") or []
        known_topics: list[str] = [str(t).strip() for t in (payload.get("known_knowledge_points") or []) if str(t).strip()]

        normalized_items: list[dict[str, Any]] = []
        for idx, q in enumerate(questions):
            raw_text = str(q.get("question", "")).strip()
            if not raw_text:
                continue
            ctx_q = str(q.get("context_question") or "").strip()
            ch_title = str(q.get("chapter_title") or "").strip()
            is_followup = bool(_FOLLOWUP_RE.search(raw_text))

            source_text = (ctx_q or ch_title) if is_followup else raw_text
            if not source_text:
                continue
            body_text, quoted_title = _strip_meta_wrapper(source_text)
            normalized_items.append({
                "idx": idx,
                "raw": q,
                "raw_text": raw_text,
                "is_followup": is_followup,
                "body_text": body_text,
                "quoted_title": quoted_title,
                "chapter_title": ch_title,
                "effective_text": f"{body_text} {quoted_title}".strip() or ch_title,
            })

        llm_labels: dict[int, str] = {}
        llm_degraded = False
        if normalized_items and llm_client._resolve_litellm_params():
            llm_labels, llm_degraded = await self._classify_with_llm(normalized_items, known_topics)

        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in normalized_items:
            assigned = llm_labels.get(item["idx"])
            if not assigned:
                assigned = self._match_known_topic(item["effective_text"], known_topics)
            if not assigned:
                assigned = self._extract_topic_label(
                    item["body_text"],
                    quoted_title=item["quoted_title"],
                    chapter_title=item["chapter_title"],
                )
            buckets[assigned].append(item)

        clusters: list[dict[str, Any]] = []
        for topic, grouped in buckets.items():
            raw_items = [g["raw"] for g in grouped]
            confidences = [
                float(i["confidence"]) if i.get("confidence") is not None else 0.8
                for i in raw_items
            ]
            unanswered = sum(1 for i in raw_items if i.get("needs_teacher_review"))
            avg_conf = round(sum(confidences) / len(confidences), 2) if confidences else 0.8
            substantive_samples = [
                g["raw_text"] for g in grouped if not g["is_followup"]
            ] or [g["raw_text"] for g in grouped]
            clusters.append({
                "topic_label": topic,
                "question_count": len(grouped),
                "avg_confidence": avg_conf,
                "unanswered_count": unanswered,
                "sample_questions": substantive_samples[:3],
                "teaching_suggestion": (
                    f"学生围绕「{topic}」提问密集且存在低置信度样本，建议补充课堂案例或将典型解答置顶至课程 FAQ。"
                    if unanswered > 0 or avg_conf < 0.65
                    else f"学生对「{topic}」关注度较高，可在阶段测验中检验实际掌握深度。"
                ),
            })

        clusters.sort(key=lambda c: (c["question_count"], c["unanswered_count"]), reverse=True)
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        telemetry_store.record_usage(
            capability="question_hotspot_clustering",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=max(10, len(questions) * 12),
            completion_tokens=max(10, len(clusters) * 16),
            provider="llm-topic-clusterer" if llm_labels else "local-clusterer",
            degraded=llm_degraded,
        )

        return {
            "strategy_used": self.strategy_name,
            "degraded": llm_degraded,
            "clusters": clusters[:8],
        }

    async def _classify_with_llm(
        self,
        items: list[dict[str, Any]],
        known_topics: list[str],
    ) -> tuple[dict[int, str], bool]:
        """利用大模型批量为学生提问提炼干净的学科知识点标签（失败时回退本地聚类并标记 degraded）。"""
        payload_rows = [
            {
                "idx": it["idx"],
                "question": it["body_text"][:100] or it["effective_text"][:100],
                "reading_ref": it["quoted_title"][:40],
                "chapter": it["chapter_title"][:40],
            }
            for it in items[:40]
        ]
        try:
            parsed, llm_res = await llm_client.complete_json(
                system_prompt=(
                    "你是高校教研学情分析助手。请为每条学生提问提炼一个 2 到 8 个字的『核心学科知识点标签』用于教学盲区聚类。\n"
                    "严格要求：\n"
                    "1. 若『候选知识点库』中有匹配概念，优先直接复用其中的规范名称；否则提炼最核心的学科名词（如“中医学思维特征”“阴阳学说”“KV Cache”）。\n"
                    "2. 严禁输出任何操作套话或截断句，如“我在阅读”“请提炼”“请针对”“用更通俗”“举个例子”“刚才回答”“有个问题”。\n"
                    "3. 语义相同或同章节追问的问题请归并成完全一致的 `topic_label`。\n"
                    '4. 仅输出 JSON 数组：[{"idx": 0, "topic_label": "..."}]。'
                ),
                user_prompt=(
                    f"候选知识点库：{known_topics[:30]}\n"
                    f"待聚类学生提问：{payload_rows}"
                ),
            )
            if not isinstance(parsed, list):
                return {}, True
            out: dict[int, str] = {}
            for row in parsed:
                if not isinstance(row, dict) or "idx" not in row:
                    continue
                lbl = str(row.get("topic_label") or "").strip()[:14]
                try:
                    item_idx = int(row["idx"])
                except (TypeError, ValueError):
                    continue
                if lbl and not _is_meta_noise(lbl):
                    out[item_idx] = lbl
            return out, bool(llm_res.degraded)
        except (AppError, Exception) as exc:
            logger.warning("LLM question clustering fallback triggered: %s", exc)
            return {}, True

    @staticmethod
    def _match_known_topic(effective_text: str, known_topics: list[str]) -> str | None:
        if not effective_text or not known_topics:
            return None
        low = effective_text.lower()
        for tp in sorted(known_topics, key=len, reverse=True):
            if len(tp) >= 2 and tp.lower() in low:
                return tp
        best_tp: str | None = None
        best_sim = 0.0
        for tp in known_topics:
            sim = lexical_cosine_similarity(effective_text, tp, boost_substring=True)
            if sim > best_sim:
                best_sim = sim
                best_tp = tp
        return best_tp if best_sim >= 0.28 else None

    @staticmethod
    def _extract_topic_label(
        body_text: str,
        *,
        quoted_title: str = "",
        chapter_title: str = "",
    ) -> str:
        text = body_text or ""
        en_terms = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", text)
        if en_terms:
            return en_terms[0]

        cleaned = text
        for sw in _STRIP_PHRASES:
            cleaned = cleaned.replace(sw, " ")
        cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,12}", cleaned)
        for chunk in cjk_chunks:
            if not _is_meta_noise(chunk):
                return chunk[:10]

        for fallback in (quoted_title, chapter_title):
            fb = str(fallback or "").strip()
            if fb and not _is_meta_noise(fb):
                # 去掉类似 "道与理：" 前的过长副标后保留精简核心词
                core = re.split(r"[：:—\-]", fb)[-1].strip() or fb
                return (core if len(core) <= 10 else fb)[:10]
        return "课程综合概念"
