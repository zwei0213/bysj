"""管理端域 3 & 4：AI 任务/索引治理、质量样本复核与随机抽检。"""

import ast
from collections import defaultdict
import math
import random
import re
from typing import Any
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.enums import DocumentIndexStatus
from app.core.errors import PlatformError
from app.models.entities import Course, CourseDocument, OutlineVersion, QualitySample, QuestionBankItem, TutorMessage, User, VideoResource
from app.services.audit_helper import record_audit
from app.services.student_service import parse_flexible_datetime

from app.services.admin.overview_and_reports import _in_date_window

async def list_admin_ai_jobs(
    *,
    status: str | None = None,
    course_id: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    data = await ai_client.ops_list_jobs(
        status=status,
        course_id=course_id,
        start_time=start_time,
        end_time=end_time,
        request_id=request_id,
    )
    items = list(data.get("items") or [])
    if start_time or end_time:
        s_dt = parse_flexible_datetime(start_time)
        e_dt = parse_flexible_datetime(end_time)
        if e_dt is not None and end_time and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_time.strip()):
            e_dt = e_dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        filtered: list[dict[str, Any]] = []
        for job in items:
            j_ts = job.get("created_at") or job.get("updated_at")
            j_dt = parse_flexible_datetime(j_ts)
            if j_dt is not None:
                if s_dt is not None:
                    cmp_s = s_dt if (s_dt.tzinfo is not None) == (j_dt.tzinfo is not None) else s_dt.replace(tzinfo=j_dt.tzinfo)
                    if j_dt < cmp_s:
                        continue
                if e_dt is not None:
                    cmp_e = e_dt if (e_dt.tzinfo is not None) == (j_dt.tzinfo is not None) else e_dt.replace(tzinfo=j_dt.tzinfo)
                    if j_dt > cmp_e:
                        continue
            elif not _in_date_window(str(j_ts or ""), start_time, end_time):
                continue
            filtered.append(job)
        items = filtered
    return {"items": items}


async def list_merged_ai_indexes(db: Session, *, request_id: str | None = None) -> dict[str, Any]:
    ai_data = await ai_client.ops_list_indexes(request_id=request_id)
    ai_items = {str(it.get("course_id")): dict(it) for it in (ai_data.get("items") or []) if it.get("course_id")}

    courses = list(db.scalars(select(Course).order_by(Course.created_at.desc())).all())
    doc_counts = dict(
        db.execute(
            select(CourseDocument.course_id, func.count())
            .where(CourseDocument.index_status != DocumentIndexStatus.REMOVED)
            .group_by(CourseDocument.course_id)
        ).all()
    )

    merged: list[dict[str, Any]] = []
    seen_course_ids: set[str] = set()
    for c in courses:
        seen_course_ids.add(c.id)
        if c.id in ai_items:
            entry = ai_items[c.id]
            entry.setdefault("course_title", c.title)
            entry.setdefault("course_status", c.status)
            merged.append(entry)
        else:
            merged.append({
                "course_id": c.id,
                "course_title": c.title,
                "course_status": c.status,
                "status": "unindexed",
                "document_count": int(doc_counts.get(c.id, 0)),
                "chunk_count": 0,
                "updated_at": c.updated_at,
            })

    for cid, extra in ai_items.items():
        if cid not in seen_course_ids:
            merged.append(extra)

    return {"items": merged}


_QUESTION_TYPE_LABELS = {
    "single_choice": "单选题",
    "multiple_choice": "多选题",
    "true_false": "判断题",
}


def _format_option_lines(options: Any) -> str:
    if not isinstance(options, list):
        return ""
    lines: list[str] = []
    for idx, opt in enumerate(options):
        if isinstance(opt, dict):
            key = str(opt.get("key") or opt.get("label") or chr(65 + idx)).strip()
            text = str(opt.get("text") or opt.get("content") or "").strip()
            if text:
                lines.append(f"{key}. {text}")
        elif isinstance(opt, str) and opt.strip():
            lines.append(opt.strip())
    return "\n".join(lines)


def _format_answer_text(answer: Any) -> str:
    if isinstance(answer, list):
        return ", ".join(str(x).strip() for x in answer if str(x).strip())
    return str(answer or "").strip()


