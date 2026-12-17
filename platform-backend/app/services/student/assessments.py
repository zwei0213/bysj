"""学生测验评估域：随堂自测/错题重练/诊断练习、判分、错题本与仪表盘推荐。"""

from datetime import datetime, timezone
import logging
import re
import threading
from typing import Any
import uuid
import weakref
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import DocumentIndexStatus, ExamPaperStatus, OutlineStatus, QuizSessionStatus, QuizSessionType, UserRole
from app.core.errors import PlatformError, utc_now_iso
from app.models.entities import ClassGroup, Course, CourseDocument, CourseExam, Enrollment, LearningEvent, OutlineVersion, QuizSession, TutorMessage, User, VideoResource, WrongQuestionRecord

from app.services.student.study import ensure_course_learning_access, parse_flexible_datetime, touch_user_study_streak

logger = logging.getLogger(__name__)

_QUIZ_LOCK_GUARD = threading.Lock()
_QUIZ_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_EXAM_SUBMIT_GRACE_SECONDS = 30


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
) -> tuple[str, str | None, list[str], list[dict[str, str]], list[str], str, str]:
    """返回 (章节标题, 所属 video_id, 章节 ID 列表, 章节描述列表, 目标知识点列表, 视频标题, 简要上下文)。"""
    videos = db.scalars(
        select(VideoResource).where(
            VideoResource.course_id == course_id,
            VideoResource.is_hidden.is_(False),
            VideoResource.outline_status == OutlineStatus.PUBLISHED,
        )
    ).all()
    vid_map = {v.id: v for v in videos}
    ver_ids = [v.published_version_id for v in videos if v.published_version_id]
    ver_by_vid: dict[str, OutlineVersion] = {}
    if ver_ids:
        for ver in db.scalars(select(OutlineVersion).where(OutlineVersion.id.in_(ver_ids))).all():
            ver_by_vid[ver.video_id] = ver

    matched_title = ""
    matched_ch: dict[str, Any] | None = None
    resolved_vid = video_id if (video_id and video_id in vid_map) else None
    if chapter_id and not resolved_vid:
        for vid, ver in ver_by_vid.items():
            for ch in ver.chapters_json or []:
                if ch.get("chapter_id") == chapter_id:
                    resolved_vid = vid
                    matched_ch = ch
                    matched_title = str(ch.get("title") or "").strip()
                    break
            if resolved_vid:
                break
    elif chapter_id and resolved_vid and resolved_vid in ver_by_vid:
        for ch in ver_by_vid[resolved_vid].chapters_json or []:
            if ch.get("chapter_id") == chapter_id:
                matched_ch = ch
                matched_title = str(ch.get("title") or "").strip()
                break

    chapter_ids: list[str] = []
    chapter_pairs: list[dict[str, str]] = []
    knowledge_points: list[str] = []

    def _add_kp(val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in knowledge_points:
            knowledge_points.append(s)

    video_title = ""
    ref_context = ""
    if resolved_vid and resolved_vid in vid_map:
        video_obj = vid_map[resolved_vid]
        video_title = video_obj.title
        parts: list[str] = []
        chapters = list(ver_by_vid[resolved_vid].chapters_json or []) if resolved_vid in ver_by_vid else []

        if chapter_id and matched_ch is not None:
            chapter_ids = [str(chapter_id)]
            if matched_title:
                chapter_pairs = [{"chapter_id": str(chapter_id), "title": matched_title}]
            for kp in matched_ch.get("knowledge_points") or []:
                _add_kp(kp)
            _add_kp(matched_title)
            cs = str(matched_ch.get("summary") or "").strip()
            if matched_title or cs:
                parts.append(f"{matched_title}：{cs}".strip("："))
        else:
            if chapter_id:
                chapter_ids = [str(chapter_id)]
            for ch in chapters[:6]:
                cid = str(ch.get("chapter_id") or "").strip()
                ct = str(ch.get("title") or "").strip()
                cs = str(ch.get("summary") or "").strip()
                if cid:
                    if not chapter_id:
                        chapter_ids.append(cid)
                    if ct:
                        chapter_pairs.append({"chapter_id": cid, "title": ct})
                for kp in ch.get("knowledge_points") or []:
                    _add_kp(kp)
                _add_kp(ct)
                if ct or cs:
                    parts.append(f"{ct}：{cs}".strip("："))

        raw_segs = list(video_obj.transcript_json or [])
        filtered_segs: list[str] = []
        if matched_ch is not None:
            ch_start = int(matched_ch.get("start_sec") or 0)
            ch_end = int(matched_ch.get("end_sec") or 0)
            if ch_end > ch_start:
                for seg in raw_segs:
                    txt = str(seg.get("text") or "").strip()
                    if not txt:
                        continue
                    s_start = int(seg.get("start_sec") or 0)
                    s_end = int(seg.get("end_sec") or s_start)
                    if s_end >= ch_start and s_start <= ch_end:
                        filtered_segs.append(txt)
        if not filtered_segs:
            filtered_segs = [str(s.get("text") or "").strip() for s in raw_segs if str(s.get("text") or "").strip()][:20]
        if filtered_segs:
            parts.append("\n".join(filtered_segs[:20]))
        ref_context = "\n\n".join(parts)[:1800]
        if not knowledge_points and video_title:
            _add_kp(video_title)
    elif chapter_id:
        chapter_ids = [str(chapter_id)]

    if not resolved_vid and not chapter_id:
        docs = db.scalars(
            select(CourseDocument).where(
                CourseDocument.course_id == course_id,
                CourseDocument.index_status != DocumentIndexStatus.REMOVED,
            )
        ).all()
        doc_parts: list[str] = []
        for d in docs[:6]:
            if d.title:
                _add_kp(d.title)
            body = str(d.content_text or "").strip()
            if body:
                doc_parts.append(f"《{d.title}》\n{body[:500]}")
        if doc_parts and not ref_context:
            ref_context = "\n\n".join(doc_parts)[:1800]
        if not knowledge_points:
            course_obj = db.get(Course, course_id)
            if course_obj:
                _add_kp(course_obj.title)
                if course_obj.category:
                    _add_kp(course_obj.category)

    return matched_title, resolved_vid, chapter_ids, chapter_pairs, knowledge_points, video_title, ref_context


def _to_utc_dt(raw: str | None) -> datetime | None:
    dt = parse_flexible_datetime(raw)
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _is_exam_session_expired(
    session: QuizSession,
    exam: CourseExam,
    *,
    now_dt: datetime,
    grace_seconds: int = 0,
) -> bool:
    end_dt = _to_utc_dt(exam.end_at)
    if end_dt and (now_dt - end_dt).total_seconds() > grace_seconds:
        return True
    if exam.duration_minutes and exam.duration_minutes > 0:
        started_dt = _to_utc_dt(session.created_at)
        if started_dt and (now_dt - started_dt).total_seconds() > exam.duration_minutes * 60 + grace_seconds:
            return True
    return False


def _auto_close_expired_exam_sessions(
    db: Session,
    sessions: list[QuizSession],
    exam_map: dict[str, CourseExam],
    *,
    now_dt: datetime,
    grace_seconds: int = _EXAM_SUBMIT_GRACE_SECONDS,
) -> None:
    dirty = False
    for s in sessions:
        if s.status != QuizSessionStatus.IN_PROGRESS or not s.exam_id:
            continue
        exam = exam_map.get(s.exam_id)
        if (
            not exam
            or exam.status != ExamPaperStatus.PUBLISHED
            or _is_exam_session_expired(s, exam, now_dt=now_dt, grace_seconds=grace_seconds)
        ):
            s.status = QuizSessionStatus.SUBMITTED
            s.score = 0.0
            s.submitted_at = utc_now_iso()
            dirty = True
    if dirty:
        db.commit()


def _evaluate_exam_availability(
    exam: CourseExam,
    *,
    now_dt: datetime,
    submitted_count: int,
    has_in_progress: bool,
) -> tuple[bool, str]:
    if exam.status != ExamPaperStatus.PUBLISHED:
        return False, "测验已截止"
    start_dt = _to_utc_dt(exam.start_at)
    if start_dt and now_dt < start_dt:
        return False, "未到开放时间"
    end_dt = _to_utc_dt(exam.end_at)
    if end_dt and now_dt > end_dt:
        return False, "已过截止时间"
    if exam.max_attempts > 0 and submitted_count >= exam.max_attempts and not has_in_progress:
        return False, "已达到作答次数上限"
    return True, ""


def list_student_course_exams(
    db: Session,
    *,
    user: User,
    course_id: str,
) -> list[dict[str, Any]]:
    course = db.get(Course, course_id)
    if not course:
        raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
    ensure_course_learning_access(
        db,
        course=course,
        user=user,
        not_published_msg="该课程尚未发布，暂不可查看测验",
        not_enrolled_msg="您尚未选修该课程，请先选修后再查看测验",
    )
    enr = db.scalar(select(Enrollment).where(Enrollment.course_id == course_id, Enrollment.student_id == user.id))
    is_privileged = user.role == UserRole.ADMIN or course.teacher_id == user.id
    student_class_id = enr.class_id if enr else None

    exams = db.scalars(
        select(CourseExam)
        .where(
            CourseExam.course_id == course_id,
            CourseExam.status.in_([ExamPaperStatus.PUBLISHED, ExamPaperStatus.CLOSED]),
        )
        .order_by(CourseExam.published_at.desc(), CourseExam.created_at.desc())
    ).all()
    if not exams:
        return []

    sessions = db.scalars(
        select(QuizSession)
        .where(QuizSession.course_id == course_id, QuizSession.user_id == user.id, QuizSession.exam_id.is_not(None))
        .order_by(QuizSession.created_at.desc())
    ).all()
    sess_by_exam: dict[str, list[QuizSession]] = {}
    for s in sessions:
        if s.exam_id:
            sess_by_exam.setdefault(s.exam_id, []).append(s)

    class_name_map = {
        cl.id: cl.name
        for cl in db.scalars(select(ClassGroup).where(ClassGroup.course_id == course_id)).all()
    }
    now_dt = datetime.now(timezone.utc)
    result: list[dict[str, Any]] = []
    for exam in exams:
        target_cids = exam.target_class_ids_json or []
        my_sessions = sess_by_exam.get(exam.id, [])
        if not is_privileged and target_cids and student_class_id not in target_cids and not my_sessions:
            continue

        submitted_rows = [s for s in my_sessions if s.status == QuizSessionStatus.SUBMITTED]
        expired_in_progress = [
            s
            for s in my_sessions
            if s.status == QuizSessionStatus.IN_PROGRESS
            and _is_exam_session_expired(
                s, exam, now_dt=now_dt, grace_seconds=_EXAM_SUBMIT_GRACE_SECONDS
            )
        ]
        in_progress = next(
            (
                s
                for s in my_sessions
                if s.status == QuizSessionStatus.IN_PROGRESS
                and not _is_exam_session_expired(
                    s, exam, now_dt=now_dt, grace_seconds=_EXAM_SUBMIT_GRACE_SECONDS
                )
            ),
            None,
        )
        used_attempts = len(submitted_rows) + len(expired_in_progress)
        best_score = max((float(s.score or 0.0) for s in submitted_rows), default=None) if submitted_rows else None
        can_start, reason = _evaluate_exam_availability(
            exam,
            now_dt=now_dt,
            submitted_count=used_attempts,
            has_in_progress=in_progress is not None,
        )
        remaining = (
            max(0, exam.max_attempts - used_attempts)
            if exam.max_attempts > 0
            else None
        )
        result.append(
            {
                "id": exam.id,
                "course_id": exam.course_id,
                "title": exam.title,
                "description": exam.description,
                "question_count": len(exam.questions_snapshot_json or exam.question_ids_json or []),
                "duration_minutes": exam.duration_minutes,
                "start_at": exam.start_at,
                "end_at": exam.end_at,
                "max_attempts": exam.max_attempts,
                "target_classes": [{"id": cid, "name": class_name_map.get(cid, cid)} for cid in target_cids],
                "status": exam.status,
                "my_attempts": used_attempts,
                "remaining_attempts": remaining,
                "best_score": best_score,
                "in_progress_session_id": in_progress.id if in_progress else None,
                "can_start": can_start,
                "availability_reason": reason,
            }
        )
    return result


async def start_student_quiz_session(
    db: Session,
    *,
    user: User,
    course_id: str,
    session_type: str,
    exam_id: str | None = None,
    video_id: str | None = None,
    chapter_id: str | None = None,
    wrong_record_ids: list[str] | None = None,
    count: int = 4,
    force_new: bool = False,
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
    title = f"课程随堂测试 · {course.title}"
    resolved_session_type = session_type
    resolved_exam_id: str | None = None
    resolved_session_video_id: str | None = video_id
    resolved_session_chapter_id: str | None = chapter_id

    if exam_id or session_type == QuizSessionType.TEACHER_EXAM:
        if not exam_id:
            raise PlatformError("EXAM_ID_REQUIRED", "请指定要参加的测验试卷", status_code=400)
        exam = db.get(CourseExam, exam_id)
        if not exam or exam.course_id != course_id:
            raise PlatformError("EXAM_NOT_FOUND", "测验试卷不存在或不属于当前课程", status_code=404)

        is_privileged = user.role == UserRole.ADMIN or course.teacher_id == user.id
        enr = db.scalar(select(Enrollment).where(Enrollment.course_id == course_id, Enrollment.student_id == user.id))
        target_cids = exam.target_class_ids_json or []
        if not is_privileged and target_cids and (not enr or enr.class_id not in target_cids):
            raise PlatformError("EXAM_TARGET_MISMATCH", "您所在班级不在本次测验适用对象范围内", status_code=403)

        if exam.status != ExamPaperStatus.PUBLISHED:
            raise PlatformError("EXAM_NOT_OPEN", "该测验尚未发布或已截止", status_code=400)
        now_dt = datetime.now(timezone.utc)
        start_dt = _to_utc_dt(exam.start_at)
        if start_dt and now_dt < start_dt:
            raise PlatformError("EXAM_NOT_STARTED", "尚未到测验开放时间", status_code=400)
        end_dt = _to_utc_dt(exam.end_at)
        if end_dt and now_dt > end_dt:
            raise PlatformError("EXAM_ENDED", "已过本次测验截止时间", status_code=400)

        existing_sessions = db.scalars(
            select(QuizSession)
            .where(QuizSession.user_id == user.id, QuizSession.exam_id == exam.id)
            .order_by(QuizSession.created_at.desc())
        ).all()
        active_in_progress: QuizSession | None = None
        used_attempts = 0
        expired_closed = False
        for s in existing_sessions:
            if s.status == QuizSessionStatus.SUBMITTED:
                used_attempts += 1
            elif s.status == QuizSessionStatus.IN_PROGRESS:
                if _is_exam_session_expired(
                    s, exam, now_dt=now_dt, grace_seconds=_EXAM_SUBMIT_GRACE_SECONDS
                ):
                    s.status = QuizSessionStatus.SUBMITTED
                    s.score = 0.0
                    s.submitted_at = utc_now_iso()
                    expired_closed = True
                    used_attempts += 1
                elif active_in_progress is None:
                    active_in_progress = s
        if expired_closed:
            db.commit()
        if active_in_progress:
            return active_in_progress

        if exam.max_attempts > 0 and used_attempts >= exam.max_attempts:
            raise PlatformError("EXAM_ATTEMPT_LIMIT_REACHED", "已达到本次测验允许作答次数上限", status_code=400)

        questions_snapshot = [dict(q) for q in (exam.questions_snapshot_json or [])]
        if not questions_snapshot:
            raise PlatformError("NO_QUESTIONS_AVAILABLE", "该试卷暂无有效试题", status_code=400)
        title = exam.title
        resolved_session_type = QuizSessionType.TEACHER_EXAM
        resolved_exam_id = exam.id

    elif session_type == QuizSessionType.WRONG_RETRY:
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
        submitted_sessions = db.scalars(
            select(QuizSession)
            .where(
                QuizSession.user_id == user.id,
                QuizSession.course_id == course_id,
                QuizSession.status == QuizSessionStatus.SUBMITTED,
            )
            .order_by(QuizSession.submitted_at.desc())
        ).all()
        topic_stats: dict[str, list[int]] = {}
        for sess in submitted_sessions[:10]:
            for item in sess.grading_detail_json or []:
                kp = str(item.get("knowledge_point") or "").strip()
                if not kp:
                    continue
                bucket = topic_stats.setdefault(kp, [0, 0])
                bucket[1] += 1
                if item.get("is_correct"):
                    bucket[0] += 1
        mastery_by_topic = {
            kp: round(hit / total, 3)
            for kp, (hit, total) in topic_stats.items()
            if total > 0
        }

        course_events = db.scalars(
            select(LearningEvent)
            .where(LearningEvent.user_id == user.id, LearningEvent.course_id == course_id)
            .order_by(LearningEvent.created_at.desc())
        ).all()
        watched_topics: list[str] = []
        if course_events:
            vid_ids = list({e.video_id for e in course_events if e.video_id})
            vids = (
                {
                    v.id: v
                    for v in db.scalars(
                        select(VideoResource).where(VideoResource.id.in_(vid_ids), VideoResource.is_hidden.is_(False))
                    ).all()
                }
                if vid_ids
                else {}
            )
            ver_ids = [v.published_version_id for v in vids.values() if v.published_version_id]
            vers = (
                {v.id: v for v in db.scalars(select(OutlineVersion).where(OutlineVersion.id.in_(ver_ids))).all()}
                if ver_ids
                else {}
            )
            # 优先收集回看或已定位章节的知识点/标题
            ordered_events = sorted(
                course_events[:40],
                key=lambda e: 0 if e.event_type == "replay_segment" else 1,
            )
            for ev in ordered_events:
                vid = vids.get(ev.video_id or "")
                if not vid:
                    continue
                ver = vers.get(vid.published_version_id or "")
                if ver and ver.chapters_json:
                    pos = int(ev.position_sec or 0)
                    matched_ch = next(
                        (
                            ch
                            for ch in ver.chapters_json
                            if int(ch.get("start_sec") or 0) <= pos <= int(ch.get("end_sec") or 0)
                        ),
                        None,
                    )
                    if matched_ch:
                        for kp in matched_ch.get("knowledge_points") or []:
                            kp_s = str(kp).strip()
                            if kp_s and kp_s not in watched_topics:
                                watched_topics.append(kp_s)
                        ch_title = str(matched_ch.get("title") or "").strip()
                        if ch_title and ch_title not in watched_topics:
                            watched_topics.append(ch_title)
                if vid.title and vid.title not in watched_topics:
                    watched_topics.append(vid.title)
                if len(watched_topics) >= 5:
                    break

        if not (wrongs or mastery_by_topic or recent_asks or watched_topics):
            raise PlatformError("NO_LEARNING_HISTORY", "请进行课程学习", status_code=400)

        learner_profile = {
            "weak_knowledge_points": [w.knowledge_point for w in wrongs[:5]],
            "recent_wrong_question_stems": [w.question_snapshot_json.get("stem", "") for w in wrongs[:3]],
            "recent_asked_questions": [m.content for m in recent_asks[:4]],
            "watched_topics": watched_topics[:5],
            "mastery_by_topic": mastery_by_topic,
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
        (
            ch_title,
            resolved_vid,
            chapter_ids,
            chapter_pairs,
            knowledge_points,
            video_title,
            ref_context,
        ) = _resolve_chapter_context(
            db,
            course_id,
            video_id=video_id,
            chapter_id=chapter_id,
        )
        resolved_session_video_id = resolved_vid
        resolved_session_chapter_id = chapter_id
        if video_id and not resolved_vid:
            raise PlatformError("VIDEO_NOT_FOUND", "指定的课程视频不存在或尚未发布提纲", status_code=404)

        # 同一课程/视频/章节的随堂测试默认复用历史场次，仅在显式 force_new=True 时重新生成
        if not force_new:
            practice_stmt = select(QuizSession).where(
                QuizSession.course_id == course_id,
                QuizSession.user_id == user.id,
                QuizSession.session_type == QuizSessionType.CHAPTER_PRACTICE,
            )
            practice_stmt = (
                practice_stmt.where(QuizSession.video_id == resolved_vid)
                if resolved_vid
                else practice_stmt.where(QuizSession.video_id.is_(None))
            )
            practice_stmt = (
                practice_stmt.where(QuizSession.chapter_id == chapter_id)
                if chapter_id
                else practice_stmt.where(QuizSession.chapter_id.is_(None))
            )
            existing_practice = db.scalars(practice_stmt.order_by(QuizSession.created_at.desc())).first()
            if existing_practice:
                return existing_practice

        if chapter_id:
            title = f"章节随堂测验 · {ch_title}" if ch_title else "章节随堂测验"
        elif video_title:
            title = f"随堂测验 · {video_title}"

        # 本节随堂测验不从题库抽题，与教师端 AI 出题一致直接调用 AI 服务即时命题
        scope_payload: dict[str, Any] = {
            "chapter_ids": chapter_ids,
            "chapters": chapter_pairs,
            "knowledge_points": knowledge_points,
            "question_types": ["single_choice", "multiple_choice", "true_false"],
            "difficulty": "mixed",
            "count": min(20, count),
        }
        if resolved_vid:
            scope_payload["video_id"] = resolved_vid
            scope_payload["video_ids"] = [resolved_vid]
            scope_payload["video_title"] = video_title
        if ref_context:
            scope_payload["reference_context"] = ref_context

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
        questions_snapshot = _assign_question_ids(ai_res.get("questions", []))

    if not questions_snapshot:
        raise PlatformError("NO_QUESTIONS_AVAILABLE", "当前暂无可用试题，请稍后再试", status_code=400)

    session = QuizSession(
        course_id=course_id,
        user_id=user.id,
        exam_id=resolved_exam_id,
        video_id=resolved_session_video_id,
        chapter_id=resolved_session_chapter_id,
        session_type=resolved_session_type,
        title=title,
        questions_snapshot_json=questions_snapshot,
    )
    db.add(session)
    db.commit()
    return session


def list_student_course_quiz_sessions(
    db: Session,
    *,
    user: User,
    course_id: str,
) -> list[dict[str, Any]]:
    course = db.get(Course, course_id)
    if not course:
        raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
    ensure_course_learning_access(
        db,
        course=course,
        user=user,
        not_published_msg="该课程尚未发布，暂不可查看测验记录",
        not_enrolled_msg="您尚未选修该课程，请先选修后再查看测验记录",
    )
    rows = list(
        db.scalars(
            select(QuizSession)
            .where(QuizSession.course_id == course_id, QuizSession.user_id == user.id)
            .order_by(QuizSession.created_at.desc())
        ).all()
    )
    active_exam_ids = {
        s.exam_id for s in rows if s.status == QuizSessionStatus.IN_PROGRESS and s.exam_id
    }
    if active_exam_ids:
        exam_map = {
            e.id: e
            for e in db.scalars(select(CourseExam).where(CourseExam.id.in_(active_exam_ids))).all()
        }
        _auto_close_expired_exam_sessions(db, rows, exam_map, now_dt=datetime.now(timezone.utc))
    return [
        {
            "session_id": s.id,
            "exam_id": s.exam_id,
            "video_id": s.video_id,
            "chapter_id": s.chapter_id,
            "session_type": s.session_type,
            "title": s.title,
            "status": s.status,
            "score": s.score,
            "total_score": s.total_score,
            "question_count": len(s.questions_snapshot_json or []),
            "created_at": s.created_at,
            "submitted_at": s.submitted_at,
        }
        for s in rows
    ]


def get_student_quiz_session(
    db: Session,
    *,
    user: User,
    session_id: str,
) -> dict[str, Any]:
    session = db.get(QuizSession, session_id)
    if not session or session.user_id != user.id:
        raise PlatformError("QUIZ_SESSION_NOT_FOUND", "测验记录不存在", status_code=404)
    course = db.get(Course, session.course_id)
    if course:
        ensure_course_learning_access(
            db,
            course=course,
            user=user,
            not_published_msg="该课程尚未发布，暂不可查看测验记录",
            not_enrolled_msg="您尚未选修该课程，请先选修后再查看测验记录",
        )
    if session.status == QuizSessionStatus.IN_PROGRESS and session.exam_id:
        exam = db.get(CourseExam, session.exam_id)
        _auto_close_expired_exam_sessions(
            db,
            [session],
            {session.exam_id: exam} if exam else {},
            now_dt=datetime.now(timezone.utc),
        )
    return sanitize_session_for_student(session, db=db)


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

        if session.exam_id:
            exam = db.get(CourseExam, session.exam_id)
            if not exam or exam.status != ExamPaperStatus.PUBLISHED:
                raise PlatformError("EXAM_NOT_OPEN", "该测验尚未发布或已关闭，无法提交", status_code=400)
            now_dt = datetime.now(timezone.utc)
            end_dt = _to_utc_dt(exam.end_at)
            if end_dt and (now_dt - end_dt).total_seconds() > _EXAM_SUBMIT_GRACE_SECONDS:
                raise PlatformError("EXAM_ENDED", "已过本次测验截止时间，无法提交", status_code=400)
            if exam.duration_minutes and exam.duration_minutes > 0:
                started_dt = _to_utc_dt(session.created_at)
                if (
                    started_dt
                    and (now_dt - started_dt).total_seconds()
                    > exam.duration_minutes * 60 + _EXAM_SUBMIT_GRACE_SECONDS
                ):
                    raise PlatformError("EXAM_TIME_EXPIRED", "已超过本次测验作答时长限制，无法提交", status_code=400)

        questions = session.questions_snapshot_json or []
        per_score = 100.0 / max(1, len(questions))
        earned = 0.0
        details: list[dict[str, Any]] = []
        created_wrong_records: list[WrongQuestionRecord] = []
        existing_wrong_records = list(
            db.scalars(
                select(WrongQuestionRecord).where(
                    WrongQuestionRecord.user_id == user.id,
                    WrongQuestionRecord.course_id == session.course_id,
                )
            ).all()
        )
        wrong_by_kp: dict[str, list[WrongQuestionRecord]] = {}
        for rec in existing_wrong_records:
            wrong_by_kp.setdefault(rec.knowledge_point, []).append(rec)

        for q in questions:
            qid = q["id"]
            q_stem = q.get("stem")
            std_ans = sorted(str(x).strip().upper() for x in (q.get("answer") or []) if str(x).strip())
            user_ans = sorted(str(x).strip().upper() for x in (answers.get(qid) or []) if str(x).strip())
            is_correct = bool(std_ans) and std_ans == user_ans
            if is_correct:
                earned += per_score
                for cand in existing_wrong_records:
                    if not cand.is_mastered and _matches_wrong_question(cand.question_snapshot_json or {}, qid, q_stem):
                        cand.is_mastered = True
                        cand.updated_at = utc_now_iso()
            else:
                kp = q.get("knowledge_point", "核心概念")
                candidates = list(wrong_by_kp.get(kp, []))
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
    course_map = (
        {
            c.id: c
            for c in db.scalars(select(Course).where(Course.id.in_(enrolled_course_ids))).all()
        }
        if enrolled_course_ids
        else {}
    )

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
                "summary": str(ch.get("summary") or "").strip(),
                "knowledge_points": ch.get("knowledge_points") or [],
            })

    course_docs = (
        list(
            db.scalars(
                select(CourseDocument).where(
                    CourseDocument.course_id.in_(enrolled_course_ids),
                    CourseDocument.index_status != DocumentIndexStatus.REMOVED,
                )
            ).all()
        )
        if enrolled_course_ids
        else []
    )
    for doc in course_docs:
        doc_kp = re.sub(r"\.(pdf|docx?|pptx?|txt|md)$", "", str(doc.title or "").strip(), flags=re.IGNORECASE)
        course_obj = course_map.get(doc.course_id)
        course_prefix = f"{course_obj.title} · " if course_obj else ""
        candidates.append({
            "item_id": f"doc_{doc.id}",
            "item_type": "document",
            "course_id": doc.course_id,
            "video_id": None,
            "chapter_id": None,
            "document_id": doc.id,
            "start_sec": None,
            "title": f"{course_prefix}{doc.title}",
            "summary": str(doc.content_text or "").strip()[:300],
            "knowledge_points": [doc_kp] if doc_kp else [],
        })

    rec_items: list[dict[str, Any]] = []
    if candidates and enrolled_course_ids:
        recent_asks = db.scalars(
            select(TutorMessage)
            .where(TutorMessage.user_id == user.id, TutorMessage.role == "user", TutorMessage.is_blocked.is_(False))
            .order_by(TutorMessage.created_at.desc())
            .limit(6)
        ).all()
        rec_res = await ai_client.generate_recommendations(
            {
                "course_id": enrolled_course_ids[0] if len(enrolled_course_ids) == 1 else "global",
                "candidate_items": candidates,
                "learner_history": {
                    "completed_item_ids": completed_item_ids,
                    "weak_knowledge_points": weak_points,
                    "recent_asked_topics": [m.content.strip()[:120] for m in recent_asks if m.content and m.content.strip()],
                },
                "top_k": 4,
            },
            request_id=request_id,
            caller_role=user.role,
            caller_id=user.id,
        )
        rec_items = rec_res.get("items", [])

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


def sanitize_session_for_student(session: QuizSession, *, db: Session | None = None) -> dict[str, Any]:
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
    duration_minutes: int | None = None
    end_at: str | None = None
    remaining_seconds: int | None = None
    if session.exam_id and db is not None:
        exam = db.get(CourseExam, session.exam_id)
        if exam:
            duration_minutes = exam.duration_minutes
            end_at = exam.end_at
            now_dt = datetime.now(timezone.utc)
            candidates_sec: list[int] = []
            if exam.duration_minutes and exam.duration_minutes > 0:
                started_dt = _to_utc_dt(session.created_at)
                if started_dt:
                    elapsed = (now_dt - started_dt).total_seconds()
                    candidates_sec.append(max(0, int(exam.duration_minutes * 60 - elapsed)))
            end_dt = _to_utc_dt(exam.end_at)
            if end_dt:
                candidates_sec.append(max(0, int((end_dt - now_dt).total_seconds())))
            if candidates_sec:
                remaining_seconds = min(candidates_sec)

    payload: dict[str, Any] = {
        "session_id": session.id,
        "exam_id": session.exam_id,
        "video_id": session.video_id,
        "chapter_id": session.chapter_id,
        "title": session.title,
        "session_type": session.session_type,
        "status": session.status,
        "score": session.score,
        "total_score": session.total_score,
        "submitted_at": session.submitted_at,
        "duration_minutes": duration_minutes,
        "end_at": end_at,
        "remaining_seconds": remaining_seconds if session.status != QuizSessionStatus.SUBMITTED else None,
        "created_at": session.created_at,
        "questions": sanitized_questions,
    }
    if session.status == QuizSessionStatus.SUBMITTED:
        payload["user_answers"] = session.answers_json or {}
        payload["details"] = session.grading_detail_json or []
    return payload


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
