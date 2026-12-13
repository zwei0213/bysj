"""教师题库管理与 AI 批量出题服务。"""

from typing import Any
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import QuestionReviewStatus
from app.core.errors import PlatformError
from app.models.entities import OutlineVersion, QuestionBankItem, User, VideoResource
from app.services.audit_helper import record_audit

from app.services.teacher.courses import ensure_course_owner_or_admin


def _build_chapter_to_video_map(db: Session, course_id: str) -> dict[str, str]:
    videos = db.scalars(select(VideoResource).where(VideoResource.course_id == course_id)).all()
    if not videos:
        return {}
    ver_ids = [v.published_version_id for v in videos if v.published_version_id]
    mapping: dict[str, str] = {}
    if ver_ids:
        for ver in db.scalars(select(OutlineVersion).where(OutlineVersion.id.in_(ver_ids))).all():
            for ch in ver.chapters_json or []:
                cid = ch.get("chapter_id")
                if cid:
                    mapping[str(cid)] = ver.video_id
    vid_ids = [v.id for v in videos]
    for ver in db.scalars(
        select(OutlineVersion).where(OutlineVersion.video_id.in_(vid_ids)).order_by(OutlineVersion.version_no.desc())
    ).all():
        for ch in ver.chapters_json or []:
            cid = ch.get("chapter_id")
            if cid and str(cid) not in mapping:
                mapping[str(cid)] = ver.video_id
    return mapping


def _build_video_generation_scope(
    db: Session,
    *,
    course_id: str,
    video_id: str,
    chapter_ids: list[str],
    knowledge_points: list[str],
) -> tuple[list[str], list[dict[str, str]], list[str], str, str]:
    video = db.get(VideoResource, video_id)
    if not video or video.course_id != course_id:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在或不属于当前课程", status_code=404)

    ver: OutlineVersion | None = None
    if video.published_version_id:
        ver = db.get(OutlineVersion, video.published_version_id)
    if not ver:
        ver = db.scalars(
            select(OutlineVersion)
            .where(OutlineVersion.video_id == video.id)
            .order_by(OutlineVersion.version_no.desc())
        ).first()

    chapters = list(ver.chapters_json or []) if ver else []
    chapter_pairs = [
        {"chapter_id": str(c.get("chapter_id")), "title": str(c.get("title") or "").strip()}
        for c in chapters
        if c.get("chapter_id")
    ]
    resolved_ch_ids = list(chapter_ids) or [p["chapter_id"] for p in chapter_pairs]

    resolved_kps = list(knowledge_points)
    if not resolved_kps:
        resolved_kps = [str(c.get("title") or "").strip() for c in chapters if str(c.get("title") or "").strip()]
        if not resolved_kps:
            resolved_kps = [video.title]

    context_parts: list[str] = []
    for ch in chapters[:6]:
        ch_t = str(ch.get("title") or "").strip()
        ch_s = str(ch.get("summary") or "").strip()
        if ch_t or ch_s:
            context_parts.append(f"{ch_t}：{ch_s}".strip("："))
    transcript_segs = [str(s.get("text") or "").strip() for s in (video.transcript_json or []) if str(s.get("text") or "").strip()]
    if transcript_segs:
        context_parts.append("\n".join(transcript_segs[:20]))
    reference_context = "\n\n".join(context_parts)[:1800]
    return resolved_ch_ids, chapter_pairs, resolved_kps, video.title, reference_context


def _match_best_chapter_id(
    raw_ch_id: Any,
    kp_text: str,
    chapter_pairs: list[dict[str, str]],
    fallback_ids: list[str],
) -> str | None:
    valid_ids = {p["chapter_id"] for p in chapter_pairs} or set(fallback_ids)
    cand = str(raw_ch_id or "").strip()
    if cand and (not valid_ids or cand in valid_ids):
        return cand
    kp_low = (kp_text or "").strip().lower()
    if kp_low and chapter_pairs:
        for p in chapter_pairs:
            t_low = p["title"].lower()
            if t_low and (kp_low in t_low or t_low in kp_low):
                return p["chapter_id"]
    if fallback_ids:
        return fallback_ids[0]
    return None


