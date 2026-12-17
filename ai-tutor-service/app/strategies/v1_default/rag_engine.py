import asyncio
from collections.abc import AsyncIterator
import logging
import re
import time
from typing import Any
from app.core.config import settings
from app.core.errors import AppError
from app.providers.llm_provider import llm_client
from app.services.telemetry_store import telemetry_store
from app.services.vector_store import knowledge_store

logger = logging.getLogger(__name__)

_STRICT_MISS_ANSWER = (
    "在当前课程已发布的讲义与视频转写稿中，暂未检索到足够确切的依据来回答该问题。"
    "系统已自动将您的问题流转至授课教师的「未解答问题收件箱」，老师解答并回流知识库后我将第一时间掌握！"
)
_STRICT_MISS_PREFIX = "在当前课程已发布的讲义与视频转写稿中"
_CITATION_MARKER_RE = re.compile(r"\[(?:资料)?(\d+(?:\s*[,，]\s*\d+)*)\]")

_COREFERENCE_MARKERS = (
    "它",
    "这个",
    "那个",
    "这",
    "那",
    "上述",
    "上面",
    "刚才",
    "前文",
    "继续",
    "再讲",
    "讲一遍",
    "通俗",
    "展开",
    "举例",
    "例子",
    "区别",
    "为什么呢",
    "怎么推",
    "it",
    "this",
    "that",
    "they",
)


_TONE_LABELS = {
    "encouraging_academic": "严谨学术且鼓励引导，耐心剖析核心原理",
    "socratic": "苏格拉底启发式提问，先引导思考再总结要点",
    "strict": "简明严谨学术定义模式，直击核心概念与推导",
}


def _resolve_tone_instruction(raw_tone: Any) -> str:
    s = str(raw_tone or "encouraging_academic").strip() or "encouraging_academic"
    return _TONE_LABELS.get(s, s)


