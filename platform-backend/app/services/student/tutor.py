"""学生 AI 助教域：多轮会话、流式与同步问答及质量反馈。"""
import asyncio
from collections.abc import AsyncIterator
import json
from typing import Any
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import CourseStatus, InboxStatus, UserRole
from app.core.errors import PlatformError, utc_now_iso
from app.models.entities import Course, CourseTutorConfig, QualitySample, TutorMessage, TutorThread, UnansweredQuestion, User
from app.services.storage_service import refresh_signed_media_url
from app.services.student.study import ensure_course_learning_access, touch_user_study_streak

BLOCKED_MESSAGE_PLACEHOLDER = "【系统提示】该条 AI 助教回复因内容质量或合规原因已被管理员屏蔽。"


def _refresh_citation_urls(citations: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    refreshed: list[dict[str, Any]] = []
    for item in citations or []:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        if isinstance(copy_item.get("file_url"), str) and copy_item["file_url"].startswith("/media/"):
            copy_item["file_url"] = refresh_signed_media_url(copy_item["file_url"])
        refreshed.append(copy_item)
    return refreshed

def list_user_tutor_threads(db: Session, *, user: User, course_id: str) -> list[dict[str, Any]]:
    course = db.get(Course, course_id)
    if not course:
        raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
    ensure_course_learning_access(
        db,
        course=course,
        user=user,
        not_published_msg="该课程尚未审核上架，暂不可使用 AI 助教",
        not_enrolled_msg="您尚未选修该课程，请先选修后再使用 AI 助教",
    )
    threads = db.scalars(
        select(TutorThread)
        .where(TutorThread.course_id == course_id, TutorThread.user_id == user.id)
        .order_by(TutorThread.updated_at.desc())
    ).all()
    return [
        {"id": t.id, "title": t.title, "created_at": t.created_at, "updated_at": t.updated_at}
        for t in threads
    ]


def get_tutor_thread_detail(db: Session, *, user: User, thread_id: str) -> dict[str, Any]:
    thread = db.get(TutorThread, thread_id)
    if not thread or thread.user_id != user.id:
        raise PlatformError("THREAD_NOT_FOUND", "对话记录不存在", status_code=404)
    msgs = db.scalars(
        select(TutorMessage).where(TutorMessage.thread_id == thread_id).order_by(TutorMessage.created_at.asc())
    ).all()
    return {
        "thread_id": thread.id,
        "title": thread.title,
        "items": [
            {
                "id": m.id,
                "role": m.role,
                "content": BLOCKED_MESSAGE_PLACEHOLDER if m.is_blocked else m.content,
                "citations": [] if m.is_blocked else _refresh_citation_urls(m.citations_json),
                "suggested_followups": [] if m.is_blocked else m.followups_json,
                "video_context": m.video_context_json,
                "confidence": m.confidence,
                "needs_teacher_review": m.needs_teacher_review,
                "is_bookmarked": m.is_bookmarked,
                "is_blocked": bool(m.is_blocked),
                "feedback_vote": m.feedback_vote,
                "created_at": m.created_at,
            }
            for m in msgs
        ],
    }


def rename_tutor_thread(db: Session, *, user: User, thread_id: str, title: str) -> dict[str, Any]:
    thread = db.get(TutorThread, thread_id)
    if not thread or thread.user_id != user.id:
        raise PlatformError("THREAD_NOT_FOUND", "对话记录不存在", status_code=404)
    thread.title = title.strip()
    thread.updated_at = utc_now_iso()
    db.commit()
    return {"id": thread.id, "title": thread.title, "updated_at": thread.updated_at}


def delete_tutor_thread(db: Session, *, user: User, thread_id: str) -> dict[str, Any]:
    thread = db.get(TutorThread, thread_id)
    if not thread or thread.user_id != user.id:
        raise PlatformError("THREAD_NOT_FOUND", "对话记录不存在", status_code=404)
    db.execute(delete(TutorMessage).where(TutorMessage.thread_id == thread.id))
    db.delete(thread)
    db.commit()
    return {"deleted": True, "id": thread_id}


def _prepare_tutor_context_and_user_msg(
    db: Session,
    *,
    user: User,
    course_id: str | None,
    thread_id: str | None,
    question: str,
    video_context: dict[str, Any] | None,
) -> tuple[TutorThread, str, list[dict[str, str]], dict[str, Any], TutorMessage, bool]:
    created_new_thread = False
    if thread_id:
        thread = db.get(TutorThread, thread_id)
        if not thread or thread.user_id != user.id:
            raise PlatformError("THREAD_NOT_FOUND", "对话记录不存在", status_code=404)
        resolved_course_id = thread.course_id
        course = db.get(Course, resolved_course_id)
        if not course:
            raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
        ensure_course_learning_access(
            db,
            course=course,
            user=user,
            not_published_msg="该课程尚未审核上架，暂不可使用 AI 助教",
            not_enrolled_msg="您尚未选修该课程，请先选修后再使用 AI 助教",
        )
    else:
        course = db.get(Course, course_id) if course_id else None
        if not course:
            raise PlatformError("COURSE_NOT_FOUND", "课程不存在", status_code=404)
        ensure_course_learning_access(
            db,
            course=course,
            user=user,
            not_published_msg="该课程尚未审核上架，暂不可使用 AI 助教",
            not_enrolled_msg="您尚未选修该课程，请先选修后再使用 AI 助教",
        )
        resolved_course_id = course.id
        thread = TutorThread(course_id=resolved_course_id, user_id=user.id, title=question.strip()[:40])
        db.add(thread)
        db.flush()
        created_new_thread = True

    history_rows = db.scalars(
        select(TutorMessage)
        .where(TutorMessage.thread_id == thread.id, TutorMessage.is_blocked.is_(False))
        .order_by(TutorMessage.created_at.asc())
    ).all()
    history_payload = [{"role": m.role, "content": m.content} for m in history_rows[-6:]]

    cfg = db.get(CourseTutorConfig, resolved_course_id)
    policy = {
        "strict_course_only": cfg.strict_course_only if cfg else True,
        "allow_out_of_syllabus": cfg.allow_out_of_syllabus if cfg else False,
        "tone": cfg.tone if cfg else "encouraging_academic",
        "forbidden_topics": cfg.forbidden_topics_json if cfg else [],
    }

    user_msg = TutorMessage(
        thread_id=thread.id,
        course_id=resolved_course_id,
        user_id=user.id,
        role="user",
        content=question.strip(),
        video_context_json=video_context,
    )
    db.add(user_msg)
    db.flush()
    return thread, resolved_course_id, history_payload, policy, user_msg, created_new_thread


def _persist_assistant_reply(
    db: Session,
    *,
    thread: TutorThread,
    resolved_course_id: str,
    user: User,
    question: str,
    video_context: dict[str, Any] | None,
    ai_reply: dict[str, Any],
    fallback_answer: str = "",
) -> tuple[TutorMessage, str | None]:
    assistant_msg = TutorMessage(
        thread_id=thread.id,
        course_id=resolved_course_id,
        user_id=user.id,
        role="assistant",
        content=ai_reply.get("answer") or fallback_answer,
        citations_json=_refresh_citation_urls(ai_reply.get("citations", [])),
        followups_json=ai_reply.get("suggested_followups", []),
        video_context_json=video_context,
        confidence=float(ai_reply.get("confidence", 0.0)),
        needs_teacher_review=bool(ai_reply.get("needs_teacher_review", False)),
    )
    db.add(assistant_msg)
    thread.updated_at = utc_now_iso()
    touch_user_study_streak(db, user)
    db.flush()

    inbox_item_id = None
    if assistant_msg.needs_teacher_review:
        inbox = UnansweredQuestion(
            course_id=resolved_course_id,
            student_id=user.id,
            message_id=assistant_msg.id,
            question=question.strip(),
            video_context_json=video_context,
            status=InboxStatus.PENDING,
        )
        db.add(inbox)
        db.flush()
        inbox_item_id = inbox.id

    db.commit()
    return assistant_msg, inbox_item_id


async def ask_tutor_in_thread(
    db: Session,
    *,
    user: User,
    course_id: str | None,
    thread_id: str | None,
    question: str,
    quick_action: str | None = None,
    video_context: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    thread, resolved_course_id, history_payload, policy, user_msg, created_new_thread = _prepare_tutor_context_and_user_msg(
        db,
        user=user,
        course_id=course_id,
        thread_id=thread_id,
        question=question,
        video_context=video_context,
    )
    # 先提交用户提问并释放 SQLite 写锁，避免在等待慢 LLM 推理期间阻塞其他写事务
    db.commit()

    try:
        ai_reply = await ai_client.generate_tutor_reply(
            {
                "course_id": resolved_course_id,
                "question": question.strip(),
                "quick_action": quick_action,
                "video_context": video_context,
                "conversation_history": history_payload,
                "tutor_policy": policy,
            },
            request_id=request_id,
            caller_role=user.role,
            caller_id=user.id,
        )
    except Exception:
        _cleanup_failed_stream_records(db, user_msg=user_msg, thread=thread, created_new_thread=created_new_thread)
        raise

    assistant_msg, inbox_item_id = _persist_assistant_reply(
        db,
        thread=thread,
        resolved_course_id=resolved_course_id,
        user=user,
        question=question,
        video_context=video_context,
        ai_reply=ai_reply,
    )
    return {
        "thread_id": thread.id,
        "thread_title": thread.title,
        "user_message_id": user_msg.id,
        "assistant_message": {
            "id": assistant_msg.id,
            "content": assistant_msg.content,
            "confidence": assistant_msg.confidence,
            "needs_teacher_review": assistant_msg.needs_teacher_review,
            "routed_inbox_id": inbox_item_id,
            "degraded": bool(ai_reply.get("degraded", False)),
            "citations": assistant_msg.citations_json,
            "suggested_followups": assistant_msg.followups_json,
            "created_at": assistant_msg.created_at,
        },
    }


def prepare_tutor_stream(
    db: Session,
    *,
    user: User,
    course_id: str | None,
    thread_id: str | None,
    question: str,
    video_context: dict[str, Any] | None = None,
) -> tuple[TutorThread, str, list[dict[str, str]], dict[str, Any], TutorMessage, bool]:
    """在创建 StreamingResponse 前完成权限校验、课程/会话存在性校验并提交用户提问，确保非法请求返回标准 4xx JSON。"""
    prepared = _prepare_tutor_context_and_user_msg(
        db,
        user=user,
        course_id=course_id,
        thread_id=thread_id,
        question=question,
        video_context=video_context,
    )
    db.commit()
    return prepared


def _cleanup_failed_stream_records(
    db: Session,
    *,
    user_msg: TutorMessage,
    thread: TutorThread,
    created_new_thread: bool,
) -> None:
    try:
        db.rollback()
        msg_obj = db.get(TutorMessage, user_msg.id)
        if msg_obj is not None:
            db.delete(msg_obj)
        if created_new_thread:
            thd_obj = db.get(TutorThread, thread.id)
            if thd_obj is not None:
                db.delete(thd_obj)
        db.commit()
    except Exception:
        db.rollback()


async def iterate_tutor_stream(
    db: Session,
    *,
    user: User,
    prepared: tuple[TutorThread, str, list[dict[str, str]], dict[str, Any], TutorMessage, bool],
    question: str,
    quick_action: str | None = None,
    video_context: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> AsyncIterator[str]:
    """SSE 流式问答生成器：转发 AI 服务 delta 增量，结束后持久化完整回复与引用元数据。"""
    thread, resolved_course_id, history_payload, policy, user_msg, created_new_thread = prepared

    yield f"event: meta\ndata: {json.dumps({'thread_id': thread.id, 'thread_title': thread.title, 'user_message_id': user_msg.id}, ensure_ascii=False)}\n\n"

    final_reply: dict[str, Any] | None = None
    acc_text: list[str] = []
    try:
        async for ev in ai_client.stream_tutor_reply(
            {
                "course_id": resolved_course_id,
                "question": question.strip(),
                "quick_action": quick_action,
                "video_context": video_context,
                "conversation_history": history_payload,
                "tutor_policy": policy,
            },
            request_id=request_id,
            caller_role=user.role,
            caller_id=user.id,
        ):
            if ev.get("event") == "delta":
                delta = str(ev.get("delta") or "")
                if delta:
                    acc_text.append(delta)
                    yield f"event: delta\ndata: {json.dumps({'delta': delta}, ensure_ascii=False)}\n\n"
            elif ev.get("event") == "done":
                final_reply = ev.get("data") or {}
    except PlatformError as exc:
        _cleanup_failed_stream_records(db, user_msg=user_msg, thread=thread, created_new_thread=created_new_thread)
        yield f"event: error\ndata: {json.dumps({'code': exc.code, 'message': exc.message}, ensure_ascii=False)}\n\n"
        return
    except asyncio.CancelledError:
        _cleanup_failed_stream_records(db, user_msg=user_msg, thread=thread, created_new_thread=created_new_thread)
        raise
    except Exception as exc:
        _cleanup_failed_stream_records(db, user_msg=user_msg, thread=thread, created_new_thread=created_new_thread)
        yield f"event: error\ndata: {json.dumps({'code': 'STREAM_INTERNAL_ERROR', 'message': f'流式问答响应异常: {exc}'}, ensure_ascii=False)}\n\n"
        return

    ai_reply = final_reply or {
        "answer": "".join(acc_text),
        "confidence": 0.0,
        "needs_teacher_review": False,
        "citations": [],
        "suggested_followups": [],
        "degraded": True,
    }
    assistant_msg, inbox_item_id = _persist_assistant_reply(
        db,
        thread=thread,
        resolved_course_id=resolved_course_id,
        user=user,
        question=question,
        video_context=video_context,
        ai_reply=ai_reply,
        fallback_answer="".join(acc_text),
    )
    done_payload = {
        "thread_id": thread.id,
        "thread_title": thread.title,
        "user_message_id": user_msg.id,
        "assistant_message": {
            "id": assistant_msg.id,
            "role": "assistant",
            "content": assistant_msg.content,
            "confidence": assistant_msg.confidence,
            "needs_teacher_review": assistant_msg.needs_teacher_review,
            "routed_inbox_id": inbox_item_id,
            "degraded": bool(ai_reply.get("degraded", False)),
            "citations": assistant_msg.citations_json,
            "suggested_followups": assistant_msg.followups_json,
            "is_bookmarked": False,
            "is_blocked": False,
            "feedback_vote": None,
            "created_at": assistant_msg.created_at,
        },
    }
    yield f"event: done\ndata: {json.dumps(done_payload, ensure_ascii=False)}\n\n"


async def stream_tutor_in_thread(
    db: Session,
    *,
    user: User,
    course_id: str | None,
    thread_id: str | None,
    question: str,
    quick_action: str | None = None,
    video_context: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> AsyncIterator[str]:
    prepared = prepare_tutor_stream(
        db,
        user=user,
        course_id=course_id,
        thread_id=thread_id,
        question=question,
        video_context=video_context,
    )
    async for chunk in iterate_tutor_stream(
        db,
        user=user,
        prepared=prepared,
        question=question,
        quick_action=quick_action,
        video_context=video_context,
        request_id=request_id,
    ):
        yield chunk


async def record_message_feedback(
    db: Session,
    *,
    user: User,
    message_id: str,
    vote: str | None,
    bookmarked: bool | None,
    reason: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    msg = db.get(TutorMessage, message_id)
    if not msg or msg.user_id != user.id:
        raise PlatformError("MESSAGE_NOT_FOUND", "未找到对应的助教回复记录", status_code=404)

    if bookmarked is not None:
        msg.is_bookmarked = bookmarked
    if vote:
        msg.feedback_vote = vote
        if vote in ("down", "reported"):
            existing_sample = db.scalars(
                select(QualitySample).where(QualitySample.message_id == msg.id)
            ).first()
            source_reason = "reported" if vote == "reported" else "student_downvote"
            if existing_sample is not None:
                existing_sample.source_reason = source_reason
                if reason:
                    existing_sample.admin_note = reason
                sample = existing_sample
                q_text = sample.input_text
            else:
                prev_user_msg = db.scalars(
                    select(TutorMessage)
                    .where(
                        TutorMessage.thread_id == msg.thread_id,
                        TutorMessage.role == "user",
                        TutorMessage.created_at <= msg.created_at,
                    )
                    .order_by(TutorMessage.created_at.desc())
                ).first()
                q_text = prev_user_msg.content if prev_user_msg else ""
                sample = QualitySample(
                    course_id=msg.course_id,
                    message_id=msg.id,
                    sample_type="tutor_reply",
                    source_reason=source_reason,
                    input_text=q_text,
                    model_output=msg.content,
                    admin_note=reason,
                    status="pending",
                )
                db.add(sample)
            # 外部 HTTP 同步前先提交并释放 SQLite 写锁
            db.commit()
            await ai_client.ops_submit_feedback_sample(
                {
                    "sample_id": sample.id,
                    "course_id": msg.course_id,
                    "sample_type": "tutor_reply",
                    "source_reason": sample.source_reason,
                    "input_text": q_text,
                    "model_output": msg.content,
                    "status": sample.status,
                    "tags": [reason] if reason else [],
                },
                request_id=request_id,
            )

    db.commit()
    return {
        "message_id": msg.id,
        "feedback_vote": msg.feedback_vote,
        "is_bookmarked": msg.is_bookmarked,
    }
