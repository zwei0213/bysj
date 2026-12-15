"""学生测验评估域：随堂自测/错题重练/诊断练习、判分、错题本与仪表盘推荐。"""

import logging
import threading
from typing import Any
import uuid
import weakref
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import CourseStatus, OutlineStatus, QuestionReviewStatus, QuizSessionStatus, QuizSessionType, UserRole
from app.core.errors import PlatformError, utc_now_iso
from app.models.entities import Course, Enrollment, LearningEvent, OutlineVersion, QuestionBankItem, QuizSession, TutorMessage, User, VideoResource, WrongQuestionRecord

from app.services.student.study import ensure_course_learning_access, touch_user_study_streak

logger = logging.getLogger(__name__)

_QUIZ_LOCK_GUARD = threading.Lock()
_QUIZ_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()


class _ReleasableLock:
    """可弱引用的轻量线程锁包装器，避免锁字典随场次无限增长。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._lock.release()


def _get_quiz_lock(key: str) -> _ReleasableLock:
    with _QUIZ_LOCK_GUARD:
        lock = _QUIZ_LOCKS.get(key)
        if lock is None:
            lock = _ReleasableLock()
            _QUIZ_LOCKS[key] = lock
        return lock

def _resolve_chapter_context(
    db: Session,
    course_id: str,
    *,
    video_id: str | None = None,
    chapter_id: str | None = None,
) -> tuple[str, str | None, set[str], str, str]:
    """返回 (章节标题, 所属 video_id, 同视频章节 ID 集合, 视频标题, 简要上下文)。"""
    videos = db.scalars(select(VideoResource).where(VideoResource.course_id == course_id)).all()
    vid_map = {v.id: v for v in videos}
    ver_ids = [v.published_version_id for v in videos if v.published_version_id]
    ver_by_vid: dict[str, OutlineVersion] = {}
    if ver_ids:
        for ver in db.scalars(select(OutlineVersion).where(OutlineVersion.id.in_(ver_ids))).all():
            ver_by_vid[ver.video_id] = ver

    matched_title = ""
    resolved_vid = video_id if (video_id and video_id in vid_map) else None
    if chapter_id and not resolved_vid:
        for vid, ver in ver_by_vid.items():
            for ch in ver.chapters_json or []:
                if ch.get("chapter_id") == chapter_id:
                    resolved_vid = vid
                    matched_title = str(ch.get("title") or "").strip()
                    break
            if resolved_vid:
                break
    elif chapter_id and resolved_vid and resolved_vid in ver_by_vid:
        for ch in ver_by_vid[resolved_vid].chapters_json or []:
            if ch.get("chapter_id") == chapter_id:
                matched_title = str(ch.get("title") or "").strip()
                break

    vid_chapter_ids: set[str] = set()
    video_title = ""
    ref_context = ""
    if resolved_vid and resolved_vid in vid_map:
        video_obj = vid_map[resolved_vid]
        video_title = video_obj.title
        parts: list[str] = []
        if resolved_vid in ver_by_vid:
            for ch in ver_by_vid[resolved_vid].chapters_json or []:
                cid = ch.get("chapter_id")
                if cid:
                    vid_chapter_ids.add(str(cid))
                if not chapter_id or cid == chapter_id:
                    ct = str(ch.get("title") or "").strip()
                    cs = str(ch.get("summary") or "").strip()
                    if ct or cs:
                        parts.append(f"{ct}：{cs}".strip("："))
        segs = [str(s.get("text") or "").strip() for s in (video_obj.transcript_json or []) if str(s.get("text") or "").strip()]
        if segs:
            parts.append("\n".join(segs[:16]))
        ref_context = "\n\n".join(parts)[:1500]
    return matched_title, resolved_vid, vid_chapter_ids, video_title, ref_context


async def start_student_quiz_session(
    db: Session,
    *,
    user: User,
    course_id: str,
    session_type: str,
    video_id: str | None = None,
    chapter_id: str | None = None,
    wrong_record_ids: list[str] | None = None,
    count: int = 4,
    request_id: str | None = None,
) -> QuizSession:
    course = db.get(Course, course_id)
    if not course:
        raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
    ensure_course_learning_access(
        db,
        course=course,
        user=user,
        not_published_msg="该课程尚未发布，暂不可参加测验",
        not_enrolled_msg="您尚未选修该课程，请先选修后再参加测验",
    )

    questions_snapshot: list[dict[str, Any]] = []
    title = "课程章节自测"

    if session_type == QuizSessionType.WRONG_RETRY:
        title = "错题本专项重练"
        wr_stmt = select(WrongQuestionRecord).where(
            WrongQuestionRecord.user_id == user.id,
            WrongQuestionRecord.course_id == course_id,
        )
        if wrong_record_ids:
            wr_stmt = wr_stmt.where(WrongQuestionRecord.id.in_(wrong_record_ids))
        else:
            wr_stmt = wr_stmt.where(WrongQuestionRecord.is_mastered.is_(False)).order_by(
                WrongQuestionRecord.wrong_count.desc()
            )
        wr_rows = list(db.scalars(wr_stmt).all())
        if not wrong_record_ids:
            wr_rows = wr_rows[:count]
        raw_snaps = [dict(r.question_snapshot_json or {}) for r in wr_rows if r.question_snapshot_json]
        questions_snapshot = _assign_question_ids(raw_snaps)

    elif session_type == QuizSessionType.PERSONALIZED:
        title = "个性化薄弱点强化测验"
        wrongs = db.scalars(
            select(WrongQuestionRecord)
            .where(
                WrongQuestionRecord.user_id == user.id,
                WrongQuestionRecord.course_id == course_id,
                WrongQuestionRecord.is_mastered.is_(False),
            )
            .order_by(WrongQuestionRecord.wrong_count.desc())
        ).all()
        recent_asks = db.scalars(
            select(TutorMessage)
            .where(TutorMessage.user_id == user.id, TutorMessage.course_id == course_id, TutorMessage.role == "user")
            .order_by(TutorMessage.created_at.desc())
        ).all()
        learner_profile = {
            "weak_knowledge_points": [w.knowledge_point for w in wrongs[:5]],
            "recent_wrong_question_stems": [w.question_snapshot_json.get("stem", "") for w in wrongs[:3]],
            "recent_asked_questions": [m.content for m in recent_asks[:4]],
        }
        ai_res = await ai_client.generate_assessments(
            {
                "course_id": course_id,
                "mode": "personalized_diagnostic",
                "scope": {"count": min(20, count), "difficulty": "mixed"},
                "learner_profile": learner_profile,
            },
            request_id=request_id,
            caller_role=user.role,
            caller_id=user.id,
        )
        questions_snapshot = _assign_question_ids(ai_res.get("questions", []))
    else:
        ch_title, resolved_vid, vid_chapter_ids, video_title, ref_context = _resolve_chapter_context(
            db,
            course_id,
            video_id=video_id,
            chapter_id=chapter_id,
        )
        if chapter_id:
            title = f"章节随堂测验 · {ch_title}" if ch_title else "章节随堂测验"
        elif video_title:
            title = f"随堂测验 · {video_title}"

        bank_q = db.scalars(
            select(QuestionBankItem).where(
                QuestionBankItem.course_id == course_id,
                QuestionBankItem.review_status == QuestionReviewStatus.APPROVED,
            )
        ).all()

        selected_q: list[QuestionBankItem] = []
        if chapter_id or resolved_vid:
            exact_ch = [q for q in bank_q if chapter_id and q.chapter_id == chapter_id]
            same_video = [
                q
                for q in bank_q
                if resolved_vid
                and (q.video_id == resolved_vid or (q.chapter_id and q.chapter_id in vid_chapter_ids))
                and q not in exact_ch
            ]
            course_general = [
                q
                for q in bank_q
                if not q.video_id and not q.chapter_id and q not in exact_ch and q not in same_video
            ]
            selected_q = (exact_ch + same_video + course_general)[:count]
        else:
            selected_q = list(bank_q)[:count]

        for q_item in selected_q:
            questions_snapshot.append(_serialize_bank_question(q_item))

        if len(questions_snapshot) < count:
            scope_payload: dict[str, Any] = {
                "chapter_ids": [chapter_id] if chapter_id else list(vid_chapter_ids),
                "count": min(20, count - len(questions_snapshot)),
            }
            if resolved_vid:
                scope_payload["video_id"] = resolved_vid
                scope_payload["video_ids"] = [resolved_vid]
                scope_payload["video_title"] = video_title
                if ref_context:
                    scope_payload["reference_context"] = ref_context
            if ch_title:
                scope_payload["knowledge_points"] = [ch_title]
            try:
                ai_res = await ai_client.generate_assessments(
                    {
                        "course_id": course_id,
                        "mode": "chapter_practice",
                        "scope": scope_payload,
                    },
                    request_id=request_id,
                    caller_role=user.role,
                    caller_id=user.id,
                )
                questions_snapshot.extend(_assign_question_ids(ai_res.get("questions", [])))
            except PlatformError as exc:
                if not questions_snapshot:
                    raise
                logger.warning(
                    "AI supplementary question generation skipped (%s: %s); proceeding with %d approved bank question(s).",
                    exc.code,
                    exc.message,
                    len(questions_snapshot),
                )

    if not questions_snapshot:
        raise PlatformError("NO_QUESTIONS_AVAILABLE", "当前暂无可用试题，请稍后再试", status_code=400)

    session = QuizSession(
        course_id=course_id,
        user_id=user.id,
        session_type=session_type,
        title=title,
        questions_snapshot_json=questions_snapshot,
    )
    db.add(session)
    db.commit()
    return session


def _matches_wrong_question(snap: dict[str, Any], qid: str, q_stem: str | None) -> bool:
    return bool((snap.get("id") and snap.get("id") == qid) or (q_stem and snap.get("stem") == q_stem))


def submit_student_quiz_session(
    db: Session,
    *,
    user: User,
    session_id: str,
    answers: dict[str, list[str]],
) -> QuizSession:
    sub_lock = _get_quiz_lock(f"quiz_submit:{session_id}")
    with sub_lock:
        session = db.get(QuizSession, session_id)
        if not session or session.user_id != user.id:
            raise PlatformError("QUIZ_SESSION_NOT_FOUND", "测验场次不存在", status_code=404)
        course = db.get(Course, session.course_id)
        if course:
            ensure_course_learning_access(
                db,
                course=course,
                user=user,
                not_published_msg="该课程尚未发布，暂不可提交测验",
                not_enrolled_msg="您尚未选修该课程，暂不可提交测验",
            )
        db.refresh(session)
        if session.status == QuizSessionStatus.SUBMITTED:
            return session

        questions = session.questions_snapshot_json or []
        per_score = 100.0 / max(1, len(questions))
        earned = 0.0
        details: list[dict[str, Any]] = []
        created_wrong_records: list[WrongQuestionRecord] = []

        for q in questions:
            qid = q["id"]
            q_stem = q.get("stem")
            std_ans = sorted(str(x).upper() for x in (q.get("answer") or []))
            user_ans = sorted(str(x).upper() for x in (answers.get(qid) or []))
            is_correct = std_ans == user_ans
            if is_correct:
                earned += per_score
                wrong_candidates = list(
                    db.scalars(
                        select(WrongQuestionRecord).where(
                            WrongQuestionRecord.user_id == user.id,
                            WrongQuestionRecord.course_id == session.course_id,
                            WrongQuestionRecord.is_mastered.is_(False),
                        )
                    ).all()
                )
                for cand in wrong_candidates:
                    if _matches_wrong_question(cand.question_snapshot_json or {}, qid, q_stem):
                        cand.is_mastered = True
                        cand.updated_at = utc_now_iso()
            else:
                kp = q.get("knowledge_point", "核心概念")
                candidates = list(
                    db.scalars(
                        select(WrongQuestionRecord).where(
                            WrongQuestionRecord.user_id == user.id,
                            WrongQuestionRecord.course_id == session.course_id,
                            WrongQuestionRecord.knowledge_point == kp,
                        )
                    ).all()
                )
                candidates.extend(
                    rec for rec in created_wrong_records if rec.knowledge_point == kp
                )
                matched_wrong: WrongQuestionRecord | None = None
                for cand in candidates:
                    if _matches_wrong_question(cand.question_snapshot_json or {}, qid, q_stem):
                        matched_wrong = cand
                        break
                if matched_wrong is not None:
                    matched_wrong.wrong_count += 1
                    matched_wrong.is_mastered = False
                    matched_wrong.last_wrong_answer_json = user_ans
                    matched_wrong.updated_at = utc_now_iso()
                else:
                    new_wrong = WrongQuestionRecord(
                        user_id=user.id,
                        course_id=session.course_id,
                        knowledge_point=kp,
                        question_snapshot_json=q,
                        last_wrong_answer_json=user_ans,
                        wrong_count=1,
                        is_mastered=False,
                    )
                    db.add(new_wrong)
                    created_wrong_records.append(new_wrong)

            details.append({
                "question_id": qid,
                "stem": q.get("stem"),
                "user_answer": user_ans,
                "standard_answer": std_ans,
                "is_correct": is_correct,
                "explanation": q.get("explanation", ""),
                "knowledge_point": q.get("knowledge_point", ""),
                "chapter_id": q.get("chapter_id"),
            })

        submitted_at = utc_now_iso()
        final_score = round(earned, 1)
        claim_res = db.execute(
            update(QuizSession)
            .where(
                QuizSession.id == session_id,
                QuizSession.user_id == user.id,
                QuizSession.status == QuizSessionStatus.IN_PROGRESS,
            )
            .values(
                answers_json=answers,
                grading_detail_json=details,
                score=final_score,
                status=QuizSessionStatus.SUBMITTED,
                submitted_at=submitted_at,
            )
        )
        if (claim_res.rowcount or 0) != 1:
            db.rollback()
            existing = db.get(QuizSession, session_id)
            if existing and existing.status == QuizSessionStatus.SUBMITTED:
                return existing
            raise PlatformError("QUIZ_SUBMIT_CONFLICT", "测验提交发生并发冲突，请重试", status_code=409)

        for rec in created_wrong_records:
            db.add(rec)
        touch_user_study_streak(db, user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = db.get(QuizSession, session_id)
            if existing and existing.status == QuizSessionStatus.SUBMITTED:
                return existing
            raise PlatformError("QUIZ_SUBMIT_CONFLICT", "测验提交发生并发冲突，请重试", status_code=409)
        db.refresh(session)
        return session


def query_wrong_questions(
    db: Session,
    *,
    user: User,
    course_id: str | None = None,
    knowledge_point: str | None = None,
    include_mastered: bool = True,
) -> list[dict[str, Any]]:
    stmt = select(WrongQuestionRecord).where(WrongQuestionRecord.user_id == user.id)
    if course_id:
        stmt = stmt.where(WrongQuestionRecord.course_id == course_id)
    if knowledge_point and knowledge_point.strip():
        stmt = stmt.where(WrongQuestionRecord.knowledge_point.ilike(f"%{knowledge_point.strip()}%"))
    if not include_mastered:
        stmt = stmt.where(WrongQuestionRecord.is_mastered.is_(False))

    rows = db.scalars(stmt.order_by(WrongQuestionRecord.updated_at.desc())).all()
    return [
        {
            "id": r.id,
            "course_id": r.course_id,
            "knowledge_point": r.knowledge_point,
            "question": r.question_snapshot_json,
            "last_wrong_answer": r.last_wrong_answer_json,
            "wrong_count": r.wrong_count,
            "is_mastered": r.is_mastered,
            "review_note": r.review_note,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


def patch_wrong_question_record(
    db: Session,
    *,
    user: User,
    record_id: str,
    is_mastered: bool | None,
    review_note: str | None,
) -> dict[str, Any]:
    rec = db.get(WrongQuestionRecord, record_id)
    if not rec or rec.user_id != user.id:
        raise PlatformError("WRONG_RECORD_NOT_FOUND", "错题记录不存在", status_code=404)
    if is_mastered is not None:
        rec.is_mastered = is_mastered
    if review_note is not None:
        rec.review_note = review_note
    rec.updated_at = utc_now_iso()
    db.commit()
    return {"id": rec.id, "is_mastered": rec.is_mastered, "review_note": rec.review_note}


def delete_wrong_question_record(
    db: Session,
    *,
    user: User,
    record_id: str,
) -> None:
    rec = db.get(WrongQuestionRecord, record_id)
    if not rec or rec.user_id != user.id:
        raise PlatformError("WRONG_RECORD_NOT_FOUND", "错题记录不存在", status_code=404)
    db.delete(rec)
    db.commit()


async def build_student_dashboard(
    db: Session,
    *,
    user: User,
    request_id: str | None = None,
) -> dict[str, Any]:
    enrollments = list(db.scalars(select(Enrollment).where(Enrollment.student_id == user.id)).all())
    events = list(db.scalars(select(LearningEvent).where(LearningEvent.user_id == user.id)).all())
    total_study_minutes = round(sum(e.watched_seconds for e in events) / 60.0, 1)
    completed_video_ids = {e.video_id for e in events if e.completed and e.video_id}

    sessions = db.scalars(
        select(QuizSession)
        .where(QuizSession.user_id == user.id, QuizSession.status == QuizSessionStatus.SUBMITTED)
        .order_by(QuizSession.submitted_at.asc())
    ).all()
    score_curve = [
        {"session_id": s.id, "title": s.title, "score": s.score, "submitted_at": s.submitted_at}
        for s in sessions[-10:]
    ]

    wrongs = db.scalars(
        select(WrongQuestionRecord).where(
            WrongQuestionRecord.user_id == user.id,
            WrongQuestionRecord.is_mastered.is_(False),
        )
    ).all()
    weak_points = list({w.knowledge_point for w in wrongs})

    enrolled_course_ids = [e.course_id for e in enrollments]

    published_videos = (
        list(
            db.scalars(
                select(VideoResource).where(
                    VideoResource.course_id.in_(enrolled_course_ids),
                    VideoResource.outline_status == OutlineStatus.PUBLISHED,
                    VideoResource.is_hidden.is_(False),
                )
            ).all()
        )
        if enrolled_course_ids
        else []
    )
    ver_ids = [v.published_version_id for v in published_videos if v.published_version_id]
    ver_map = (
        {v.id: v for v in db.scalars(select(OutlineVersion).where(OutlineVersion.id.in_(ver_ids))).all()}
        if ver_ids
        else {}
    )

    candidates: list[dict[str, Any]] = []
    completed_item_ids: list[str] = []
    for vid in published_videos:
        ver = ver_map.get(vid.published_version_id or "")
        if not ver:
            continue
        for ch in ver.chapters_json:
            ch_id = ch.get("chapter_id")
            if vid.id in completed_video_ids and ch_id:
                completed_item_ids.append(ch_id)
            candidates.append({
                "item_id": ch_id,
                "item_type": "chapter",
                "course_id": vid.course_id,
                "video_id": vid.id,
                "chapter_id": ch_id,
                "start_sec": ch.get("start_sec", 0),
                "title": f"{vid.title} · {ch.get('title')}",
                "knowledge_points": ch.get("knowledge_points") or [],
            })

    rec_items: list[dict[str, Any]] = []
    if candidates and enrolled_course_ids:
        recent_asks = db.scalars(
            select(TutorMessage)
            .where(TutorMessage.user_id == user.id, TutorMessage.role == "user")
            .order_by(TutorMessage.created_at.desc())
            .limit(4)
        ).all()
        rec_res = await ai_client.generate_recommendations(
            {
                "course_id": enrolled_course_ids[0] if len(enrolled_course_ids) == 1 else "global",
                "candidate_items": candidates,
                "learner_history": {
                    "completed_item_ids": completed_item_ids,
                    "weak_knowledge_points": weak_points,
                    "recent_asked_topics": [m.content[:20] for m in recent_asks],
                },
                "top_k": 4,
            },
            request_id=request_id,
            caller_role=user.role,
            caller_id=user.id,
        )
        rec_items = rec_res.get("items", [])

    course_map = (
        {
            c.id: c
            for c in db.scalars(select(Course).where(Course.id.in_([e.course_id for e in enrollments]))).all()
        }
        if enrollments
        else {}
    )
    course_cards = [
        {
            "course_id": enr.course_id,
            "title": course_map[enr.course_id].title,
            "category": course_map[enr.course_id].category,
            "cover_url": course_map[enr.course_id].cover_url,
            "progress_pct": enr.progress_pct,
        }
        for enr in enrollments
        if enr.course_id in course_map
    ]

    return {
        "study_minutes": total_study_minutes,
        "streak_days": user.streak_days,
        "last_study_date": user.last_study_date,
        "enrolled_courses": course_cards,
        "quiz_score_curve": score_curve,
        "unmastered_wrong_count": len(wrongs),
        "weak_knowledge_points": weak_points,
        "recommendations": rec_items,
    }


def sanitize_session_for_student(session: QuizSession) -> dict[str, Any]:
    """下发前端作答时剥离标准答案字段防止泄题。"""
    sanitized_questions = [
        {
            "id": q["id"],
            "question_type": q["question_type"],
            "stem": q["stem"],
            "options": q["options"],
            "difficulty": q.get("difficulty", "medium"),
            "knowledge_point": q.get("knowledge_point", ""),
            "chapter_id": q.get("chapter_id"),
        }
        for q in session.questions_snapshot_json
    ]
    return {
        "session_id": session.id,
        "title": session.title,
        "session_type": session.session_type,
        "created_at": session.created_at,
        "questions": sanitized_questions,
    }


def _serialize_bank_question(q: QuestionBankItem) -> dict[str, Any]:
    return {
        "id": q.id,
        "question_type": q.question_type,
        "stem": q.stem,
        "options": q.options_json,
        "answer": q.answer_json,
        "explanation": q.explanation,
        "difficulty": q.difficulty,
        "knowledge_point": q.knowledge_point,
        "chapter_id": q.chapter_id,
    }


def _assign_question_ids(raw_questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": q.get("id") or f"aiq_{uuid.uuid4().hex[:8]}",
            "question_type": q.get("question_type", "single_choice"),
            "stem": q.get("stem", ""),
            "options": q.get("options", []),
            "answer": q.get("answer", ["A"]),
            "explanation": q.get("explanation", ""),
            "difficulty": q.get("difficulty", "medium"),
            "knowledge_point": q.get("knowledge_point", "核心概念"),
            "chapter_id": q.get("chapter_id"),
        }
        for q in raw_questions
    ]