def _format_question_candidate(q: QuestionBankItem) -> tuple[str, str]:
    q_type = _QUESTION_TYPE_LABELS.get(q.question_type, q.question_type or "试题")
    opt_block = _format_option_lines(q.options_json)
    ans_text = _format_answer_text(q.answer_json)
    kp = (q.knowledge_point or "").strip()
    header = f"【{q_type}{' · ' + kp if kp else ''}】{q.stem}"
    input_text = f"{header}\n{opt_block}" if opt_block else header
    out_parts = []
    if opt_block:
        out_parts.append(f"选项：\n{opt_block}")
    if ans_text:
        out_parts.append(f"标准答案：{ans_text}")
    if q.explanation:
        out_parts.append(f"解析：{q.explanation}")
    return input_text, "\n".join(out_parts)


def _normalize_question_sample_text(input_text: str, model_output: str) -> tuple[str, str]:
    """兼容历史抽检记录中以 Python repr 序列化存储的试题字段，补齐题干选项并转为可读格式。"""
    m = re.match(
        r"^选项:\s*(\[.*?\])\s*\|\s*标准答案:\s*(\[.*?\]|[^|]+?)\s*\|\s*解析:\s*([\s\S]*)$",
        (model_output or "").strip(),
    )
    if not m:
        return input_text, model_output

    try:
        options = ast.literal_eval(m.group(1))
    except Exception:
        options = []
    try:
        answer = ast.literal_eval(m.group(2))
    except Exception:
        answer = m.group(2)
    explanation = m.group(3).strip()

    opt_block = _format_option_lines(options)
    ans_text = _format_answer_text(answer)
    clean_input = input_text
    if opt_block and "A." not in input_text:
        clean_input = f"{input_text}\n{opt_block}"

    out_parts = []
    if opt_block:
        out_parts.append(f"选项：\n{opt_block}")
    if ans_text:
        out_parts.append(f"标准答案：{ans_text}")
    if explanation:
        out_parts.append(f"解析：{explanation}")
    return clean_input, "\n".join(out_parts)


def _serialize_quality_sample(r: QualitySample, course_titles: dict[str, str]) -> dict[str, Any]:
    input_text = r.input_text
    model_output = r.model_output
    if r.sample_type == "question":
        input_text, model_output = _normalize_question_sample_text(input_text, model_output)
    return {
        "id": r.id,
        "course_id": r.course_id,
        "course_title": course_titles.get(r.course_id) or ("全站通用" if r.course_id in ("", "global") else r.course_id),
        "message_id": r.message_id,
        "sample_type": r.sample_type,
        "source_reason": r.source_reason,
        "input_text": input_text,
        "model_output": model_output,
        "corrected_output": r.corrected_output,
        "status": r.status,
        "admin_note": r.admin_note,
        "synced_to_ai_eval": r.synced_to_ai_eval,
        "created_at": r.created_at,
    }


def list_quality_samples_with_summary(
    db: Session,
    *,
    status: str | None = None,
    course_id: str | None = None,
    sample_type: str | None = None,
    source_reason: str | None = None,
) -> dict[str, Any]:
    rows = db.scalars(select(QualitySample).order_by(QualitySample.created_at.desc())).all()
    course_ids = {r.course_id for r in rows if r.course_id and r.course_id != "global"}
    course_titles = (
        {cid: title for cid, title in db.execute(select(Course.id, Course.title).where(Course.id.in_(course_ids))).all()}
        if course_ids
        else {}
    )

    summary = {"total": len(rows), "pending": 0, "resolved": 0}
    items: list[dict[str, Any]] = []
    for r in rows:
        if r.status in ("corrected", "synced_eval"):
            summary["resolved"] += 1
        else:
            summary["pending"] += 1

        if status:
            if status == "resolved":
                if r.status not in ("corrected", "synced_eval"):
                    continue
            elif status == "pending":
                if r.status not in ("pending", "pending_review"):
                    continue
            elif r.status != status:
                continue
        if course_id and r.course_id != course_id:
            continue
        if sample_type and sample_type != "all" and r.sample_type != sample_type:
            continue
        if source_reason and r.source_reason != source_reason:
            continue
        items.append(_serialize_quality_sample(r, course_titles))

    return {"items": items, "summary": summary}


