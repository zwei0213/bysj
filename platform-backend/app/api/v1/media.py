"""
支持 HTTP 206 Partial Content 字节范围拖拽流式播放的媒体分发路由 (/media/{category}/{filename})。
安全策略：
- `covers` 课程封面公开可见；
- `videos` / `documents` / `subtitles` 必须携带有效 HMAC 能力签名 (`?sig=`)、Bearer JWT 或内部 `X-Service-Key`，防未授权枚举下载；
- 包含严格的路径穿越防御，适配原生 <video> 任意时间点跳转。
"""
from collections.abc import Iterator
import mimetypes
from pathlib import Path
import secrets
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import get_db
from app.core.enums import CourseStatus, DocumentIndexStatus, OutlineStatus, UserRole
from app.core.errors import PlatformError
from app.core.security import decode_jwt_token, verify_media_signature
from app.models.entities import Course, CourseDocument, Enrollment, User, VideoResource
from app.services.storage_service import ALLOWED_MEDIA_CATEGORIES, ensure_storage_dirs

router = APIRouter(tags=["MediaStreaming"])


def _iter_file_range(file_path: Path, start: int, length: int, chunk_size: int = 1024 * 256) -> Iterator[bytes]:
    with file_path.open("rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            data = f.read(min(chunk_size, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def _authorize_user_media_resource(db: Session, user: User, category: str, filename: str) -> None:
    """校验非管理员 Bearer 用户是否有权访问指定媒体文件，防止跨课 IDOR 与越权查看未发布大纲/下架资源。"""
    bare_rel = f"/media/{category}/{filename}"
    if category == "videos":
        matched_videos = list(
            db.scalars(
                select(VideoResource).where(
                    or_(
                        VideoResource.media_url == bare_rel,
                        VideoResource.media_url.like(f"{bare_rel}?%"),
                    )
                )
            ).all()
        )
        if not matched_videos:
            raise PlatformError("MEDIA_NOT_FOUND", "媒体资源不存在", status_code=404)
        for v in matched_videos:
            if v.is_hidden:
                continue
            course = db.get(Course, v.course_id)
            if not course:
                continue
            if course.teacher_id == user.id:
                return
            if course.status == CourseStatus.PUBLISHED and v.outline_status == OutlineStatus.PUBLISHED:
                enr = db.scalar(
                    select(Enrollment.id).where(
                        Enrollment.course_id == course.id,
                        Enrollment.student_id == user.id,
                    )
                )
                if enr:
                    return
        raise PlatformError("FORBIDDEN_MEDIA_ACCESS", "无权访问该视频资源", status_code=403)

    if category == "documents":
        matched_docs = list(
            db.scalars(
                select(CourseDocument).where(
                    or_(
                        CourseDocument.file_url == bare_rel,
                        CourseDocument.file_url.like(f"{bare_rel}?%"),
                    )
                )
            ).all()
        )
        if not matched_docs:
            raise PlatformError("MEDIA_NOT_FOUND", "媒体资源不存在", status_code=404)
        for d in matched_docs:
            if d.index_status == DocumentIndexStatus.REMOVED:
                continue
            course = db.get(Course, d.course_id)
            if not course:
                continue
            if course.teacher_id == user.id:
                return
            if course.status == CourseStatus.PUBLISHED:
                enr = db.scalar(
                    select(Enrollment.id).where(
                        Enrollment.course_id == course.id,
                        Enrollment.student_id == user.id,
                    )
                )
                if enr:
                    return
        raise PlatformError("FORBIDDEN_MEDIA_ACCESS", "无权访问该课程讲义", status_code=403)

    if category == "subtitles":
        raise PlatformError("FORBIDDEN_MEDIA_ACCESS", "无权直接下载字幕文件", status_code=403)


def _authorize_media_access(
    db: Session,
    category: str,
    filename: str,
    *,
    sig: str | None,
    exp: int | None,
    scope: str | None,
    authorization: str | None,
    service_key: str | None,
) -> bool:
    """校验媒体访问权限并返回 caller 是否具备特权身份（管理员、特权预览签名或内部服务密钥）。"""
    if service_key and secrets.compare_digest(service_key, settings.ai_service_key):
        return True
    if authorization and authorization.lower().startswith("bearer "):
        claims = decode_jwt_token(authorization.split(" ", 1)[1].strip(), expected_use="access")
        user = db.get(User, claims.get("sub"))
        if not user or not user.is_active:
            raise PlatformError("ACCOUNT_DISABLED", "账号不存在或已被管理员停用", status_code=403)
        if user.role == UserRole.ADMIN:
            return True
        if category == "covers":
            return False
        _authorize_user_media_resource(db, user, category, filename)
        return False
    if category == "covers":
        return False
    clean_scope = (scope or "").strip()
    if verify_media_signature(category, filename, sig, exp=exp, scope=clean_scope):
        return clean_scope == "priv"
    raise PlatformError("UNAUTHORIZED_MEDIA_ACCESS", "缺少有效的媒体访问凭证或签名", status_code=401)


@router.get("/media/{category}/{filename}")
async def stream_media_file(
    category: str,
    filename: str,
    request: Request,
    sig: str | None = Query(default=None),
    exp: int | None = Query(default=None),
    scope: str | None = Query(default=None),
    range_header: str | None = Header(default=None, alias="Range"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    service_key: str | None = Header(default=None, alias="X-Service-Key"),
    db: Session = Depends(get_db),
):
    if category not in ALLOWED_MEDIA_CATEGORIES:
        raise PlatformError("MEDIA_NOT_FOUND", "不支持的媒体分类目录", status_code=404)

    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or Path(filename).name != filename
    ):
        raise PlatformError("MEDIA_NOT_FOUND", "非法的媒体文件名", status_code=404)

    is_privileged = _authorize_media_access(
        db,
        category,
        filename,
        sig=sig,
        exp=exp,
        scope=scope,
        authorization=authorization,
        service_key=service_key,
    )

    if category == "videos" and not is_privileged:
        bare_rel = f"/media/videos/{filename}"
        matched_videos = list(
            db.scalars(
                select(VideoResource).where(
                    or_(
                        VideoResource.media_url == bare_rel,
                        VideoResource.media_url.like(f"{bare_rel}?%"),
                    )
                )
            ).all()
        )
        if matched_videos and all(bool(v.is_hidden) for v in matched_videos):
            raise PlatformError("VIDEO_TAKEN_DOWN", "该视频资源已下架，暂不可访问", status_code=403)

    if category == "documents" and not is_privileged:
        bare_rel = f"/media/documents/{filename}"
        matched_docs = list(
            db.scalars(
                select(CourseDocument).where(
                    or_(
                        CourseDocument.file_url == bare_rel,
                        CourseDocument.file_url.like(f"{bare_rel}?%"),
                    )
                )
            ).all()
        )
        if matched_docs and all(d.index_status == DocumentIndexStatus.REMOVED for d in matched_docs):
            raise PlatformError("DOCUMENT_TAKEN_DOWN", "该讲义资料已下架，暂不可访问", status_code=403)

    storage_root = ensure_storage_dirs().resolve()
    category_dir = (storage_root / category).resolve()
    target = (category_dir / filename).resolve()
    if not target.is_relative_to(category_dir) or not target.is_file():
        raise PlatformError("MEDIA_NOT_FOUND", "媒体资源不存在", status_code=404)

    file_size = target.stat().st_size
    content_type, _ = mimetypes.guess_type(str(target))
    media_type = content_type or "application/octet-stream"

    base_headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
    }
    if target.suffix.lower() == ".svg" or media_type == "image/svg+xml":
        base_headers["Content-Security-Policy"] = "sandbox"
        base_headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    if not range_header or not range_header.startswith("bytes="):
        return FileResponse(
            path=str(target),
            media_type=media_type,
            headers=base_headers,
        )

    try:
        range_spec = range_header.replace("bytes=", "", 1).split(",")[0].strip()
        if "-" not in range_spec:
            raise ValueError("missing hyphen")
        start_str, end_str = [part.strip() for part in range_spec.split("-", 1)]
        if not start_str and not end_str:
            raise ValueError("empty range")
        if start_str == "" and end_str != "":
            suffix = int(end_str)
            if suffix <= 0 or file_size == 0:
                raise PlatformError("RANGE_NOT_SATISFIABLE", "请求字节区间越界", status_code=416)
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
            if start < 0 or end < 0:
                raise ValueError("negative range")
    except ValueError as exc:
        raise PlatformError("INVALID_BYTE_RANGE", "非法的 Range 请求头", status_code=416) from exc

    end = min(file_size - 1, end)
    if file_size == 0 or start >= file_size or start > end:
        raise PlatformError("RANGE_NOT_SATISFIABLE", "请求字节区间越界", status_code=416)

    chunk_len = end - start + 1
    stream_headers = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(chunk_len),
        "Cache-Control": "private, max-age=3600",
    }
    return StreamingResponse(
        _iter_file_range(target, start, chunk_len),
        status_code=206,
        media_type=media_type,
        headers=stream_headers,
    )
