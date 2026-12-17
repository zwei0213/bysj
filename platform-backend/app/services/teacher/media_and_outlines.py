"""教师视频上传、分片续传、AI 章节大纲校准与讲义资料服务。"""

import asyncio
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any
import uuid
import weakref
from fastapi import UploadFile
from sqlalchemy import Numeric, case, cast, delete, Float, func, select, update
from sqlalchemy.orm import Session
from app.clients.ai_service_client import ai_client
from app.core.config import settings
from app.core.enums import DocumentIndexStatus, OutlineStatus
from app.core.errors import PlatformError
from app.models.common import generate_uid
from app.models.entities import ChunkUploadSession, Course, CourseDocument, LearningEvent, OutlineVersion, User, VideoNote, VideoResource
from app.services.audit_helper import record_audit
from app.services.file_parser_service import (
    parse_document_bytes_async,
    parse_subtitle_bytes,
    probe_video_duration_sec,
)
from app.services.storage_service import (
    ALLOWED_VIDEO_EXTS,
    build_ai_fetch_media_url,
    merge_chunks_to_video,
    prepare_chunk_temp_dir,
    safe_unlink_media_if_unreferenced,
    save_document_upload,
    save_video_upload,
    unlink_media_rel_url,
    validate_video_media_url,
)

from app.services.teacher.courses import ensure_course_owner_or_admin

logger = logging.getLogger(__name__)

MAX_SINGLE_CHUNK_BYTES = 64 * 1024 * 1024
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024

_UPLOAD_LOCKS_GUARD = threading.Lock()
_UPLOAD_LOCKS: weakref.WeakValueDictionary[str, "_UploadLock"] = weakref.WeakValueDictionary()