def draw_spot_check_candidates(
    db: Session,
    *,
    sample_type: str = "all",
    sample_ratio_pct: float = 20.0,
    max_count: int = 10,
    course_id: str | None = None,
) -> dict[str, Any]:
    pool: list[dict[str, Any]] = []

    if sample_type in ("all", "tutor_reply"):
        msg_stmt = select(TutorMessage).order_by(TutorMessage.created_at.asc())
        if course_id:
            msg_stmt = msg_stmt.where(TutorMessage.course_id == course_id)
        all_msgs = list(db.scalars(msg_stmt).all())
        by_thread: dict[str, list[TutorMessage]] = defaultdict(list)
        for m in all_msgs:
            by_thread[m.thread_id].append(m)
        for t_msgs in by_thread.values():
            for idx, m in enumerate(t_msgs):
                if m.role != "assistant":
                    continue
                prev_q = t_msgs[idx - 1].content if idx > 0 and t_msgs[idx - 1].role == "user" else "课程提问"
                pool.append({
                    "candidate_id": f"cand_msg_{m.id}",
                    "course_id": m.course_id,
                    "sample_type": "tutor_reply",
                    "message_id": m.id,
                    "input_text": prev_q,
                    "model_output": m.content,
                    "confidence": m.confidence,
                    "is_blocked": bool(m.is_blocked),
                    "created_at": m.created_at,
                })

    if sample_type in ("all", "outline"):
        vid_stmt = select(VideoResource)
        if course_id:
            vid_stmt = vid_stmt.where(VideoResource.course_id == course_id)
        vid_map = {v.id: v for v in db.scalars(vid_stmt).all()}
        if vid_map:
            vers = db.scalars(
                select(OutlineVersion).where(OutlineVersion.video_id.in_(list(vid_map.keys())))
            ).all()
            for ver in vers:
                vid = vid_map.get(ver.video_id)
                if not vid:
                    continue
                ch_lines = [
                    f"[{ch.get('start_sec', 0)}s-{ch.get('end_sec', 0)}s] {ch.get('title', '')}: {ch.get('summary', '')}"
                    for ch in (ver.chapters_json or [])
                ]
                pool.append({
                    "candidate_id": f"cand_olv_{ver.id}",
                    "course_id": vid.course_id,
                    "sample_type": "outline",
                    "message_id": None,
                    "input_text": f"视频《{vid.title}》章节提纲 (v{ver.version_no}, {ver.source})",
                    "model_output": "\n".join(ch_lines) or "空章节提纲",
                    "confidence": 1.0,
                    "is_blocked": False,
                    "created_at": ver.created_at,
                })

    if sample_type in ("all", "question"):
        q_stmt = select(QuestionBankItem).where(QuestionBankItem.source == "ai")
        if course_id:
            q_stmt = q_stmt.where(QuestionBankItem.course_id == course_id)
        for q in db.scalars(q_stmt).all():
            q_input, q_output = _format_question_candidate(q)
            pool.append({
                "candidate_id": f"cand_qst_{q.id}",
                "course_id": q.course_id,
                "sample_type": "question",
                "message_id": None,
                "input_text": q_input,
                "model_output": q_output,
                "confidence": 1.0,
                "is_blocked": False,
                "created_at": q.created_at,
            })

    total_pool = len(pool)
    if total_pool == 0:
        return {
            "total_pool_size": 0,
            "drawn_count": 0,
            "sample_ratio_pct": sample_ratio_pct,
            "items": [],
        }

    draw_k = min(max_count, total_pool, max(1, math.ceil(total_pool * (sample_ratio_pct / 100.0))))
    drawn = random.sample(pool, draw_k)
    return {
        "total_pool_size": total_pool,
        "drawn_count": len(drawn),
        "sample_ratio_pct": sample_ratio_pct,
        "items": drawn,
    }


