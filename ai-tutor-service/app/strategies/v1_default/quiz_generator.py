import time
from typing import Any
from app.core.errors import AppError
from app.core.text_utils import tokenize_mixed
from app.providers.llm_provider import llm_client
from app.services.telemetry_store import telemetry_store
from app.services.vector_store import knowledge_store


class V1KnowledgeQuizGenerator:
    """
    V1 结构化智能出题与个性化薄弱点练习策略：
    - 支持 `teacher_bank`（教师批量生成待审题）、`chapter_practice`（章节即时自测）、
      `personalized_diagnostic`（基于工程端传入的错题与提问历史定向攻坚薄弱点）；
    - 向云端 LLM 注入与目标知识点最相关的最多 6 个讲义正文切片（每片截取 300 字），杜绝无依据盲目出题；
    - 全量结果经过结构化校验与 `sanitize_output_text` 输出敏感词脱敏；模型返回无效结构时显式报错，不做本地兜底。
    """

    strategy_name = "v1_knowledge_driven_quiz_generator"

    async def generate_questions(self, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        course_id: str = payload["course_id"]
        mode: str = payload.get("mode", "chapter_practice")
        scope: dict[str, Any] = payload.get("scope") or {}
        learner_profile: dict[str, Any] = payload.get("learner_profile") or {}

        count = max(1, min(20, int(scope.get("count") or 4)))
        difficulty_pref: str = scope.get("difficulty") or "mixed"
        q_types: list[str] = scope.get("question_types") or ["single_choice", "multiple_choice", "true_false"]
        chapter_ids: list[str] = scope.get("chapter_ids") or []
        video_ids: list[str] = list(scope.get("video_ids") or [])
        single_vid = str(scope.get("video_id") or "").strip()
        if single_vid and single_vid not in video_ids:
            video_ids.insert(0, single_vid)
        video_title = str(scope.get("video_title") or "").strip()
        reference_context = str(scope.get("reference_context") or "").strip()
        scope_chapters: list[dict[str, Any]] = list(scope.get("chapters") or [])

        # 确定目标知识点优先级：个性化模式下优先锁定学生历史薄弱知识点、低掌握度主题与近期提问
        target_topics: list[str] = []
        if mode == "personalized_diagnostic":
            target_topics.extend(learner_profile.get("weak_knowledge_points") or [])
            mastery_map = learner_profile.get("mastery_by_topic") or {}
            if isinstance(mastery_map, dict):
                low_mastery = sorted(
                    ((str(k).strip(), float(v)) for k, v in mastery_map.items() if str(k).strip()),
                    key=lambda kv: kv[1],
                )
                for topic, score in low_mastery:
                    if score < 0.7 and topic not in target_topics:
                        target_topics.append(topic)
                if not target_topics and low_mastery:
                    for topic, _score in low_mastery[:3]:
                        if topic not in target_topics:
                            target_topics.append(topic)
            for wrong_stem in (learner_profile.get("recent_wrong_question_stems") or [])[:2]:
                if wrong_stem:
                    target_topics.append(wrong_stem[:18])
            for asked_q in (learner_profile.get("recent_asked_questions") or [])[:2]:
                if asked_q and asked_q[:18] not in target_topics:
                    target_topics.append(asked_q[:18])
            for watched in (learner_profile.get("watched_topics") or [])[:3]:
                if watched and watched not in target_topics:
                    target_topics.append(watched)
        target_topics.extend(scope.get("knowledge_points") or [])

        if mode == "personalized_diagnostic" and not target_topics:
            raise AppError("NO_LEARNING_HISTORY", "请进行课程学习", status_code=400)
        llm_client.ensure_api_configured()

        course_chunks = await knowledge_store.list_course_chunks_async(course_id)
        used_reference_fallback = False
        if video_ids:
            vid_set = set(video_ids)
            video_filtered = []
            for c in course_chunks:
                meta_vid = (c.get("metadata") or {}).get("video_id")
                src_id = str(c.get("source_id") or "")
                matched_prefix = any(
                    src_id.startswith(f"transcript_{vid}_") and src_id[len(f"transcript_{vid}_"):].isdigit()
                    for vid in video_ids
                )
                if meta_vid in vid_set or matched_prefix:
                    video_filtered.append(c)
            if video_filtered:
                course_chunks = video_filtered
            elif reference_context:
                used_reference_fallback = True
                course_chunks = [
                    {
                        "title": video_title or "授课视频内容",
                        "snippet": seg.strip(),
                        "metadata": {"video_id": video_ids[0]},
                    }
                    for seg in reference_context.split("\n\n")
                    if seg.strip()
                ]
            else:
                course_chunks = []
        if chapter_ids and not used_reference_fallback:
            has_chapter_tags = any((c.get("metadata") or {}).get("chapter_id") for c in course_chunks)
            if has_chapter_tags or not video_ids:
                course_chunks = [
                    c for c in course_chunks if (c.get("metadata") or {}).get("chapter_id") in chapter_ids
                ]

        if not target_topics and mode != "personalized_diagnostic":
            target_topics = (
                [
                    t
                    for t in (c["title"].split("-")[-1].strip() for c in course_chunks[:count] if c.get("title"))
                    if t
                ]
                or ([video_title] if video_title else ["课程核心概念", "关键机制与边界条件"])
            )

        relevant_chunks = _select_relevant_chunks(course_chunks, target_topics, max_chunks=6)
        reference_materials = "\n\n".join(
            f"[参考片段 {i + 1} | 《{ch['title']}》]\n{ch['snippet'][:300]}"
            for i, ch in enumerate(relevant_chunks)
        )
        if not reference_materials and reference_context:
            reference_materials = f"[视频讲稿与章节摘要 | 《{video_title or '指定视频'}》]\n{reference_context[:1800]}"
        if not reference_materials:
            reference_materials = "（当前课程暂无已入库讲义切片，请围绕目标知识点核心学科定义命题）"

        chapter_hint_str = ""
        if scope_chapters:
            pairs = [
                f"{c.get('chapter_id')}: {c.get('title')}"
                for c in scope_chapters
                if c.get("chapter_id") and c.get("title")
            ]
            if pairs:
                chapter_hint_str = "可选关联章节 ID（chapter_id 必须从中选取或为 null）：" + " | ".join(pairs) + "\n"

        generated, llm_res = await llm_client.complete_json(
            system_prompt=(
                "你是高校课程命题专家。请严格依据提供的参考课程资料正文与目标知识点，输出 JSON 试题数组。\n"
                "数组每项必须严格包含以下字段与格式：\n"
                "- question_type: \"single_choice\" | \"multiple_choice\" | \"true_false\"\n"
                "- stem: 题干字符串\n"
                "- options: 选项对象数组，格式严格为 [{\"key\":\"A\",\"text\":\"...\"}, {\"key\":\"B\",\"text\":\"...\"}]（判断题固定为 A 正确、B 错误）\n"
                "- answer: 正确选项 key 字符串数组，如单选题 [\"A\"]、多选题 [\"A\",\"C\"]、判断题 [\"B\"]，注意均匀分布正确选项位置\n"
                "- explanation: 结合课程资料的详尽解析字符串\n"
                "- difficulty: \"easy\" | \"medium\" | \"hard\"\n"
                "- knowledge_point: 考查知识点字符串\n"
                "- chapter_id: 关联章节 ID 字符串或 null"
            ),
            user_prompt=(
                f"出题模式: {mode}\n"
                + (f"限定授课视频: {video_title}\n" if video_title else "")
                + chapter_hint_str
                + f"目标知识点: {target_topics}\n"
                f"允许题型: {q_types}\n"
                f"题量: {count}\n"
                f"难度偏好: {difficulty_pref}\n\n"
                f"参考课程资料正文（最多 6 段，每段最多 300 字）：\n{reference_materials}"
            ),
        )

        if not isinstance(generated, list) or not generated:
            raise AppError(
                "AI_PROVIDER_INVALID_QUESTIONS",
                "大模型未能生成符合结构化格式要求的有效试题，请重试或检查模型配置。",
                status_code=502,
            )

        scope_chapter_ids = [
            str(c.get("chapter_id")).strip()
            for c in scope_chapters
            if isinstance(c, dict) and str(c.get("chapter_id") or "").strip()
        ]
        allowed_ch_ids = set(chapter_ids) | set(scope_chapter_ids)
        questions = _normalize_and_sanitize_questions(
            generated,
            count=count,
            target_topics=target_topics,
            difficulty_pref=difficulty_pref,
            allowed_question_types=set(q_types),
            allowed_chapter_ids=allowed_ch_ids,
            default_chapter_id=chapter_ids[0] if chapter_ids else None,
            default_video_id=video_ids[0] if video_ids else None,
        )
        if not questions:
            raise AppError(
                "AI_PROVIDER_INVALID_QUESTIONS",
                "大模型未能生成符合结构化格式要求的有效试题，请重试或检查模型配置。",
                status_code=502,
            )

        is_degraded = bool(llm_res.degraded)
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        telemetry_store.record_usage(
            capability=f"assessment_{mode}",
            course_id=course_id,
            latency_ms=elapsed_ms,
            prompt_tokens=llm_res.prompt_tokens,
            completion_tokens=llm_res.completion_tokens,
            provider=llm_res.provider,
            degraded=is_degraded,
        )

        sanitized_topics = [telemetry_store.sanitize_output_text(tp)[0] for tp in target_topics[:count]]
        return {
            "mode": mode,
            "strategy_used": self.strategy_name,
            "targeted_knowledge_points": sanitized_topics,
            "degraded": is_degraded,
            "questions": questions[:count],
        }


def _select_relevant_chunks(
    chunks: list[dict[str, Any]],
    target_topics: list[str],
    *,
    max_chunks: int = 6,
) -> list[dict[str, Any]]:
    if not chunks:
        return []
    topic_tokens = set(tokenize_mixed(" ".join(target_topics)))
    lowered_topics = [tp.lower() for tp in target_topics if tp]

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, ch in enumerate(chunks):
        blob = f"{ch.get('title', '')} {ch.get('snippet', '')}"
        lowered_blob = blob.lower()
        exact_hits = sum(2.5 for tp in lowered_topics if tp in lowered_blob)
        chunk_tokens = set(tokenize_mixed(blob))
        overlap = len(topic_tokens & chunk_tokens) if topic_tokens else 0
        scored.append((exact_hits + overlap, -idx, ch))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:max_chunks]]