def _serialize_question_item(
    q: QuestionBankItem,
    chapter_to_video: dict[str, str] | None = None,
) -> dict[str, Any]:
    resolved_video_id = q.video_id or ((chapter_to_video or {}).get(q.chapter_id or "") if q.chapter_id else None)
    return {
        "id": q.id,
        "video_id": resolved_video_id,
        "chapter_id": q.chapter_id,
        "question_type": q.question_type,
        "stem": q.stem,
        "options": q.options_json,
        "answer": q.answer_json,
        "explanation": q.explanation,
        "difficulty": q.difficulty,
        "knowledge_point": q.knowledge_point,
        "review_status": q.review_status,
        "source": q.source,
        "created_at": q.created_at,
    }


def query_course_questions(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    video_id: str | None = None,
    review_status: str | None = None,
    knowledge_point: str | None = None,
) -> list[dict[str, Any]]:
    ensure_course_owner_or_admin(db, course_id, teacher)
    stmt = select(QuestionBankItem).where(QuestionBankItem.course_id == course_id)
    if review_status:
        stmt = stmt.where(QuestionBankItem.review_status == review_status)
    if knowledge_point and knowledge_point.strip():
        stmt = stmt.where(QuestionBankItem.knowledge_point.ilike(f"%{knowledge_point.strip()}%"))
    items = db.scalars(stmt.order_by(QuestionBankItem.created_at.desc())).all()
    ch_to_vid = _build_chapter_to_video_map(db, course_id)
    serialized = [_serialize_question_item(q, ch_to_vid) for q in items]
    if video_id:
        serialized = [item for item in serialized if item.get("video_id") == video_id]
    return serialized


def create_manual_question(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    video_id: str | None = None,
    chapter_id: str | None,
    question_type: str,
    stem: str,
    options: list[dict[str, str]],
    answer: list[str],
    explanation: str,
    difficulty: str,
    knowledge_point: str,
) -> dict[str, Any]:
    ensure_course_owner_or_admin(db, course_id, teacher)
    ch_to_vid = _build_chapter_to_video_map(db, course_id)
    resolved_video_id = video_id or (ch_to_vid.get(chapter_id) if chapter_id else None)
    item = QuestionBankItem(
        course_id=course_id,
        video_id=resolved_video_id,
        chapter_id=chapter_id,
        question_type=question_type,
        stem=stem.strip(),
        options_json=options,
        answer_json=[str(a).strip().upper() for a in answer if str(a).strip()],
        explanation=explanation.strip(),
        difficulty=difficulty,
        knowledge_point=knowledge_point.strip() or "核心概念",
        review_status=QuestionReviewStatus.APPROVED,
        source="manual",
    )
    db.add(item)
    db.flush()
    record_audit(
        db,
        actor=teacher,
        action="CREATE_MANUAL_QUESTION",
        target_type="question_bank_item",
        target_id=item.id,
        detail=f"手动录入试题 ({item.question_type}, {item.knowledge_point})",
    )
    db.commit()
    return _serialize_question_item(item, ch_to_vid)