async def create_spot_check(
    db: Session,
    *,
    admin: User,
    course_id: str,
    sample_type: str,
    input_text: str,
    model_output: str,
    admin_note: str,
    corrected_output: str = "",
    message_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    clean_correction = (corrected_output or "").strip()
    initial_status = "synced_eval" if clean_correction else "pending"
    sample = QualitySample(
        course_id=course_id,
        message_id=message_id,
        sample_type=sample_type,
        source_reason="spot_check",
        input_text=input_text,
        model_output=model_output,
        corrected_output=clean_correction,
        admin_note=admin_note,
        status=initial_status,
        synced_to_ai_eval=False,
    )
    db.add(sample)
    db.flush()
    if clean_correction:
        db.commit()
        res = await ai_client.ops_submit_feedback_sample(
            {
                "sample_id": sample.id,
                "course_id": sample.course_id,
                "sample_type": sample.sample_type,
                "source_reason": "spot_check",
                "input_text": sample.input_text,
                "model_output": sample.model_output,
                "expected_correction": clean_correction,
                "status": initial_status,
            },
            request_id=request_id,
        )
        sample.synced_to_ai_eval = not res.get("degraded", False)
    record_audit(
        db,
        actor=admin,
        action="FLAG_SPOT_CHECK_SAMPLE",
        target_type="quality_sample",
        target_id=sample.id,
        detail="抽检标记问题样本进入复核队列" if not clean_correction else "抽检录入纠偏答案并同步 AI 纠偏库",
    )
    db.commit()
    return {"id": sample.id, "status": sample.status, "synced_to_ai_eval": sample.synced_to_ai_eval}


async def resolve_sample_item(
    db: Session,
    *,
    admin: User,
    sample_id: str,
    status: str,
    admin_note: str = "",
    corrected_output: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    sample = db.get(QualitySample, sample_id)
    if not sample:
        raise PlatformError("SAMPLE_NOT_FOUND", "问题样本不存在", status_code=404)

    sample.status = status
    if admin_note.strip():
        sample.admin_note = admin_note.strip()
    if corrected_output.strip():
        sample.corrected_output = corrected_output.strip()

    blocked_message = False
    if sample.message_id:
        msg = db.get(TutorMessage, sample.message_id)
        if msg:
            msg.is_blocked = status == "blocked"
            blocked_message = bool(msg.is_blocked)

    sync_payload: dict[str, Any] | None = None
    if status in ("corrected", "synced_eval"):
        effective_correction = (sample.corrected_output or sample.admin_note or "").strip()
        if effective_correction or not sample.synced_to_ai_eval:
            sync_payload = {
                "sample_id": sample.id,
                "course_id": sample.course_id,
                "sample_type": sample.sample_type,
                "source_reason": sample.source_reason,
                "input_text": (sample.input_text or "").strip() or "课程样本",
                "model_output": sample.model_output,
                "expected_correction": effective_correction,
                "status": status,
            }
    else:
        sample.synced_to_ai_eval = False
        sync_payload = {
            "sample_id": sample.id,
            "course_id": sample.course_id,
            "sample_type": sample.sample_type,
            "source_reason": sample.source_reason,
            "input_text": (sample.input_text or "").strip() or "课程样本",
            "model_output": sample.model_output,
            "expected_correction": sample.corrected_output or None,
            "status": status,
        }

    from app.core.enums import zh_audit_status

    record_audit(
        db,
        actor=admin,
        action="RESOLVE_QUALITY_SAMPLE",
        target_type="quality_sample",
        target_id=sample.id,
        detail=f"处置为 {zh_audit_status(sample.status)}（前台回答屏蔽：{'是' if blocked_message else '否'}）",
    )
    res_message_id = sample.message_id
    res_corrected_output = sample.corrected_output
    res_synced = sample.synced_to_ai_eval
    db.commit()

    if sync_payload is not None:
        res = await ai_client.ops_submit_feedback_sample(sync_payload, request_id=request_id)
        if status in ("corrected", "synced_eval"):
            res_synced = not res.get("degraded", False)
            sample.synced_to_ai_eval = res_synced
            db.commit()

    return {
        "id": sample_id,
        "status": status,
        "message_id": res_message_id,
        "message_blocked": blocked_message,
        "corrected_output": res_corrected_output,
        "synced_to_ai_eval": res_synced,
    }


async def delete_sample_item(
    db: Session,
    *,
    admin: User,
    sample_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    sample = db.get(QualitySample, sample_id)
    if not sample:
        raise PlatformError("SAMPLE_NOT_FOUND", "问题样本不存在", status_code=404)

    if sample.message_id:
        msg = db.get(TutorMessage, sample.message_id)
        if msg and msg.is_blocked:
            msg.is_blocked = False

    db.delete(sample)
    record_audit(
        db,
        actor=admin,
        action="DELETE_QUALITY_SAMPLE",
        target_type="quality_sample",
        target_id=sample_id,
        detail="删除问题样本记录并清理 AI 纠偏池条目",
    )
    db.commit()
    await ai_client.ops_delete_feedback_sample(sample_id, request_id=request_id)
    return {"id": sample_id, "deleted": True}