class _UploadLock:
    """支持弱引用回收的线程锁包装器，确保异常/中止上传不会泄漏内存。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._lock.release()


def _get_upload_lock(upload_id: str) -> _UploadLock:
    with _UPLOAD_LOCKS_GUARD:
        lock = _UPLOAD_LOCKS.get(upload_id)
        if lock is None:
            lock = _UploadLock()
            _UPLOAD_LOCKS[upload_id] = lock
        return lock


def adjust_course_storage_used_mb(db: Session, course_id: str, delta_mb: float) -> float:
    """原子增减课程已用存储空间（避免跨异步 IO 后内存读改写回造成并发覆盖，兼容 SQLite 与 PostgreSQL）。"""
    delta = float(delta_mb or 0.0)
    raw_expr = func.coalesce(Course.storage_used_mb, 0.0) + delta
    rounded_expr = cast(func.round(cast(raw_expr, Numeric(12, 2)), 2), Float)
    bounded_expr = case((raw_expr < 0.0, 0.0), else_=rounded_expr)
    db.execute(
        update(Course)
        .where(Course.id == course_id)
        .values(storage_used_mb=bounded_expr)
    )
    course_obj = db.get(Course, course_id)
    if course_obj is not None:
        db.refresh(course_obj, attribute_names=["storage_used_mb"])
        return float(course_obj.storage_used_mb or 0.0)
    return 0.0


def _check_course_storage_quota(course: Course, additional_mb: float) -> None:
    if not settings.enforce_course_storage_quota:
        return
    quota = float(course.storage_quota_mb or 0)
    if quota <= 0:
        return
    used = float(course.storage_used_mb or 0.0)
    if round(used + additional_mb, 2) > quota:
        raise PlatformError(
            "STORAGE_QUOTA_EXCEEDED",
            f"课程存储空间不足（已用 {used:.2f} MB + 新增 {additional_mb:.2f} MB > 配额 {quota:.0f} MB）",
            status_code=413,
        )


def collect_video_transcript_indices(db: Session, *, video_id: str) -> list[int]:
    """收集指定视频在各版本提纲中可能写入 AI 知识库的 transcript_* 章节序号。"""
    chapter_indices: set[int] = set()
    versions = db.scalars(select(OutlineVersion).where(OutlineVersion.video_id == video_id)).all()
    for ver in versions:
        for idx, ch in enumerate(ver.chapters_json or [], start=1):
            chapter_indices.add(int(ch.get("order_index") or idx))
    if not chapter_indices:
        chapter_indices = set(range(1, 9))
    return sorted(chapter_indices)


async def cleanup_video_transcript_vectors(
    db: Session,
    *,
    video: VideoResource,
    request_id: str | None = None,
) -> bool:
    """清理指定视频在各版本提纲中同步至 AI 知识库的 transcript_* 切片，返回是否存在降级失败。"""
    any_degraded = False
    for ch_idx in collect_video_transcript_indices(db, video_id=video.id):
        res = await ai_client.delete_document(
            course_id=video.course_id,
            document_id=f"transcript_{video.id}_{ch_idx}",
            request_id=request_id,
        )
        if isinstance(res, dict) and res.get("degraded"):
            any_degraded = True
    return any_degraded

def _next_video_order_index(db: Session, course_id: str) -> int:
    """Compute the next sequential order_index so deletions never cause duplicate indices."""
    max_order = db.scalar(select(func.max(VideoResource.order_index)).where(VideoResource.course_id == course_id)) or 0
    return int(max_order) + 1


async def upload_video_and_trigger_ai(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    title: str,
    media_url: str,
    duration_sec: int,
    raw_transcript_text: str,
    knowledge_points: list[str],
    run_inline: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    course = ensure_course_owner_or_admin(db, course_id, teacher)
    validated_media_url = validate_video_media_url(db, media_url, current_course_id=course_id)
    est_size_mb = round(max(20.0, duration_sec * 0.15), 2)
    _check_course_storage_quota(course, est_size_mb)

    video = VideoResource(
        course_id=course_id,
        title=title,
        media_url=validated_media_url,
        duration_sec=duration_sec,
        order_index=_next_video_order_index(db, course_id),
        file_size_mb=est_size_mb,
        outline_status=OutlineStatus.PROCESSING,
    )
    db.add(video)
    adjust_course_storage_used_mb(db, course_id, est_size_mb)
    db.commit()
    video_id_val = video.id

    try:
        job_data = await ai_client.submit_video_chapterization_job(
            course_id=course_id,
            payload={
                "video_id": video_id_val,
                "video_title": title,
                "media_url": build_ai_fetch_media_url(validated_media_url),
                "duration_sec": duration_sec,
                "raw_transcript_text": raw_transcript_text,
                "knowledge_points": knowledge_points,
            },
            idempotency_key=f"chapterize_{video_id_val}",
            request_id=request_id,
            run_inline=run_inline,
            caller_role=teacher.role,
            caller_id=teacher.id,
        )
    except Exception:
        db.rollback()
        db.refresh(video)
        if video.outline_status == OutlineStatus.PROCESSING:
            video.outline_status = OutlineStatus.FAILED
            db.commit()
        raise
    _finalize_video_chapterization_submission(db, video, job_data)

    record_audit(
        db,
        actor=teacher,
        action="UPLOAD_VIDEO_TRIGGER_AI",
        target_type="video_resource",
        target_id=video.id,
        detail=f"上传视频《{title}》并提交 AI 章节化任务 ({video.ai_job_id})",
    )
    db.commit()
    return {
        "video_id": video.id,
        "title": video.title,
        "outline_status": video.outline_status,
        "ai_job_id": video.ai_job_id,
        "job_status": job_data.get("status"),
        "error_message": job_data.get("error_message"),
    }


def _finalize_video_chapterization_submission(db: Session, video: VideoResource, job_data: dict[str, Any]) -> None:
    """结合并发 Webhook 最新状态收口视频章节化任务提交，避免覆盖已完成或正在校准的提纲。"""
    db.rollback()
    db.refresh(video)
    if not video.ai_job_id or video.outline_status == OutlineStatus.PROCESSING:
        video.ai_job_id = job_data.get("job_id")
    if job_data.get("status") == "succeeded" and job_data.get("result"):
        apply_chapterization_result_to_video(db, video, job_data["result"])
    elif job_data.get("status") in ("failed", "cancelled") and video.outline_status == OutlineStatus.PROCESSING:
        video.outline_status = OutlineStatus.FAILED


def apply_chapterization_result_to_video(db: Session, video: VideoResource, result: dict[str, Any]) -> OutlineVersion:
    """将 AI 生成的章节与时间戳幂等写入草稿版本（遵循 Human-in-the-Loop，默认不直接发布）。"""
    existing_ai_ver = db.scalars(
        select(OutlineVersion)
        .where(OutlineVersion.video_id == video.id, OutlineVersion.source == "ai_generated")
        .order_by(OutlineVersion.version_no.desc())
    ).first()
    if existing_ai_ver and video.outline_status != OutlineStatus.PROCESSING:
        return existing_ai_ver

    if result.get("duration_sec"):
        video.duration_sec = max(1, int(result["duration_sec"]))

    raw_chapters = result.get("chapters") or []
    normalized_chapters = [
        {
            "chapter_id": ch.get("chapter_id") or f"ch_{video.id}_{idx + 1}",
            "order_index": idx + 1,
            "title": ch.get("title", f"第 {idx + 1} 节"),
            "summary": ch.get("summary", ""),
            "start_sec": int(ch.get("start_sec", 0)),
            "end_sec": int(ch.get("end_sec", video.duration_sec)),
            "knowledge_points": ch.get("knowledge_points") or [],
        }
        for idx, ch in enumerate(raw_chapters)
    ]

    if result.get("transcript_segments"):
        video.transcript_json = result["transcript_segments"]

    asr_note = result.get("asr_provider_used") or "ai_pipeline"
    max_ver = db.scalar(select(func.max(OutlineVersion.version_no)).where(OutlineVersion.video_id == video.id)) or 0
    new_ver = OutlineVersion(
        video_id=video.id,
        version_no=max_ver + 1,
        source="ai_generated",
        chapters_json=normalized_chapters,
        change_note=f"AI 自动转写与章节切分初稿 (引擎: {asr_note}，待教师校准发布)",
        is_published=False,
        created_by="system_ai",
    )
    db.add(new_ver)
    if video.outline_status != OutlineStatus.PUBLISHED:
        video.outline_status = OutlineStatus.DRAFT_REVIEW
    db.flush()
    return new_ver


async def upload_real_video_file_and_trigger_ai(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    video_file: UploadFile,
    subtitle_file: UploadFile | None = None,
    title: str = "",
    knowledge_points: list[str] | None = None,
    run_inline: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    course = ensure_course_owner_or_admin(db, course_id, teacher)
    disk_path, rel_media_url, ai_fetch_url, size_mb = await save_video_upload(video_file)

    try:
        _check_course_storage_quota(course, size_mb)
        probed_duration = await asyncio.to_thread(probe_video_duration_sec, disk_path, 300)

        subtitle_segments: list[dict[str, Any]] = []
        if subtitle_file and subtitle_file.filename:
            sub_bytes = await subtitle_file.read(MAX_SUBTITLE_BYTES + 1)
            if len(sub_bytes) > MAX_SUBTITLE_BYTES:
                raise PlatformError("SUBTITLE_TOO_LARGE", "字幕文件不能超过 5 MB", status_code=413)
            if sub_bytes:
                subtitle_segments = await asyncio.to_thread(
                    parse_subtitle_bytes, subtitle_file.filename, sub_bytes
                )
                if subtitle_segments:
                    probed_duration = max(probed_duration, int(subtitle_segments[-1]["end_sec"]))

        resolved_title = title.strip() or (video_file.filename or "新上传授课视频").rsplit(".", 1)[0]
        video = VideoResource(
            course_id=course_id,
            title=resolved_title,
            media_url=rel_media_url,
            duration_sec=probed_duration,
            order_index=_next_video_order_index(db, course_id),
            file_size_mb=size_mb,
            outline_status=OutlineStatus.PROCESSING,
            transcript_json=subtitle_segments or [],
        )
        db.add(video)
        adjust_course_storage_used_mb(db, course_id, size_mb)
        db.commit()
    except Exception:
        db.rollback()
        unlink_media_rel_url(rel_media_url)
        raise

    try:
        job_data = await ai_client.submit_video_chapterization_job(
            course_id=course_id,
            payload={
                "video_id": video.id,
                "video_title": resolved_title,
                "media_url": ai_fetch_url,
                "duration_sec": probed_duration,
                "transcript_segments": subtitle_segments,
                "knowledge_points": knowledge_points or [],
            },
            idempotency_key=f"chapterize_{video.id}",
            request_id=request_id,
            run_inline=run_inline,
            caller_role=teacher.role,
            caller_id=teacher.id,
        )
    except Exception:
        db.rollback()
        db.refresh(video)
        if video.outline_status == OutlineStatus.PROCESSING:
            video.outline_status = OutlineStatus.FAILED
            db.commit()
        raise
    _finalize_video_chapterization_submission(db, video, job_data)

    record_audit(
        db,
        actor=teacher,
        action="UPLOAD_REAL_VIDEO_FILE",
        target_type="video_resource",
        target_id=video.id,
        detail=f"上传真实视频文件《{resolved_title}》({size_mb}MB, {probed_duration}s) 并启动 AI 语音章节化任务 ({video.ai_job_id})",
    )
    db.commit()
    return {
        "video_id": video.id,
        "title": video.title,
        "media_url": video.media_url,
        "duration_sec": video.duration_sec,
        "file_size_mb": size_mb,
        "outline_status": video.outline_status,
        "ai_job_id": video.ai_job_id,
        "job_status": job_data.get("status"),
        "error_message": job_data.get("error_message"),
    }


def init_chunk_video_upload(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    filename: str,
    title: str,
    total_size: int,
    total_chunks: int,
) -> tuple[dict[str, Any], int]:
    course = ensure_course_owner_or_admin(db, course_id, teacher)
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTS:
        raise PlatformError(
            "UNSUPPORTED_VIDEO_FORMAT",
            f"不支持的视频/音频格式 '{ext}'，请上传 {', '.join(sorted(ALLOWED_VIDEO_EXTS))}",
            status_code=400,
        )
    size_mb = round(max(0.1, total_size / (1024 * 1024)), 2)
    if size_mb > settings.max_video_upload_mb:
        raise PlatformError("VIDEO_TOO_LARGE", f"视频超出最大允许体积 ({settings.max_video_upload_mb} MB)", status_code=413)
    _check_course_storage_quota(course, size_mb)

    existing = db.scalars(
        select(ChunkUploadSession)
        .where(
            ChunkUploadSession.course_id == course_id,
            ChunkUploadSession.user_id == teacher.id,
            ChunkUploadSession.filename == filename,
            ChunkUploadSession.total_size == total_size,
            ChunkUploadSession.total_chunks == total_chunks,
            ChunkUploadSession.status == "uploading",
        )
        .order_by(ChunkUploadSession.created_at.desc())
    ).first()

    if existing and existing.temp_dir:
        temp_dir = Path(existing.temp_dir)
        temp_dir.mkdir(parents=True, exist_ok=True)
        verified_chunks = sorted(
            idx
            for idx in (existing.received_chunks_json or [])
            if (temp_dir / f"chunk_{int(idx):06d}.part").is_file()
        )
        if verified_chunks != existing.received_chunks_json:
            existing.received_chunks_json = verified_chunks
            db.commit()
        return (
            {
                "upload_id": existing.upload_id,
                "resumed": True,
                "uploaded_chunks": verified_chunks,
                "total_chunks": existing.total_chunks,
            },
            200,
        )

    sess = ChunkUploadSession(
        course_id=course_id,
        user_id=teacher.id,
        filename=filename,
        title=title.strip() or Path(filename).stem,
        total_size=total_size,
        total_chunks=total_chunks,
        received_chunks_json=[],
        status="uploading",
    )
    db.add(sess)
    db.flush()
    t_dir = prepare_chunk_temp_dir(sess.upload_id)
    sess.temp_dir = str(t_dir)
    db.commit()
    return (
        {
            "upload_id": sess.upload_id,
            "resumed": False,
            "uploaded_chunks": [],
            "total_chunks": sess.total_chunks,
        },
        201,
    )


def _scan_verified_chunk_indices(temp_dir: Path, total_chunks: int) -> list[int]:
    if not temp_dir.is_dir():
        return []
    found: list[int] = []
    for idx in range(total_chunks):
        if (temp_dir / f"chunk_{idx:06d}.part").is_file():
            found.append(idx)
    return found


def save_chunk_part(
    db: Session,
    *,
    teacher: User,
    upload_id: str,
    chunk_index: int,
    chunk_bytes: bytes,
) -> dict[str, Any]:
    if not chunk_bytes:
        raise PlatformError("EMPTY_CHUNK", "上传的分片内容为空", status_code=400)
    if len(chunk_bytes) > MAX_SINGLE_CHUNK_BYTES:
        raise PlatformError("CHUNK_TOO_LARGE", "单个分片大小不能超过 64 MB", status_code=413)

    lock = _get_upload_lock(upload_id)
    with lock:
        sess = db.get(ChunkUploadSession, upload_id)
        if not sess:
            raise PlatformError("UPLOAD_SESSION_NOT_FOUND", "分片上传会话不存在", status_code=404)
        db.refresh(sess)
        ensure_course_owner_or_admin(db, sess.course_id, teacher)
        if sess.status != "uploading":
            raise PlatformError("UPLOAD_SESSION_CLOSED", "该分片上传会话已完成或已关闭", status_code=400)
        if chunk_index < 0 or chunk_index >= sess.total_chunks:
            raise PlatformError("INVALID_CHUNK_INDEX", f"非法的分片序号: {chunk_index}", status_code=400)

        temp_dir = Path(sess.temp_dir) if sess.temp_dir else prepare_chunk_temp_dir(sess.upload_id)
        temp_dir.mkdir(parents=True, exist_ok=True)
        part_path = temp_dir / f"chunk_{chunk_index:06d}.part"

        existing_other_bytes = 0
        for p in temp_dir.glob("chunk_*.part"):
            if p.name == part_path.name:
                continue
            try:
                existing_other_bytes += p.stat().st_size
            except OSError:
                continue

        max_video_bytes = settings.max_video_upload_mb * 1024 * 1024
        declared_cap = min(max_video_bytes, max(int(sess.total_size or 0), 0) + 1024 * 1024)
        if existing_other_bytes + len(chunk_bytes) > declared_cap:
            raise PlatformError("VIDEO_TOO_LARGE", "累计分片大小超出声明或允许的最大视频体积", status_code=413)

        part_tmp = temp_dir / f"chunk_{chunk_index:06d}.part.tmp"
        part_tmp.write_bytes(chunk_bytes)
        os.replace(part_tmp, part_path)

        received = _scan_verified_chunk_indices(temp_dir, sess.total_chunks)
        sess.received_chunks_json = received
        sess.temp_dir = str(temp_dir)
        db.commit()
        return {
            "upload_id": sess.upload_id,
            "chunk_index": chunk_index,
            "received_count": len(received),
            "uploaded_chunks": received,
            "total_chunks": sess.total_chunks,
        }


async def complete_chunk_video_upload(
    db: Session,
    *,
    teacher: User,
    upload_id: str,
    title: str = "",
    knowledge_points: list[str] | None = None,
    run_inline: bool = False,
    subtitle_filename: str = "",
    subtitle_text: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    subtitle_segments: list[dict[str, Any]] = []
    clean_sub_text = (subtitle_text or "").strip()
    if clean_sub_text:
        sub_raw = clean_sub_text.encode("utf-8")
        if len(sub_raw) > MAX_SUBTITLE_BYTES:
            raise PlatformError("SUBTITLE_TOO_LARGE", "外挂字幕内容不能超过 5 MB", status_code=413)
        sub_name = (subtitle_filename or "subtitle.srt").strip() or "subtitle.srt"
        if Path(sub_name).suffix.lower() not in (".srt", ".vtt"):
            sub_name = f"{sub_name}.srt"
        subtitle_segments = await asyncio.to_thread(parse_subtitle_bytes, sub_name, sub_raw)

    lock = _get_upload_lock(upload_id)
    with lock:
        sess = db.get(ChunkUploadSession, upload_id)
        if not sess:
            raise PlatformError("UPLOAD_SESSION_NOT_FOUND", "分片上传会话不存在", status_code=404)
        db.refresh(sess)
        course = ensure_course_owner_or_admin(db, sess.course_id, teacher)
        resolved_title = title.strip() or sess.title or Path(sess.filename).stem
        if sess.status == "completed":
            existing_video = (
                db.get(VideoResource, sess.video_id)
                if getattr(sess, "video_id", None)
                else db.scalars(
                    select(VideoResource)
                    .where(VideoResource.course_id == course.id, VideoResource.title == resolved_title)
                    .order_by(VideoResource.created_at.desc())
                ).first()
            )
            if existing_video:
                return {
                    "video_id": existing_video.id,
                    "title": existing_video.title,
                    "media_url": existing_video.media_url,
                    "duration_sec": existing_video.duration_sec,
                    "file_size_mb": existing_video.file_size_mb,
                    "outline_status": existing_video.outline_status,
                    "ai_job_id": existing_video.ai_job_id,
                    "job_status": "succeeded" if existing_video.outline_status == OutlineStatus.DRAFT_REVIEW else "running",
                    "error_message": None,
                }
            raise PlatformError("UPLOAD_SESSION_CLOSED", "该分片上传会话已合并完成", status_code=400)
        if sess.status == "completing":
            # 持有当前会话锁进入时若仍为 completing，说明上次合并因进程重启中断，若分片目录仍在则直接恢复合并
            if not (sess.temp_dir and Path(sess.temp_dir).is_dir()):
                raise PlatformError("UPLOAD_COMPLETING", "该分片上传正在合并处理中，请稍后重试", status_code=409)
        elif sess.status != "uploading":
            raise PlatformError("UPLOAD_SESSION_CLOSED", "该分片上传会话已合并完成", status_code=400)

        temp_dir = Path(sess.temp_dir)
        verified_chunks = _scan_verified_chunk_indices(temp_dir, sess.total_chunks)
        verified_set = set(verified_chunks)
        missing = [i for i in range(sess.total_chunks) if i not in verified_set]
        if missing:
            raise PlatformError("CHUNKS_INCOMPLETE", f"仍有分片未上传完成: {missing[:10]}", status_code=400)

        sess.received_chunks_json = verified_chunks
        sess.status = "completing"
        sess_filename = sess.filename
        sess_total_chunks = sess.total_chunks
        db.commit()

    rel_media_url: str | None = None
    try:
        disk_path, rel_media_url, ai_fetch_url, size_mb = await asyncio.to_thread(
            merge_chunks_to_video, sess_filename, temp_dir, sess_total_chunks
        )
        _check_course_storage_quota(course, size_mb)

        probed_duration = await asyncio.to_thread(probe_video_duration_sec, disk_path, 300)
        if subtitle_segments:
            probed_duration = max(probed_duration, int(subtitle_segments[-1]["end_sec"]))

        video = VideoResource(
            course_id=course.id,
            title=resolved_title,
            media_url=rel_media_url,
            duration_sec=probed_duration,
            order_index=_next_video_order_index(db, course.id),
            file_size_mb=size_mb,
            outline_status=OutlineStatus.PROCESSING,
            transcript_json=subtitle_segments or [],
        )
        db.add(video)
        db.flush()
        sess.video_id = video.id
        sess.status = "completed"
        adjust_course_storage_used_mb(db, course.id, size_mb)
        db.commit()
    except Exception:
        db.rollback()
        if rel_media_url:
            unlink_media_rel_url(rel_media_url)
        sess_reset = db.get(ChunkUploadSession, upload_id)
        if sess_reset and sess_reset.status == "completing":
            sess_reset.status = "uploading" if temp_dir.is_dir() else "failed"
            db.commit()
        raise

    shutil.rmtree(temp_dir, ignore_errors=True)

    try:
        job_data = await ai_client.submit_video_chapterization_job(
            course_id=course.id,
            payload={
                "video_id": video.id,
                "video_title": resolved_title,
                "media_url": ai_fetch_url,
                "duration_sec": probed_duration,
                "transcript_segments": subtitle_segments,
                "knowledge_points": knowledge_points or [],
            },
            idempotency_key=f"chapterize_{video.id}",
            request_id=request_id,
            run_inline=run_inline,
            caller_role=teacher.role,
            caller_id=teacher.id,
        )
    except Exception:
        db.rollback()
        db.refresh(video)
        if video.outline_status == OutlineStatus.PROCESSING:
            video.outline_status = OutlineStatus.FAILED
            db.commit()
        raise
    _finalize_video_chapterization_submission(db, video, job_data)

    record_audit(
        db,
        actor=teacher,
        action="COMPLETE_CHUNK_VIDEO_UPLOAD",
        target_type="video_resource",
        target_id=video.id,
        detail=f"分片合并上传视频《{resolved_title}》({sess_total_chunks} 片, {size_mb}MB) 并启动 AI 章节化 ({video.ai_job_id})",
    )
    db.commit()
    return {
        "video_id": video.id,
        "title": video.title,
        "media_url": video.media_url,
        "duration_sec": video.duration_sec,
        "file_size_mb": size_mb,
        "outline_status": video.outline_status,
        "ai_job_id": video.ai_job_id,
        "job_status": job_data.get("status"),
        "error_message": job_data.get("error_message"),
    }


async def regenerate_single_chapter(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    start_sec: int,
    end_sec: int,
    current_title: str = "",
    instruction: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    s_sec = max(0, int(start_sec))
    e_sec = max(s_sec + 1, int(end_sec))
    all_segs = video.transcript_json or []
    matched_segs = [
        seg
        for seg in all_segs
        if int(seg.get("end_sec", int(seg.get("start_sec", 0)) + 1)) > s_sec and int(seg.get("start_sec", 0)) < e_sec
    ]
    if not matched_segs and all_segs:
        matched_segs = all_segs[:10]
    transcript_text = "\n".join(str(seg.get("text", "")).strip() for seg in matched_segs if seg.get("text"))

    raw_res = await ai_client.regenerate_chapter(
        {
            "course_id": video.course_id,
            "video_id": video.id,
            "video_title": video.title,
            "start_sec": s_sec,
            "end_sec": e_sec,
            "current_title": current_title,
            "instruction": instruction,
            "transcript_segments": matched_segs,
            "transcript_text": transcript_text,
        },
        request_id=request_id,
        caller_role=teacher.role,
        caller_id=teacher.id,
    )
    ch_obj = raw_res.get("chapter") if isinstance(raw_res.get("chapter"), dict) else raw_res
    result = {
        "title": str(ch_obj.get("title") or current_title or "重生成章节").strip(),
        "summary": str(ch_obj.get("summary") or "").strip(),
        "start_sec": int(ch_obj.get("start_sec", s_sec)),
        "end_sec": int(ch_obj.get("end_sec", e_sec)),
        "knowledge_points": ch_obj.get("knowledge_points") or [],
        "degraded": bool(raw_res.get("degraded", False)),
    }
    record_audit(
        db,
        actor=teacher,
        action="REGENERATE_VIDEO_CHAPTER",
        target_type="video_resource",
        target_id=video.id,
        detail=f"按时间段 [{s_sec}s-{e_sec}s] 重新生成单章提纲: {result['title']}",
    )
    db.commit()
    return result


async def sync_video_ai_job(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """主动向 AI 服务轮询该视频异步任务进度（当后台 ASR 完成时自动落库初稿版本）。"""
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    if not video.ai_job_id:
        return {"video_id": video.id, "outline_status": video.outline_status, "job_status": "none", "progress": 100}

    job_data = await ai_client.get_job(video.ai_job_id, request_id=request_id)
    if not job_data:
        return {"video_id": video.id, "outline_status": video.outline_status, "job_status": "unreachable", "progress": 0}

    j_status = job_data.get("status", "running")
    db.refresh(video)
    if j_status == "succeeded" and job_data.get("result") and video.outline_status == OutlineStatus.PROCESSING:
        apply_chapterization_result_to_video(db, video, job_data["result"])
        db.commit()
    elif j_status in ("failed", "cancelled") and video.outline_status == OutlineStatus.PROCESSING:
        video.outline_status = OutlineStatus.FAILED
        db.commit()

    return {
        "video_id": video.id,
        "outline_status": video.outline_status,
        "job_status": j_status,
        "progress": job_data.get("progress", 0),
        "error_message": job_data.get("error_message"),
    }


async def retry_video_ai_job(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    run_inline: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    """教师重新提交失败或中断的视频 AI 章节化任务。"""
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    existing_job: dict[str, Any] | None = None
    if video.ai_job_id:
        existing_job = await ai_client.get_job(video.ai_job_id, request_id=request_id)
        if video.outline_status == OutlineStatus.PROCESSING and existing_job and existing_job.get("status") in ("queued", "running"):
            raise PlatformError("JOB_ALREADY_ACTIVE", "该视频章节切分任务正在执行中，请等待完成", status_code=409)

    orig_payload = dict((existing_job or {}).get("payload") or {})
    retry_payload = {
        **orig_payload,
        "video_id": video.id,
        "video_title": video.title,
        "media_url": build_ai_fetch_media_url(video.media_url),
        "duration_sec": video.duration_sec,
        "transcript_segments": video.transcript_json or orig_payload.get("transcript_segments") or [],
        "knowledge_points": orig_payload.get("knowledge_points") or [],
    }

    prev_status = video.outline_status
    prev_job_id = video.ai_job_id
    video.outline_status = OutlineStatus.PROCESSING
    video.ai_job_id = None
    db.commit()

    try:
        job_data = await ai_client.submit_video_chapterization_job(
            course_id=video.course_id,
            payload=retry_payload,
            idempotency_key=f"chapterize_{video.id}_{uuid.uuid4().hex[:8]}",
            request_id=request_id,
            run_inline=run_inline,
            caller_role=teacher.role,
            caller_id=teacher.id,
        )
    except Exception:
        db.rollback()
        db.refresh(video)
        if video.ai_job_id is None and prev_job_id:
            video.ai_job_id = prev_job_id
        if video.outline_status == OutlineStatus.PROCESSING:
            video.outline_status = OutlineStatus.FAILED if prev_status != OutlineStatus.PUBLISHED else prev_status
        db.commit()
        raise

    _finalize_video_chapterization_submission(db, video, job_data)
    if prev_status == OutlineStatus.PUBLISHED and (job_data.get("degraded") or job_data.get("status") == "failed"):
        video.outline_status = prev_status
        video.ai_job_id = prev_job_id
    record_audit(
        db,
        actor=teacher,
        action="RETRY_VIDEO_CHAPTERIZATION",
        target_type="video_resource",
        target_id=video.id,
        detail=f"重新发起视频《{video.title}》AI 章节化任务 ({video.ai_job_id})",
    )
    db.commit()
    return {
        "video_id": video.id,
        "title": video.title,
        "outline_status": video.outline_status,
        "ai_job_id": video.ai_job_id,
        "job_status": job_data.get("status"),
        "error_message": job_data.get("error_message"),
    }


def query_video_outline_versions(db: Session, *, teacher: User, video_id: str) -> dict[str, Any]:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)
    versions = db.scalars(
        select(OutlineVersion)
        .where(OutlineVersion.video_id == video_id)
        .order_by(OutlineVersion.version_no.desc())
    ).all()
    return {
        "video": {
            "id": video.id,
            "title": video.title,
            "duration_sec": video.duration_sec,
            "outline_status": video.outline_status,
            "published_version_id": video.published_version_id,
            "transcript_segments": video.transcript_json or [],
        },
        "versions": [
            {
                "id": v.id,
                "version_no": v.version_no,
                "source": v.source,
                "chapters": v.chapters_json,
                "change_note": v.change_note,
                "is_published": v.is_published,
                "created_by": v.created_by,
                "created_at": v.created_at,
            }
            for v in versions
        ],
    }


def save_calibrated_outline(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    chapters: list[dict[str, Any]],
    change_note: str,
) -> OutlineVersion:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    cleaned: list[dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        try:
            start_s = max(0, int(float(ch.get("start_sec", 0) if ch.get("start_sec") is not None else 0)))
            raw_end_val = ch.get("end_sec")
            raw_end = int(float(raw_end_val)) if raw_end_val is not None else max(start_s + 1, video.duration_sec)
        except (TypeError, ValueError) as exc:
            raise PlatformError("INVALID_CHAPTER_TIME", f"第 {idx + 1} 节起止时间必须为合法数字", status_code=400) from exc
        end_s = max(start_s + 1, raw_end)
        cleaned.append(
            {
                "chapter_id": ch.get("chapter_id") or f"ch_{video.id}_{uuid.uuid4().hex[:6]}",
                "order_index": idx + 1,
                "title": str(ch.get("title", "")).strip() or f"第 {idx + 1} 节",
                "summary": str(ch.get("summary", "")).strip(),
                "start_sec": start_s,
                "end_sec": end_s,
                "knowledge_points": ch.get("knowledge_points") or [],
            }
        )

    max_ver = db.scalar(select(func.max(OutlineVersion.version_no)).where(OutlineVersion.video_id == video.id)) or 0
    ver = OutlineVersion(
        video_id=video.id,
        version_no=max_ver + 1,
        source="teacher_calibrated",
        chapters_json=cleaned,
        change_note=change_note or "教师人工编辑校准章节与时间戳",
        is_published=False,
        created_by=teacher.id,
    )
    db.add(ver)
    db.flush()
    if video.outline_status in (OutlineStatus.FAILED, OutlineStatus.PROCESSING):
        video.outline_status = OutlineStatus.DRAFT_REVIEW

    record_audit(
        db,
        actor=teacher,
        action="CALIBRATE_VIDEO_OUTLINE",
        target_type="video_resource",
        target_id=video.id,
        detail=f"保存第 v{ver.version_no} 版人工校准提纲（共 {len(cleaned)} 节）",
    )
    db.commit()
    return ver


async def _sync_published_outline_chunks(
    *,
    video: VideoResource,
    target_ver: OutlineVersion,
    teacher: User,
    request_id: str | None = None,
    raise_on_sync_error: bool = True,
) -> None:
    if video.is_hidden:
        return
    for ch in target_ver.chapters_json:
        ch_start = int(ch.get("start_sec", 0))
        ch_end = int(ch.get("end_sec", video.duration_sec))
        seg_text = "\n".join(
            s["text"]
            for s in (video.transcript_json or [])
            if int(s.get("start_sec", 0)) >= ch_start and int(s.get("start_sec", 0)) < max(ch_end, ch_start + 1)
        )
        try:
            idx_res = await ai_client.upsert_document(
                course_id=video.course_id,
                document_id=f"transcript_{video.id}_{ch.get('order_index', 1)}",
                title=f"{video.title} - {ch.get('title', '')}",
                source_type="video_transcript",
                content=f"{ch.get('title', '')}\n{ch.get('summary', '')}\n{seg_text}",
                metadata={
                    "video_id": video.id,
                    "chapter_id": ch.get("chapter_id"),
                    "start_sec": ch_start,
                },
                request_id=request_id,
                caller_role=teacher.role,
                caller_id=teacher.id,
            )
            if isinstance(idx_res, dict) and idx_res.get("degraded"):
                err_msg = str(idx_res.get("error") or "AI 知识库同步服务暂不可达")
                if video.transcript_json and raise_on_sync_error:
                    raise PlatformError(
                        "AI_KB_SYNC_FAILED",
                        f"同步视频提纲切片至 AI 知识库失败: {err_msg}",
                        status_code=502,
                    )
                logger.warning("Outline chapter KB sync degraded for %s: %s", video.id, err_msg)
        except PlatformError as exc:
            if video.transcript_json and raise_on_sync_error:
                raise
            logger.warning(
                "Outline chapter KB sync skipped for %s (%s: %s)",
                video.id,
                exc.code,
                exc.message,
            )


async def publish_outline_version(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    version_id: str,
    request_id: str | None = None,
) -> OutlineVersion:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    target_ver = db.get(OutlineVersion, version_id)
    if not target_ver or target_ver.video_id != video.id:
        raise PlatformError("OUTLINE_VERSION_NOT_FOUND", "指定的提纲历史版本不存在", status_code=404)

    all_vers = list(db.scalars(select(OutlineVersion).where(OutlineVersion.video_id == video.id)).all())
    all_prev_indices: set[int] = set()
    for v in all_vers:
        for idx, ch in enumerate(v.chapters_json or [], start=1):
            all_prev_indices.add(int(ch.get("order_index") or idx))

    new_indices = {
        int(ch.get("order_index") or idx)
        for idx, ch in enumerate(target_ver.chapters_json or [], start=1)
    }

    # 先同步发布提纲切片至 AI 知识库，再提交发布状态，避免嵌入失败造成“库已发布、知识库未同步”分裂
    await _sync_published_outline_chunks(
        video=video,
        target_ver=target_ver,
        teacher=teacher,
        request_id=request_id,
        raise_on_sync_error=True,
    )

    for v in all_vers:
        v.is_published = v.id == target_ver.id
    video.published_version_id = target_ver.id
    video.outline_status = OutlineStatus.PUBLISHED

    record_audit(
        db,
        actor=teacher,
        action="PUBLISH_VIDEO_OUTLINE",
        target_type="video_resource",
        target_id=video.id,
        detail=f"正式发布提纲版本 v{target_ver.version_no} 对学生端可见",
    )
    db.commit()

    for stale_idx in sorted(all_prev_indices - new_indices):
        await ai_client.delete_document(
            course_id=video.course_id,
            document_id=f"transcript_{video.id}_{stale_idx}",
            request_id=request_id,
        )
    return target_ver


async def upload_course_document(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    title: str,
    file_format: str,
    content_text: str,
    request_id: str | None = None,
) -> CourseDocument:
    course = ensure_course_owner_or_admin(db, course_id, teacher)
    est_mb = round(max(0.2, len(content_text) / 50000), 2)
    _check_course_storage_quota(course, est_mb)

    doc_id = generate_uid("doc")
    idx_res = await ai_client.upsert_document(
        course_id=course_id,
        document_id=doc_id,
        title=title,
        source_type="document",
        content=content_text,
        metadata={"file_format": file_format},
        request_id=request_id,
        caller_role=teacher.role,
        caller_id=teacher.id,
    )

    doc = CourseDocument(
        id=doc_id,
        course_id=course_id,
        title=title,
        file_format=file_format,
        content_text=content_text,
        index_status=DocumentIndexStatus.READY if not idx_res.get("degraded") else DocumentIndexStatus.STALE,
        file_size_mb=est_mb,
    )
    try:
        db.add(doc)
        adjust_course_storage_used_mb(db, course_id, doc.file_size_mb)
        record_audit(
            db,
            actor=teacher,
            action="UPLOAD_COURSE_DOCUMENT",
            target_type="course_document",
            target_id=doc.id,
            detail=f"上传课程讲义《{title}》并构建 RAG 知识索引 ({doc.index_status})",
        )
        db.commit()
    except Exception:
        db.rollback()
        await ai_client.delete_document(course_id=course_id, document_id=doc_id, request_id=request_id)
        raise
    return doc


async def upload_real_document_file(
    db: Session,
    *,
    teacher: User,
    course_id: str,
    document_file: UploadFile,
    title: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    course = ensure_course_owner_or_admin(db, course_id, teacher)
    orig_name = document_file.filename or "document.pdf"
    raw_bytes, rel_file_url, size_mb = await save_document_upload(document_file)
    try:
        _check_course_storage_quota(course, size_mb)

        async def _cloud_ocr(images: list[str]) -> list[str] | None:
            return await ai_client.extract_ocr_pages(
                course_id=course_id,
                images=images,
                request_id=request_id,
                caller_role=teacher.role,
                caller_id=teacher.id,
            )

        ocr_status: dict[str, Any] = {}
        file_format, extracted_text = await parse_document_bytes_async(
            orig_name,
            raw_bytes,
            cloud_ocr_fn=_cloud_ocr,
            ocr_status_out=ocr_status,
        )
    except PlatformError:
        unlink_media_rel_url(rel_file_url)
        raise
    except Exception as exc:
        unlink_media_rel_url(rel_file_url)
        raise PlatformError("DOCUMENT_PARSE_FAILED", f"文档解析失败，请检查文件是否损坏: {exc}", status_code=400) from exc

    resolved_title = title.strip() or orig_name
    doc_id = generate_uid("doc")
    try:
        idx_res = await ai_client.upsert_document(
            course_id=course_id,
            document_id=doc_id,
            title=resolved_title,
            source_type="document",
            content=extracted_text,
            metadata={"file_format": file_format, "file_url": rel_file_url},
            request_id=request_id,
            caller_role=teacher.role,
            caller_id=teacher.id,
        )
    except Exception:
        unlink_media_rel_url(rel_file_url)
        raise

    ocr_degraded = bool(ocr_status.get("ocr_degraded"))
    doc = CourseDocument(
        id=doc_id,
        course_id=course_id,
        title=resolved_title,
        file_format=file_format,
        file_url=rel_file_url,
        content_text=extracted_text,
        index_status=(
            DocumentIndexStatus.STALE
            if (idx_res.get("degraded") or ocr_degraded)
            else DocumentIndexStatus.READY
        ),
        file_size_mb=size_mb,
    )
    try:
        db.add(doc)
        adjust_course_storage_used_mb(db, course_id, size_mb)
        ocr_note = (
            f"（注意：第 {','.join(str(p) for p in (ocr_status.get('failed_pages') or [])[:10])} 页扫描件 OCR 未完成，已标为待重建）"
            if ocr_degraded
            else ""
        )
        record_audit(
            db,
            actor=teacher,
            action="UPLOAD_REAL_DOCUMENT_FILE",
            target_type="course_document",
            target_id=doc.id,
            detail=f"上传真实资料文件《{resolved_title}》({file_format}, {size_mb}MB, 提取 {len(extracted_text)} 字){ocr_note} 并构建 RAG 索引",
        )
        db.commit()
    except Exception:
        db.rollback()
        unlink_media_rel_url(rel_file_url)
        await ai_client.delete_document(course_id=course_id, document_id=doc_id, request_id=request_id)
        raise

    return {
        "id": doc.id,
        "title": doc.title,
        "file_format": doc.file_format,
        "file_url": doc.file_url,
        "file_size_mb": doc.file_size_mb,
        "extracted_chars": len(extracted_text),
        "chunk_count": idx_res.get("document_chunk_count", 0),
        "index_status": doc.index_status,
        "ocr_degraded": ocr_degraded,
        "ocr_failed_pages": ocr_status.get("failed_pages", []),
    }


async def reindex_course_document(
    db: Session,
    *,
    teacher: User,
    document_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    doc = db.get(CourseDocument, document_id)
    if not doc:
        raise PlatformError("DOCUMENT_NOT_FOUND", "讲义资料不存在", status_code=404)
    ensure_course_owner_or_admin(db, doc.course_id, teacher)

    meta: dict[str, Any] = {"file_format": doc.file_format}
    if doc.file_url:
        meta["file_url"] = doc.file_url
    idx_res = await ai_client.upsert_document(
        course_id=doc.course_id,
        document_id=doc.id,
        title=doc.title,
        source_type="document",
        content=doc.content_text,
        metadata=meta,
        request_id=request_id,
        caller_role=teacher.role,
        caller_id=teacher.id,
    )
    doc.index_status = DocumentIndexStatus.READY if not idx_res.get("degraded") else DocumentIndexStatus.STALE
    record_audit(
        db,
        actor=teacher,
        action="REINDEX_COURSE_DOCUMENT",
        target_type="course_document",
        target_id=doc.id,
        detail=f"重建课程讲义《{doc.title}》向量索引 ({doc.index_status})",
    )
    db.commit()
    return {
        "id": doc.id,
        "title": doc.title,
        "index_status": doc.index_status,
        "chunk_count": idx_res.get("document_chunk_count", 0),
    }


async def delete_course_document(
    db: Session,
    *,
    teacher: User,
    document_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    doc = db.get(CourseDocument, document_id)
    if not doc:
        raise PlatformError("DOCUMENT_NOT_FOUND", "讲义资料不存在", status_code=404)
    course = ensure_course_owner_or_admin(db, doc.course_id, teacher)

    new_storage_used = float(course.storage_used_mb or 0.0)
    if doc.index_status != DocumentIndexStatus.REMOVED:
        new_storage_used = adjust_course_storage_used_mb(db, doc.course_id, -(doc.file_size_mb or 0.0))

    file_url_bak = doc.file_url
    doc_course_id = doc.course_id
    doc_id_bak = doc.id
    title_bak = doc.title
    db.delete(doc)
    record_audit(
        db,
        actor=teacher,
        action="DELETE_COURSE_DOCUMENT",
        target_type="course_document",
        target_id=document_id,
        detail=f"删除讲义《{title_bak}》并清理 AI 知识库索引",
    )
    db.commit()

    safe_unlink_media_if_unreferenced(db, file_url_bak)
    await ai_client.delete_document(course_id=doc_course_id, document_id=doc_id_bak, request_id=request_id)
    return {"deleted": True, "id": document_id, "storage_used_mb": new_storage_used}


async def delete_course_video(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    course = ensure_course_owner_or_admin(db, video.course_id, teacher)

    chapter_indices = collect_video_transcript_indices(db, video_id=video.id)
    media_url_bak = video.media_url
    video_course_id = video.course_id
    video_id_bak = video.id

    new_storage_used = float(course.storage_used_mb or 0.0)
    if not video.is_hidden:
        new_storage_used = adjust_course_storage_used_mb(db, video.course_id, -(video.file_size_mb or 0.0))

    title_bak = video.title
    db.execute(delete(VideoNote).where(VideoNote.video_id == video.id))
    db.execute(delete(LearningEvent).where(LearningEvent.video_id == video.id))
    db.execute(delete(OutlineVersion).where(OutlineVersion.video_id == video.id))
    db.delete(video)

    record_audit(
        db,
        actor=teacher,
        action="DELETE_COURSE_VIDEO",
        target_type="video_resource",
        target_id=video_id,
        detail=f"删除授课视频《{title_bak}》并清理提纲版本与 AI 知识库转写切片",
    )
    db.commit()

    for ch_idx in chapter_indices:
        await ai_client.delete_document(
            course_id=video_course_id,
            document_id=f"transcript_{video_id_bak}_{ch_idx}",
            request_id=request_id,
        )
    safe_unlink_media_if_unreferenced(db, media_url_bak)
    return {"deleted": True, "id": video_id, "storage_used_mb": new_storage_used}


async def update_course_video(
    db: Session,
    *,
    teacher: User,
    video_id: str,
    title: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    video = db.get(VideoResource, video_id)
    if not video:
        raise PlatformError("VIDEO_NOT_FOUND", "视频资源不存在", status_code=404)
    ensure_course_owner_or_admin(db, video.course_id, teacher)

    clean_title = (title or "").strip()
    if not clean_title:
        raise PlatformError("VALIDATION_ERROR", "视频名称不能为空", status_code=400)

    old_title = video.title
    video.title = clean_title
    if clean_title != old_title and video.published_version_id:
        target_ver = db.get(OutlineVersion, video.published_version_id)
        if target_ver:
            await _sync_published_outline_chunks(
                video=video,
                target_ver=target_ver,
                teacher=teacher,
                request_id=request_id,
                raise_on_sync_error=False,
            )

    record_audit(
        db,
        actor=teacher,
        action="UPDATE_COURSE_VIDEO",
        target_type="video_resource",
        target_id=video.id,
        detail=f"修改授课视频名称：《{old_title}》 -> 《{clean_title}》",
    )
    db.commit()
    return {
        "id": video.id,
        "course_id": video.course_id,
        "title": video.title,
        "outline_status": video.outline_status,
    }
