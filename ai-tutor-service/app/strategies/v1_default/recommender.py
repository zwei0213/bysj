import asyncio
from collections import OrderedDict
import hashlib
import logging
import time
from typing import Any
from app.core.config import settings
from app.core.errors import AppError
from app.core.text_utils import lexical_cosine_similarity
from app.providers.embedding_provider import cosine_similarity, embedding_client
from app.services.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)
_EMBED_CACHE_MAX = 512
_EMBED_CACHE: OrderedDict[str, list[float]] = OrderedDict()
_RECOMMEND_EMBED_TIMEOUT_SEC = 2.5


def _embed_cache_key(model_name: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
    return f"{model_name}:{digest}"


def _compute_text_similarity(
    query: str,
    full_text: str,
    topics: list[str],
    dense_map: dict[str, list[float]],
) -> float:
    """结合精确知识点命中、中英文词法余弦相似度与（可选）高维语义向量余弦相似度计算综合匹配度。"""
    q_clean = query.strip()
    if not q_clean:
        return 0.0
    q_low = q_clean.lower()
    for tp in topics:
        if tp and tp.lower() == q_low:
            return 1.0

    best_lex = lexical_cosine_similarity(q_clean, full_text, boost_substring=True)
    for tp in topics:
        if tp:
            best_lex = max(best_lex, lexical_cosine_similarity(q_clean, tp, boost_substring=True))

    dense_sim = 0.0
    q_vec = dense_map.get(q_clean)
    c_vec = dense_map.get(full_text)
    if q_vec and c_vec:
        dense_sim = cosine_similarity(q_vec, c_vec)

    return round(min(1.0, max(best_lex, dense_sim)), 4)


def _match_best_signal(
    signals: list[str],
    full_text: str,
    topics: list[str],
    dense_map: dict[str, list[float]],
) -> tuple[str, float]:
    best_signal = ""
    best_sim = 0.0
    for sig in signals:
        sim = _compute_text_similarity(sig, full_text, topics, dense_map)
        if sim > best_sim:
            best_sim = sim
            best_signal = sig
    return best_signal, best_sim


class V1RuleSimilarityRecommender:
    """
    V1 个性化学习内容推荐策略（规则引擎 + 中英文分词余弦相似度 + 可选稠密语义向量相似度）：
    无状态接收工程端提供的候选章节/资料及学生近期错题、自然语言提问与观看完成度，输出带可解释理由的推荐列表。
    """

    strategy_name = "v1_rule_and_topic_similarity"

    async def recommend(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        course_id: str = payload.get("course_id", "global")
        candidates: list[dict[str, Any]] = payload.get("candidate_items") or []
        history: dict[str, Any] = payload.get("learner_history") or {}
        top_k: int = max(1, min(10, int(payload.get("top_k") or 4)))

        completed_ids = set(history.get("completed_item_ids") or [])
        weak_points = [str(w).strip() for w in (history.get("weak_knowledge_points") or []) if str(w).strip()]
        asked_keywords = [str(q).strip() for q in (history.get("recent_asked_topics") or []) if str(q).strip()]

        cand_texts: list[tuple[dict[str, Any], list[str], str]] = []
        for item in candidates:
            title = str(item.get("title") or "未命名学习单元")
            topics = [str(t).strip() for t in (item.get("knowledge_points") or []) if str(t).strip()]
            summary = str(item.get("summary") or "").strip()
            full_text = " ".join(part for part in (title, *topics, summary) if part)
            cand_texts.append((item, topics, full_text))

        dense_map: dict[str, list[float]] = {}
        used_dense = False
        is_degraded = False
        emb_kwargs = embedding_client._resolve_litellm_embedding_kwargs()
        if (weak_points or asked_keywords) and cand_texts and emb_kwargs:
            model_key = str(emb_kwargs.get("model") or settings.openai_embedding_model or "default")
            unique_texts = list(
                dict.fromkeys(
                    [*weak_points, *asked_keywords, *(full for _, _, full in cand_texts if full)]
                )
            )
            missing_texts: list[str] = []
            for txt in unique_texts:
                ck = _embed_cache_key(model_key, txt)
                cached_vec = _EMBED_CACHE.get(ck)
                if cached_vec is not None:
                    _EMBED_CACHE.move_to_end(ck)
                    dense_map[txt] = cached_vec
                else:
                    missing_texts.append(txt)

            if missing_texts:
                try:
                    vecs, emb_degraded = await asyncio.wait_for(
                        embedding_client.embed_texts_with_status_async(missing_texts),
                        timeout=_RECOMMEND_EMBED_TIMEOUT_SEC,
                    )
                    if len(vecs) == len(missing_texts):
                        for txt, vec in zip(missing_texts, vecs):
                            ck = _embed_cache_key(model_key, txt)
                            _EMBED_CACHE[ck] = vec
                            _EMBED_CACHE.move_to_end(ck)
                            if len(_EMBED_CACHE) > _EMBED_CACHE_MAX:
                                _EMBED_CACHE.popitem(last=False)
                            dense_map[txt] = vec
                        used_dense = True
                        is_degraded = bool(emb_degraded)
                    else:
                        is_degraded = True
                except (asyncio.TimeoutError, AppError, Exception) as exc:
                    logger.warning("Recommendation dense embedding fallback triggered: %s", exc)
                    is_degraded = True
            else:
                used_dense = True

        scored: list[dict[str, Any]] = []
        for idx, (item, item_topics, full_text) in enumerate(cand_texts):
            item_id = item.get("item_id", f"item_{idx}")
            title = item.get("title", "未命名学习单元")
            item_type = item.get("item_type", "chapter")

            score = 0.50
            reasons: list[str] = []

            # 规则 1：错题本薄弱知识点相似度加权
            best_weak, best_weak_sim = _match_best_signal(weak_points, full_text, item_topics, dense_map)
            weak_hit = best_weak_sim >= 0.18
            if weak_hit:
                score += min(0.40, 0.18 + best_weak_sim * 0.25)
                reasons.append(f"针对您近期测验薄弱知识点「{best_weak}」进行定向巩固（匹配度 {int(round(best_weak_sim * 100))}%）")

            # 规则 2：近期向 AI 助教自然语言提问的主题词法/语义相似度加权
            best_ask, best_ask_sim = _match_best_signal(asked_keywords, full_text, item_topics, dense_map)
            ask_hit = best_ask_sim >= 0.14
            if ask_hit:
                score += min(0.30, 0.12 + best_ask_sim * 0.24)
                preview_q = best_ask[:16] + ("…" if len(best_ask) > 16 else "")
                reasons.append(f"与您近期向助教提问的「{preview_q}」高度关联（匹配度 {int(round(best_ask_sim * 100))}%）")

            # 规则 3：尚未完成的核心章节按课程推进顺序推荐
            if item_id not in completed_ids:
                score += 0.15
                if not reasons:
                    reasons.append("衔接当前学习进度，建议按课程脉络继续推进")
            else:
                score -= 0.20
                if not reasons:
                    reasons.append("温故知新：巩固已学重点单元")

            priority_tag = "薄弱点攻坚" if weak_hit else ("疑问延伸" if ask_hit else "进度衔接")
            scored.append({
                "item_id": item_id,
                "item_type": item_type,
                "course_id": item.get("course_id", course_id),
                "video_id": item.get("video_id"),
                "chapter_id": item.get("chapter_id"),
                "document_id": item.get("document_id"),
                "start_sec": item.get("start_sec"),
                "title": title,
                "score": round(min(0.99, max(0.1, score)), 3),
                "priority_tag": priority_tag,
                "reason": "；".join(reasons[:2]),
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        telemetry_store.record_usage(
            capability="content_recommendation",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=max(10, len(candidates) * 15),
            completion_tokens=max(10, top_k * 20),
            provider="dense-vector+rule-similarity" if used_dense else "lexical-cosine+rule-similarity",
            degraded=is_degraded,
        )

        return {
            "strategy_used": self.strategy_name,
            "degraded": is_degraded,
            "items": scored[:top_k],
        }