async def generate_questions_for_bank(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    video_id: str | None = None,
    chapter_ids: list[str],
    knowledge_points: list[str],
    question_types: list[str],
    difficulty: str,
    count: int,
    request_id: str | None = None,
) -> list[QuestionBankItem]:
    ensure_course_owner_or_admin(db, course_id, teacher)
    resolved_ch_ids = list(chapter_ids)
    chapter_pairs: list[dict[str, str]] = []
    resolved_kps = list(knowledge_points)
    video_title = ""
    reference_context = ""
    if video_id:
        resolved_ch_ids, chapter_pairs, resolved_kps, video_title, reference_context = _build_video_generation_scope(
            db,
            course_id=course_id,
            video_id=video_id,
            chapter_ids=chapter_ids,
            knowledge_points=knowledge_points,
        )

    scope_payload: dict[str, Any] = {
        "chapter_ids": resolved_ch_ids,
        "chapters": chapter_pairs,
        "knowledge_points": resolved_kps,
        "question_types": question_types or ["single_choice", "multiple_choice", "true_false"],
        "difficulty": difficulty,
        "count": count,
    }
    if video_id:
        scope_payload["video_id"] = video_id
        scope_payload["video_ids"] = [video_id]
        scope_payload["video_title"] = video_title
        if reference_context:
            scope_payload["reference_context"] = reference_context

    ai_res = await ai_client.generate_assessments(
        {
            "course_id": course_id,
            "mode": "teacher_bank",
            "scope": scope_payload,
        },
        request_id=request_id,
        caller_role=teacher.role,
        caller_id=teacher.id,
    )
    ch_to_vid = _build_chapter_to_video_map(db, course_id)
    created: list[QuestionBankItem] = []
    for q in ai_res.get("questions", []):
        kp_str = str(q.get("knowledge_point") or "课程知识点")
        ch_id = (
            _match_best_chapter_id(q.get("chapter_id"), kp_str, chapter_pairs, resolved_ch_ids)
            if video_id
            else q.get("chapter_id")
        )
        item_vid = video_id or q.get("video_id") or (ch_to_vid.get(str(ch_id)) if ch_id else None)
        item = QuestionBankItem(
            course_id=course_id,
            video_id=item_vid,
            chapter_id=ch_id,
            question_type=q.get("question_type", "single_choice"),
            stem=q.get("stem", ""),
            options_json=q.get("options", []),
            answer_json=q.get("answer", ["A"]),
            explanation=q.get("explanation", ""),
            difficulty=q.get("difficulty", "medium"),
            knowledge_point=q.get("knowledge_point", "课程知识点"),
            review_status=QuestionReviewStatus.PENDING_REVIEW,
            source="ai",
        )
        db.add(item)
        created.append(item)

    db.flush()
    record_audit(
        db,
        actor=teacher,
        action="AI_GENERATE_QUESTIONS",
        target_type="course",
        target_id=course_id,
        detail=f"AI 批量生成 {len(created)} 道待审试题",
    )
    db.commit()
    return created


def update_question_review(
    db: Session,
    *,
    teacher: User,
    question_id: str,
    stem: str | None = None,
    options: list[dict[str, str]] | None = None,
    answer: list[str] | None = None,
    explanation: str | None = None,
    difficulty: str | None = None,
    knowledge_point: str | None = None,
    question_type: str | None = None,
    video_id: str | None = None,
    chapter_id: str | None = None,
    review_status: str | None = None,
) -> dict[str, Any]:
    q = db.get(QuestionBankItem, question_id)
    if not q:
        raise PlatformError("QUESTION_NOT_FOUND", "题目不存在", status_code=404)
    ensure_course_owner_or_admin(db, q.course_id, teacher)

    if stem is not None:
        q.stem = stem
    if options is not None:
        q.options_json = options
    if answer is not None:
        q.answer_json = [str(a).strip().upper() for a in answer if str(a).strip()]
    if explanation is not None:
        q.explanation = explanation
    if difficulty is not None:
        q.difficulty = difficulty
    if knowledge_point is not None:
        q.knowledge_point = knowledge_point
    if question_type is not None:
        q.question_type = question_type
    if video_id is not None:
        q.video_id = video_id or None
    if chapter_id is not None:
        q.chapter_id = chapter_id or None
    if review_status is not None:
        q.review_status = review_status

    record_audit(
        db,
        actor=teacher,
        action="REVIEW_QUESTION",
        target_type="question_bank_item",
        target_id=q.id,
        detail=f"编辑/审题状态更新为 {q.review_status}",
    )
    db.commit()
    return _serialize_question_item(q, _build_chapter_to_video_map(db, q.course_id))


def delete_course_question(db: Session, *, teacher: User, question_id: str) -> dict[str, Any]:
    q = db.get(QuestionBankItem, question_id)
    if not q:
        raise PlatformError("QUESTION_NOT_FOUND", "题目不存在", status_code=404)
    ensure_course_owner_or_admin(db, q.course_id, teacher)
    db.delete(q)
    record_audit(
        db,
        actor=teacher,
        action="DELETE_QUESTION",
        target_type="question_bank_item",
        target_id=question_id,
        detail="从题库删除试题",
    )
    db.commit()
    return {"deleted": True, "id": question_id}