def _normalize_and_sanitize_questions(
    raw_list: list[Any],
    *,
    count: int,
    target_topics: list[str],
    difficulty_pref: str,
    allowed_question_types: set[str] | None = None,
    allowed_chapter_ids: set[str] | None = None,
    default_chapter_id: str | None = None,
    default_video_id: str | None = None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    fallback_diff = difficulty_pref if difficulty_pref in ("easy", "medium", "hard") else "medium"
    fallback_topic = target_topics[0] if target_topics else "课程核心概念"
    valid_types = (allowed_question_types & {"single_choice", "multiple_choice", "true_false"}) if allowed_question_types else {"single_choice", "multiple_choice", "true_false"}
    if not valid_types:
        valid_types = {"single_choice", "multiple_choice", "true_false"}

    def _try_normalize_candidate(candidate: Any) -> dict[str, Any] | None:
        if not isinstance(candidate, dict):
            return None

        raw_stem = str(candidate.get("stem") or "").strip()
        if not raw_stem:
            return None

        q_type = str(candidate.get("question_type") or "").strip()
        if q_type not in valid_types:
            return None

        raw_opts = candidate.get("options")
        opts: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        if isinstance(raw_opts, list) and len(raw_opts) >= 2:
            for opt_i, opt in enumerate(raw_opts):
                if isinstance(opt, dict) and opt.get("key") and opt.get("text"):
                    key = str(opt["key"]).strip().upper()
                    txt = str(opt["text"]).strip()
                    if key and txt and key not in seen_keys:
                        seen_keys.add(key)
                        clean_opt_txt, _ = telemetry_store.sanitize_output_text(txt)
                        opts.append({"key": key, "text": clean_opt_txt})
                elif isinstance(opt, str) and opt.strip():
                    key = chr(ord("A") + opt_i)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        clean_opt_txt, _ = telemetry_store.sanitize_output_text(opt.strip())
                        opts.append({"key": key, "text": clean_opt_txt})

        if q_type == "true_false":
            opts = opts[:2]
        valid_keys = {o["key"] for o in opts}
        raw_ans = candidate.get("answer")
        if isinstance(raw_ans, str):
            ans_list = [raw_ans.strip().upper()] if raw_ans.strip() else []
        elif isinstance(raw_ans, list):
            ans_list = list(dict.fromkeys(str(a).strip().upper() for a in raw_ans if str(a).strip()))
        else:
            ans_list = []

        if len(opts) < 2 or not ans_list or not set(ans_list).issubset(valid_keys):
            return None
        if q_type == "true_false" and len(opts) != 2:
            return None
        if q_type in ("single_choice", "true_false") and len(ans_list) != 1:
            return None

        diff = str(candidate.get("difficulty") or fallback_diff).lower()
        if diff not in ("easy", "medium", "hard"):
            diff = fallback_diff

        stem, _ = telemetry_store.sanitize_output_text(raw_stem)
        explanation, _ = telemetry_store.sanitize_output_text(str(candidate.get("explanation") or "请结合课程讲义对应知识点核对解析。"))
        kp, _ = telemetry_store.sanitize_output_text(str(candidate.get("knowledge_point") or fallback_topic))

        cand_ch = candidate.get("chapter_id")
        if allowed_chapter_ids and cand_ch not in allowed_chapter_ids:
            cand_ch = default_chapter_id
        elif cand_ch is None:
            cand_ch = default_chapter_id

        return {
            "question_type": q_type,
            "stem": stem,
            "options": opts,
            "answer": ans_list,
            "explanation": explanation,
            "difficulty": diff,
            "knowledge_point": kp,
            "chapter_id": cand_ch,
            "video_id": candidate.get("video_id") or default_video_id,
        }

    for candidate in raw_list:
        if len(normalized) >= count:
            break
        valid_item = _try_normalize_candidate(candidate)
        if valid_item is not None:
            normalized.append(valid_item)

    return normalized
