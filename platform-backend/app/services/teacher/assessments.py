"""教师题库管理与 AI 批量出题服务。"""

from datetime import datetime, timezone
from typing import Any
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import ExamPaperStatus, QuestionReviewStatus, QuizSessionStatus, zh_audit_status
from app.core.errors import PlatformError, utc_now_iso
from app.models.entities import ClassGroup, CourseExam, OutlineVersion, QuestionBankItem, QuizSession, User, VideoResource
from app.services.audit_helper import record_audit
from app.services.student.study import parse_flexible_datetime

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
        raw_opts = q.get("options")
        opts = raw_opts if isinstance(raw_opts, list) else []
        raw_ans = q.get("answer")
        ans = raw_ans if isinstance(raw_ans, list) and raw_ans else ["A"]
        item = QuestionBankItem(
            course_id=course_id,
            video_id=item_vid,
            chapter_id=ch_id,
            question_type=str(q.get("question_type") or "single_choice"),
            stem=str(q.get("stem") or ""),
            options_json=opts,
            answer_json=ans,
            explanation=str(q.get("explanation") or ""),
            difficulty=str(q.get("difficulty") or "medium"),
            knowledge_point=kp_str,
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
        detail=f"编辑/审题状态更新为 {zh_audit_status(q.review_status)}",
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


def _normalize_exam_time_str(raw: str | None, *, field_label: str) -> tuple[str | None, datetime | None]:
    if raw is None or not str(raw).strip():
        return None, None
    dt = parse_flexible_datetime(raw)
    if dt is None:
        raise PlatformError("INVALID_EXAM_TIME_RANGE", f"{field_label}格式无效", status_code=400)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z"), dt


def _validate_exam_questions_and_classes(
    db: Session,
    *,
    course_id: str,
    question_ids: list[str],
    target_class_ids: list[str],
    require_approved: bool,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    unique_qids = list(dict.fromkeys(str(q).strip() for q in question_ids if str(q).strip()))
    if not unique_qids:
        raise PlatformError("INVALID_EXAM_QUESTIONS", "请至少选择一道试题组卷", status_code=400)

    q_rows = db.scalars(
        select(QuestionBankItem).where(
            QuestionBankItem.course_id == course_id,
            QuestionBankItem.id.in_(unique_qids),
        )
    ).all()
    q_map = {q.id: q for q in q_rows}
    missing = [qid for qid in unique_qids if qid not in q_map]
    if missing:
        raise PlatformError("INVALID_EXAM_QUESTIONS", "所选试题不存在或不属于当前课程", status_code=400)

    if require_approved:
        unapproved = [qid for qid in unique_qids if q_map[qid].review_status != QuestionReviewStatus.APPROVED]
        if unapproved:
            raise PlatformError("UNAPPROVED_EXAM_QUESTIONS", "仅已采纳（审核通过）的试题可用于组卷或发布", status_code=400)

    snapshots = [
        {
            "id": q_map[qid].id,
            "question_type": q_map[qid].question_type,
            "stem": q_map[qid].stem,
            "options": q_map[qid].options_json,
            "answer": q_map[qid].answer_json,
            "explanation": q_map[qid].explanation,
            "difficulty": q_map[qid].difficulty,
            "knowledge_point": q_map[qid].knowledge_point,
            "chapter_id": q_map[qid].chapter_id,
        }
        for qid in unique_qids
    ]

    unique_cids = list(dict.fromkeys(str(cid).strip() for cid in target_class_ids if str(cid).strip()))
    if unique_cids:
        valid_cids = set(
            db.scalars(
                select(ClassGroup.id).where(ClassGroup.course_id == course_id, ClassGroup.id.in_(unique_cids))
            ).all()
        )
        if any(cid not in valid_cids for cid in unique_cids):
            raise PlatformError("INVALID_CLASS_ID", "所选教学班级不存在或不属于当前课程", status_code=400)

    return unique_qids, snapshots, unique_cids


def _serialize_teacher_exam(
    exam: CourseExam,
    *,
    class_name_map: dict[str, str],
    attempt_stats: tuple[int, int, float | None] = (0, 0, None),
) -> dict[str, Any]:
    total_attempts, submitted_count, avg_score = attempt_stats
    target_classes = [
        {"id": cid, "name": class_name_map.get(cid, cid)}
        for cid in (exam.target_class_ids_json or [])
    ]
    return {
        "id": exam.id,
        "course_id": exam.course_id,
        "title": exam.title,
        "description": exam.description,
        "question_ids": exam.question_ids_json or [],
        "question_count": len(exam.questions_snapshot_json or exam.question_ids_json or []),
        "duration_minutes": exam.duration_minutes,
        "start_at": exam.start_at,
        "end_at": exam.end_at,
        "target_class_ids": exam.target_class_ids_json or [],
        "target_classes": target_classes,
        "max_attempts": int(exam.max_attempts if exam.max_attempts is not None else 1),
        "status": exam.status,
        "published_at": exam.published_at,
        "created_at": exam.created_at,
        "updated_at": exam.updated_at,
        "attempt_count": total_attempts,
        "submitted_count": submitted_count,
        "avg_score": avg_score,
    }


def _load_exam_stats_and_classes(db: Session, course_id: str, exam_ids: list[str]) -> tuple[dict[str, str], dict[str, tuple[int, int, float | None]]]:
    class_name_map = {
        cl.id: cl.name
        for cl in db.scalars(select(ClassGroup).where(ClassGroup.course_id == course_id)).all()
    }
    stats: dict[str, tuple[int, int, float | None]] = {}
    if exam_ids:
        sessions = db.scalars(
            select(QuizSession).where(QuizSession.course_id == course_id, QuizSession.exam_id.in_(exam_ids))
        ).all()
        grouped: dict[str, list[QuizSession]] = {}
        for s in sessions:
            if s.exam_id:
                grouped.setdefault(s.exam_id, []).append(s)
        for eid, rows in grouped.items():
            submitted = [r for r in rows if r.status == QuizSessionStatus.SUBMITTED and r.score is not None]
            avg = round(sum(float(r.score or 0.0) for r in submitted) / len(submitted), 1) if submitted else None
            stats[eid] = (len(rows), len(submitted), avg)
    return class_name_map, stats


def list_course_exams(db: Session, *, teacher: User, course_id: str) -> list[dict[str, Any]]:
    ensure_course_owner_or_admin(db, course_id, teacher)
    exams = db.scalars(
        select(CourseExam).where(CourseExam.course_id == course_id).order_by(CourseExam.created_at.desc())
    ).all()
    class_map, stats = _load_exam_stats_and_classes(db, course_id, [e.id for e in exams])
    return [_serialize_teacher_exam(e, class_name_map=class_map, attempt_stats=stats.get(e.id, (0, 0, None))) for e in exams]


def create_course_exam(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    title: str,
    description: str = "",
    question_ids: list[str],
    duration_minutes: int | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    target_class_ids: list[str] | None = None,
    max_attempts: int = 1,
    publish_immediately: bool = False,
) -> dict[str, Any]:
    ensure_course_owner_or_admin(db, course_id, teacher)
    start_iso, start_dt = _normalize_exam_time_str(start_at, field_label="开放开始时间")
    end_iso, end_dt = _normalize_exam_time_str(end_at, field_label="截止时间")
    if start_dt and end_dt and end_dt <= start_dt:
        raise PlatformError("INVALID_EXAM_TIME_RANGE", "截止时间必须晚于开放开始时间", status_code=400)

    qids, snapshots, cids = _validate_exam_questions_and_classes(
        db,
        course_id=course_id,
        question_ids=question_ids,
        target_class_ids=target_class_ids or [],
        require_approved=True,
    )
    now_iso = utc_now_iso()
    dur_val = int(duration_minutes) if (duration_minutes is not None and int(duration_minutes) > 0) else None
    exam = CourseExam(
        course_id=course_id,
        teacher_id=teacher.id,
        title=title.strip(),
        description=(description or "").strip(),
        question_ids_json=qids,
        questions_snapshot_json=snapshots,
        duration_minutes=dur_val,
        start_at=start_iso,
        end_at=end_iso,
        target_class_ids_json=cids,
        max_attempts=int(max_attempts),
        status=ExamPaperStatus.PUBLISHED if publish_immediately else ExamPaperStatus.DRAFT,
        published_at=now_iso if publish_immediately else None,
        created_at=now_iso,
        updated_at=now_iso,
    )
    db.add(exam)
    db.flush()
    record_audit(
        db,
        actor=teacher,
        action="CREATE_COURSE_EXAM",
        target_type="course_exam",
        target_id=exam.id,
        detail=f"组卷《{exam.title}》（{len(qids)} 题，状态：{zh_audit_status(exam.status)}）",
    )
    db.commit()
    class_map, stats = _load_exam_stats_and_classes(db, course_id, [exam.id])
    return _serialize_teacher_exam(exam, class_name_map=class_map, attempt_stats=stats.get(exam.id, (0, 0, None)))


def update_course_exam(
    db: Session,
    *,
    teacher: User,
    exam_id: str,
    title: str | None = None,
    description: str | None = None,
    question_ids: list[str] | None = None,
    duration_minutes: int | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    target_class_ids: list[str] | None = None,
    max_attempts: int | None = None,
    status: str | None = None,
    fields_set: set[str] | None = None,
) -> dict[str, Any]:
    exam = db.get(CourseExam, exam_id)
    if not exam:
        raise PlatformError("EXAM_NOT_FOUND", "测验试卷不存在", status_code=404)
    ensure_course_owner_or_admin(db, exam.course_id, teacher)

    provided = fields_set if fields_set is not None else set()
    if title is not None:
        exam.title = title.strip()
    if description is not None:
        exam.description = description.strip()
    if "duration_minutes" in provided or duration_minutes is not None:
        exam.duration_minutes = int(duration_minutes) if (duration_minutes is not None and int(duration_minutes) > 0) else None
    if "start_at" in provided or start_at is not None:
        start_iso, _ = _normalize_exam_time_str(start_at, field_label="开放开始时间")
        exam.start_at = start_iso
    if "end_at" in provided or end_at is not None:
        end_iso, _ = _normalize_exam_time_str(end_at, field_label="截止时间")
        exam.end_at = end_iso

    _, cur_start = _normalize_exam_time_str(exam.start_at, field_label="开放开始时间")
    _, cur_end = _normalize_exam_time_str(exam.end_at, field_label="截止时间")
    if cur_start and cur_end and cur_end <= cur_start:
        raise PlatformError("INVALID_EXAM_TIME_RANGE", "截止时间必须晚于开放开始时间", status_code=400)

    if exam.status == ExamPaperStatus.PUBLISHED and question_ids is not None:
        if list(question_ids) != list(exam.question_ids_json or []):
            raise PlatformError("EXAM_ALREADY_PUBLISHED", "试卷已发布，不可中途增删或替换题目", status_code=400)

    publishing = status == ExamPaperStatus.PUBLISHED
    if question_ids is not None or target_class_ids is not None or publishing:
        qids, snapshots, cids = _validate_exam_questions_and_classes(
            db,
            course_id=exam.course_id,
            question_ids=question_ids if question_ids is not None else (exam.question_ids_json or []),
            target_class_ids=target_class_ids if target_class_ids is not None else (exam.target_class_ids_json or []),
            require_approved=(question_ids is not None or publishing),
        )
        if question_ids is not None or publishing:
            exam.question_ids_json = qids
            exam.questions_snapshot_json = snapshots
        if target_class_ids is not None:
            exam.target_class_ids_json = cids

    if max_attempts is not None:
        exam.max_attempts = int(max_attempts)
    if status is not None:
        exam.status = status
        if status == ExamPaperStatus.PUBLISHED and not exam.published_at:
            exam.published_at = utc_now_iso()

    exam.updated_at = utc_now_iso()
    record_audit(
        db,
        actor=teacher,
        action="UPDATE_COURSE_EXAM",
        target_type="course_exam",
        target_id=exam.id,
        detail=f"更新试卷《{exam.title}》（状态：{zh_audit_status(exam.status)}）",
    )
    db.commit()
    class_map, stats = _load_exam_stats_and_classes(db, exam.course_id, [exam.id])
    return _serialize_teacher_exam(exam, class_name_map=class_map, attempt_stats=stats.get(exam.id, (0, 0, None)))


def publish_course_exam(db: Session, *, teacher: User, exam_id: str) -> dict[str, Any]:
    exam = db.get(CourseExam, exam_id)
    if not exam:
        raise PlatformError("EXAM_NOT_FOUND", "测验试卷不存在", status_code=404)
    ensure_course_owner_or_admin(db, exam.course_id, teacher)

    qids, snapshots, cids = _validate_exam_questions_and_classes(
        db,
        course_id=exam.course_id,
        question_ids=exam.question_ids_json or [],
        target_class_ids=exam.target_class_ids_json or [],
        require_approved=True,
    )
    now_iso = utc_now_iso()
    exam.question_ids_json = qids
    exam.questions_snapshot_json = snapshots
    exam.target_class_ids_json = cids
    exam.status = ExamPaperStatus.PUBLISHED
    exam.published_at = now_iso
    exam.updated_at = now_iso
    record_audit(
        db,
        actor=teacher,
        action="PUBLISH_COURSE_EXAM",
        target_type="course_exam",
        target_id=exam.id,
        detail=f"发布试卷《{exam.title}》（{len(qids)} 题）",
    )
    db.commit()
    class_map, stats = _load_exam_stats_and_classes(db, exam.course_id, [exam.id])
    return _serialize_teacher_exam(exam, class_name_map=class_map, attempt_stats=stats.get(exam.id, (0, 0, None)))


def delete_course_exam(db: Session, *, teacher: User, exam_id: str) -> dict[str, Any]:
    exam = db.get(CourseExam, exam_id)
    if not exam:
        raise PlatformError("EXAM_NOT_FOUND", "测验试卷不存在", status_code=404)
    ensure_course_owner_or_admin(db, exam.course_id, teacher)
    db.delete(exam)
    record_audit(
        db,
        actor=teacher,
        action="DELETE_COURSE_EXAM",
        target_type="course_exam",
        target_id=exam_id,
        detail=f"删除试卷《{exam.title}》",
    )
    db.commit()
    return {"deleted": True, "id": exam_id}