def _format_mmss(seconds: float | int | None) -> str:
    if seconds is None:
        return ""
    sec = max(0, int(seconds))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _extract_recent_history(raw_history: Any, max_turns: int = 6) -> list[dict[str, str]]:
    if not isinstance(raw_history, list):
        return []
    turns: list[dict[str, str]] = []
    for item in raw_history[-max_turns:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip().lower()
        if role not in ("user", "assistant"):
            role = "user"
        content = str(item.get("content") or "").strip()
        if content:
            turns.append({"role": role, "content": content})
    return turns


def _needs_history_disambiguation(question: str) -> bool:
    if len(question) <= 18:
        return True
    lowered = question.lower()
    return any(marker in lowered for marker in _COREFERENCE_MARKERS)


def _format_correction_block(corrected_refs: list[dict[str, Any]]) -> str:
    if not corrected_refs:
        return ""
    lines = [
        f"[纠偏标准{i + 1} | 匹配度 {ref['score']:.2f}]\n原相近提问：{ref['input_text']}\n教师/管理员核准标准答案：{ref['expected_correction']}"
        for i, ref in enumerate(corrected_refs)
    ]
    return "【已核准标准纠偏参考（优先级最高，回答同一或相近问题时必须优先遵循）】\n" + "\n\n".join(lines) + "\n\n"


def _citation_dedup_key(cit: dict[str, Any]) -> tuple[str, ...]:
    source_type = str(cit.get("source_type") or "")
    if source_type == "video_transcript":
        target_id = str(cit.get("video_id") or cit.get("source_id") or cit.get("title") or "")
        ts = cit.get("timestamp_sec")
        loc = f"ts:{int(ts)}" if ts is not None else f"ch:{cit.get('chapter_id') or cit.get('source_id') or cit.get('title') or ''}"
        return (source_type, target_id, loc)
    return (source_type, str(cit.get("source_id") or cit.get("title") or ""))


def _build_correction_citations(corrected_refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for ref in corrected_refs:
        clean_snippet, _ = telemetry_store.sanitize_output_text(ref["expected_correction"][:180])
        items.append(
            {
                "source_type": "correction",
                "source_id": ref["sample_id"],
                "title": "课程人工纠偏标准库",
                "snippet": clean_snippet,
                "video_id": None,
                "chapter_id": None,
                "timestamp_sec": None,
                "score": ref["score"],
            }
        )
    return items


def _resolve_cited_citations(
    answer_text: str,
    *,
    correction_citations: list[dict[str, Any]],
    hit_citations: list[tuple[int, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """根据回答中的 [1][2] 标注精确归因引用；若模型未输出编号则回退保留全部过阈值检索引用。"""
    referenced_nums: set[int] = set()
    for grp in _CITATION_MARKER_RE.findall(answer_text or ""):
        for part in re.split(r"[,，]", grp):
            part = part.strip()
            if part.isdigit():
                referenced_nums.add(int(part))

    valid_nums = {num for num, _ in hit_citations}
    matched_nums = referenced_nums & valid_nums
    selected_hits = (
        [cit for num, cit in hit_citations if num in matched_nums]
        if matched_nums
        else [cit for _, cit in hit_citations]
    )

    merged: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, ...]] = set()
    for cit in [*correction_citations, *selected_hits]:
        key = _citation_dedup_key(cit)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged.append(cit)
    return merged


class V1CourseRagEngine:
    """
    V1 经典课程级隔离 RAG 助教策略：
    - 双向内容安全过滤与输出敏感词强制脱敏（全局敏感词 + 教师课程禁答话题）；
    - 多轮对话历史（最近 6 轮）指代消解与上下文注入；
    - 结合“边看边问”视频秒级上下文加权检索；
    - 严格引用溯源（精确到哪份讲义或哪个视频第几分几秒）；
    - 低置信度问题：严格模式下自动置 `needs_teacher_review=True` 驱动教师收件箱；开放超纲模式下生成带明确标注的通识拓展解答。
    """

    strategy_name = "v1_course_isolated_rag"

    async def _retrieve_context_hits(
        self,
        *,
        course_id: str,
        question: str,
        history_turns: list[dict[str, str]],
        video_ctx: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        search_query = question
        anchor_context_q: str | None = None
        if history_turns and _needs_history_disambiguation(question):
            prev_user_qs = [
                m["content"]
                for m in reversed(history_turns)
                if m["role"] == "user" and m["content"] != question
            ]
            # 连续点击追问短语（如“用更通俗的方式讲一遍”后再点“举个例子”）时，优先回溯最近的实体问题以保持检索焦点
            generic_followups = {"用更通俗的方式讲一遍", "举个例子"}
            topic_q = next((q for q in prev_user_qs if q not in generic_followups), prev_user_qs[0] if prev_user_qs else "")
            prev_asst_msgs = [
                m["content"]
                for m in reversed(history_turns)
                if m["role"] == "assistant" and not m["content"].startswith(_STRICT_MISS_PREFIX)
            ]
            if topic_q:
                anchor_context_q = topic_q
                if prev_asst_msgs:
                    anchor_context_q = f"{anchor_context_q} {prev_asst_msgs[0][:140]}"
                search_query = f"{topic_q} {search_query}"

        if video_ctx and video_ctx.get("chapter_title"):
            search_query = f"{search_query} {video_ctx['chapter_title']}"

        ch_id = video_ctx.get("chapter_id") if video_ctx else None
        vid_id = video_ctx.get("video_id") if video_ctx else None
        hits = await knowledge_store.search_async(
            course_id,
            search_query,
            top_k=5,
            chapter_id=ch_id,
            video_id=vid_id,
        )
        if anchor_context_q:
            anchor_hits = await knowledge_store.search_async(
                course_id,
                anchor_context_q,
                top_k=5,
                chapter_id=ch_id,
                video_id=vid_id,
            )
            merged_by_id: dict[str, dict[str, Any]] = {h["chunk_id"]: dict(h) for h in hits}
            for ah in anchor_hits:
                cid = ah["chunk_id"]
                boosted = round(ah["score"] * 0.98, 4)
                if cid in merged_by_id:
                    if boosted > merged_by_id[cid]["score"]:
                        merged_by_id[cid]["score"] = boosted
                else:
                    copied = dict(ah)
                    copied["score"] = boosted
                    merged_by_id[cid] = copied
            hits = sorted(merged_by_id.values(), key=lambda x: x["score"], reverse=True)[:5]
        return hits

    def _prepare_rag_prompts(
        self,
        *,
        question: str,
        tone: str,
        hits: list[dict[str, Any]],
        top_score: float,
        threshold: float,
        corrected_refs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        correction_citations = _build_correction_citations(corrected_refs)
        seen_keys: set[tuple[str, ...]] = {_citation_dedup_key(c) for c in correction_citations}
        qualified_hits = (
            [h for h in hits if float(h.get("score", 0.0)) >= threshold]
            if (hits and top_score >= threshold)
            else []
        )
        deduped_hits: list[dict[str, Any]] = []
        hit_citations: list[tuple[int, dict[str, Any]]] = []
        for h in qualified_hits:
            clean_title, _ = telemetry_store.sanitize_output_text(h["title"])
            clean_snippet, _ = telemetry_store.sanitize_output_text(h["snippet"][:180])
            cit = {
                "source_type": h["source_type"],
                "source_id": h["source_id"],
                "title": clean_title,
                "snippet": clean_snippet,
                "video_id": h.get("video_id"),
                "chapter_id": h.get("chapter_id"),
                "timestamp_sec": h.get("timestamp_sec"),
                "score": h["score"],
            }
            key = _citation_dedup_key(cit)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            ref_idx = len(deduped_hits) + 1
            deduped_hits.append(h)
            hit_citations.append((ref_idx, cit))

        correction_block = _format_correction_block(corrected_refs)
        context_block = "\n\n".join(
            f"[{i + 1}] {h['title']}"
            + (f" @ {_format_mmss(h.get('timestamp_sec'))}" if h.get("timestamp_sec") is not None else "")
            + f"\n{h['snippet']}"
            for i, h in enumerate(deduped_hits)
        )
        correction_rule = (
            "若上方提供【已核准标准纠偏参考】，其中关于该问题或相近问题的结论具有最高优先级，必须优先依据其核心观点作答；"
            if corrected_refs
            else ""
        )
        sys_prompt = (
            f"你是本课程专属 AI 助教（语气风格：{tone}）。"
            f"{correction_rule}必须严格依据给定的课程资料作答。"
            "请条理清晰地解答，并在引用具体课程资料时于句末用方括号标注对应编号（如 [1]、[2]），不得编造未提供的编号。"
        )
        usr_prompt = (
            f"{correction_block}"
            + (f"课程参考片段：\n{context_block}\n\n" if context_block else "")
            + f"学生提问：{question}"
        )
        effective_score = max(top_score, corrected_refs[0]["score"] if corrected_refs else 0.0)
        return {
            "correction_citations": correction_citations,
            "hit_citations": hit_citations,
            "citations": [*correction_citations, *(cit for _, cit in hit_citations)],
            "sys_prompt": sys_prompt,
            "usr_prompt": usr_prompt,
            "confidence": round(min(0.98, max(0.55, effective_score + 0.25)), 3),
        }

    def _build_turn_generation_plan(
        self,
        *,
        course_id: str,
        question: str,
        policy: dict[str, Any],
        history_turns: list[dict[str, str]],
        hits: list[dict[str, Any]],
        started: float,
    ) -> dict[str, Any]:
        threshold = float(telemetry_store.get_runtime_config().get("confidence_threshold", 0.28))
        strict_only = bool(policy.get("strict_course_only", True)) and not bool(policy.get("allow_out_of_syllabus", False))
        tone = _resolve_tone_instruction(policy.get("tone"))
        top_score = hits[0]["score"] if hits else 0.0
        corrected_refs = telemetry_store.match_corrected_samples(
            course_id,
            question,
            sample_type="tutor_reply",
            top_k=2,
            min_similarity=0.28,
        )
        history_messages = [
            {"role": m["role"], "content": m["content"][:400]}
            for m in history_turns
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]

        if (not hits or top_score < threshold) and not corrected_refs:
            if strict_only:
                return {
                    "strict_miss_reply": self._build_strict_miss_reply(
                        course_id=course_id,
                        question=question,
                        top_score=top_score,
                        started=started,
                    )
                }
            return {
                "strict_miss_reply": None,
                "correction_citations": [],
                "hit_citations": [],
                "sys_prompt": (
                    f"你是本课程 AI 助教（语气风格：{tone}）。当前课程讲义未直接覆盖该问题，"
                    "允许结合学科通用原理严谨作答，但必须在回答中明确注明“该部分属于课程讲义外的拓展补充”。"
                    "请条理清晰地解答。"
                ),
                "usr_prompt": f"学生提问：{question}",
                "history_messages": history_messages,
                "confidence": round(max(0.52, min(0.78, top_score + 0.45)), 3),
            }

        prepared = self._prepare_rag_prompts(
            question=question,
            tone=tone,
            hits=hits,
            top_score=top_score,
            threshold=threshold,
            corrected_refs=corrected_refs,
        )
        return {
            "strict_miss_reply": None,
            **prepared,
            "history_messages": history_messages,
        }

    def _build_strict_miss_reply(
        self,
        *,
        course_id: str,
        question: str,
        top_score: float,
        started: float,
    ) -> dict[str, Any]:
        answer, _ = telemetry_store.sanitize_output_text(_STRICT_MISS_ANSWER)
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        telemetry_store.record_usage(
            capability="tutor_rag_reply",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=len(question),
            completion_tokens=len(answer),
            provider="course-guardrail",
            degraded=False,
        )
        return {
            "answer": answer,
            "confidence": round(top_score, 3),
            "needs_teacher_review": True,
            "policy_blocked": False,
            "degraded": False,
            "strategy_used": self.strategy_name,
            "citations": [],
        }

    async def generate_reply(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        llm_client.ensure_api_configured()
        course_id: str = payload["course_id"]
        question: str = payload["question"].strip()
        video_ctx: dict[str, Any] | None = payload.get("video_context")
        policy: dict[str, Any] = payload.get("tutor_policy") or {}
        history_turns = _extract_recent_history(payload.get("conversation_history"))

        guardrail_block = self._check_input_guardrails(question, history_turns, policy)
        if guardrail_block is not None:
            return guardrail_block

        # 3. 结合多轮对话上下文与边看边问时间戳检索
        hits = await self._retrieve_context_hits(
            course_id=course_id,
            question=question,
            history_turns=history_turns,
            video_ctx=video_ctx,
        )
        plan = self._build_turn_generation_plan(
            course_id=course_id,
            question=question,
            policy=policy,
            history_turns=history_turns,
            hits=hits,
            started=started,
        )
        if plan["strict_miss_reply"] is not None:
            return plan["strict_miss_reply"]

        llm_res = await llm_client.complete_text(
            system_prompt=plan["sys_prompt"],
            user_prompt=plan["usr_prompt"],
            history_messages=plan["history_messages"],
        )

        final_answer, _ = telemetry_store.sanitize_output_text(llm_res.content)
        citations = _resolve_cited_citations(
            final_answer,
            correction_citations=plan["correction_citations"],
            hit_citations=plan["hit_citations"],
        )

        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        telemetry_store.record_usage(
            capability="tutor_rag_reply",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=llm_res.prompt_tokens,
            completion_tokens=llm_res.completion_tokens,
            provider=llm_res.provider,
            degraded=llm_res.degraded,
        )

        return {
            "answer": final_answer,
            "confidence": plan["confidence"],
            "needs_teacher_review": False,
            "policy_blocked": False,
            "degraded": llm_res.degraded,
            "strategy_used": self.strategy_name,
            "citations": citations,
        }

    def _check_input_guardrails(
        self,
        question: str,
        history_turns: list[dict[str, str]],
        policy: dict[str, Any],
    ) -> dict[str, Any] | None:
        """统一校验当前提问与多轮对话历史中的用户输入，防止通过历史上下文绕过安全或禁答词护栏。"""
        user_texts = [question] + [
            str(m.get("content") or "")
            for m in history_turns
            if m.get("role") == "user" and m.get("content")
        ]
        for txt in user_texts:
            if telemetry_store.check_safety_violation(txt, direction="input"):
                return {
                    "answer": "抱歉，您的提问触发了平台学术诚信与内容安全规范，助教无法提供相关内容。请围绕课程知识本身提问。",
                    "confidence": 1.0,
                    "needs_teacher_review": False,
                    "policy_blocked": True,
                    "degraded": False,
                    "strategy_used": self.strategy_name,
                    "citations": [],
                }
        forbidden_topics: list[str] = policy.get("forbidden_topics") or []
        for topic in forbidden_topics:
            if not topic:
                continue
            topic_l = topic.lower()
            if any(topic_l in txt.lower() for txt in user_texts):
                return {
                    "answer": f"根据授课教师设定的助教行为规范，话题「{topic}」属于课堂独立思考或考核保密范围，助教暂不直接给出解答，建议先结合讲义自行推导。",
                    "confidence": 1.0,
                    "needs_teacher_review": False,
                    "policy_blocked": True,
                    "degraded": False,
                    "strategy_used": self.strategy_name,
                    "citations": [],
                }
        return None

    async def stream_reply(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """
        SSE 流式助教问答：
        - 云端 LLM 模式下透传实时 token 增量 (`event="delta"`)；
        - 本地离线模式或政策拦截分支按语义片段流式推送，最后输出完整结构化 `event="done"` 供业务后端落库。
        """
        started = time.perf_counter()
        llm_client.ensure_api_configured()
        course_id: str = payload["course_id"]
        question: str = payload["question"].strip()
        video_ctx: dict[str, Any] | None = payload.get("video_context")
        policy: dict[str, Any] = payload.get("tutor_policy") or {}
        history_turns = _extract_recent_history(payload.get("conversation_history"))

        # 快速前置拦截（同步覆盖历史轮次与禁答话题）
        guardrail_block = self._check_input_guardrails(question, history_turns, policy)
        if guardrail_block is not None:
            for i in range(0, len(guardrail_block["answer"]), 10):
                yield {"event": "delta", "delta": guardrail_block["answer"][i : i + 10]}
                await asyncio.sleep(0.015)
            yield {"event": "done", "data": guardrail_block}
            return

        # 云端 LLM 真实流式路径：校验 API 配置 -> 指代消解双路检索 -> 跨 token 滑动窗口脱敏 -> 实时流式推送与遥测
        try:
            llm_client.ensure_api_configured()
            yield {"event": "status", "status": "retrieving", "message": "正在检索课程知识库..."}
            hits = await self._retrieve_context_hits(
                course_id=course_id,
                question=question,
                history_turns=history_turns,
                video_ctx=video_ctx,
            )
            plan = self._build_turn_generation_plan(
                course_id=course_id,
                question=question,
                policy=policy,
                history_turns=history_turns,
                hits=hits,
                started=started,
            )
            if plan["strict_miss_reply"] is not None:
                result = plan["strict_miss_reply"]
                for i in range(0, len(result["answer"]), 10):
                    yield {"event": "delta", "delta": result["answer"][i : i + 10]}
                    await asyncio.sleep(0.015)
                yield {"event": "done", "data": result}
                return

            sys_prompt = plan["sys_prompt"]
            usr_prompt = plan["usr_prompt"]
            history_messages = plan["history_messages"]
            confidence = plan["confidence"]

            out_filter_enabled, blocked_kws = telemetry_store.get_output_blocked_keywords()
            max_kw_len = max((len(k) for k in blocked_kws), default=0) if out_filter_enabled else 0
            holdback = max(0, max_kw_len - 1)

            pending_buf = ""
            emitted_chunks: list[str] = []
            stream_state: dict[str, Any] = {"provider": f"{settings.ai_provider}-stream", "degraded": False}
            thinking_notified = False

            async for delta in llm_client.stream_text(
                sys_prompt,
                usr_prompt,
                history_messages=history_messages,
                state_out=stream_state,
            ):
                if not delta:
                    if stream_state.get("phase") == "thinking" and not thinking_notified:
                        thinking_notified = True
                        yield {"event": "status", "status": "thinking", "message": "正在深度思考整理回答..."}
                    continue
                pending_buf += delta
                if holdback == 0:
                    clean_delta, _ = telemetry_store.sanitize_output_text(pending_buf)
                    pending_buf = ""
                    if clean_delta:
                        emitted_chunks.append(clean_delta)
                        yield {"event": "delta", "delta": clean_delta}
                else:
                    pending_buf, _ = telemetry_store.sanitize_output_text(pending_buf)
                    if len(pending_buf) > holdback:
                        emit_len = len(pending_buf) - holdback
                        to_emit = pending_buf[:emit_len]
                        pending_buf = pending_buf[emit_len:]
                        if to_emit:
                            emitted_chunks.append(to_emit)
                            yield {"event": "delta", "delta": to_emit}

            if pending_buf:
                clean_tail, _ = telemetry_store.sanitize_output_text(pending_buf)
                if clean_tail:
                    emitted_chunks.append(clean_tail)
                    yield {"event": "delta", "delta": clean_tail}
        except AppError as exc:
            yield {"event": "error", "error": {"code": exc.code, "message": exc.message}}
            return
        except Exception as exc:
            logger.exception("Unexpected error during SSE stream_reply: %s", exc)
            safe_msg = (
                "流式回答生成过程中发生内部异常，请稍后重试"
                if settings.app_env == "production"
                else f"流式回答生成异常: {exc}"
            )
            yield {"event": "error", "error": {"code": "STREAM_INTERNAL_ERROR", "message": safe_msg}}
            return

        final_answer, _ = telemetry_store.sanitize_output_text("".join(emitted_chunks))
        citations = _resolve_cited_citations(
            final_answer,
            correction_citations=plan["correction_citations"],
            hit_citations=plan["hit_citations"],
        )
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        is_degraded = bool(stream_state.get("degraded", False))
        history_chars = sum(len(m.get("content", "")) for m in history_messages)
        telemetry_store.record_usage(
            capability="tutor_rag_reply",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=max(12, (len(sys_prompt) + len(usr_prompt) + history_chars) // 2),
            completion_tokens=max(10, len(final_answer) // 2),
            provider=str(stream_state.get("provider") or f"{settings.ai_provider}-stream"),
            degraded=is_degraded,
        )
        yield {
            "event": "done",
            "data": {
                "answer": final_answer,
                "confidence": confidence,
                "needs_teacher_review": False,
                "policy_blocked": False,
                "degraded": is_degraded,
                "strategy_used": self.strategy_name,
                "citations": citations,
            },
        }
