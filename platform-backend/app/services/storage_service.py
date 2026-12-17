"""
对象存储服务（支持严格单文件大小配额保护、封面上传、分片缓存目录与流式落盘）。
"""
import ipaddress
from pathlib import Path
import re
import shutil
import socket
import time
from urllib.parse import parse_qs, urlparse
import uuid
from fastapi import UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.errors import PlatformError
from app.core.security import sign_media_path, verify_media_signature

ALLOWED_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".m4v", ".mp3", ".wav", ".avi"}
ALLOWED_COVER_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
ALLOWED_MEDIA_CATEGORIES = ("videos", "documents", "covers", "subtitles")
_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "169.254.170.2",
    "100.100.100.200",
    "metadata.google.internal",
    "metadata",
}


def ensure_storage_dirs() -> Path:
    root = Path(settings.storage_dir)
    for sub in ("videos", "documents", "covers", "subtitles", "chunks"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _safe_stem(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", stem).strip("_")
    return cleaned[:40] or "resource"


def parse_local_media_rel_url(rel_url: str | None) -> tuple[str, str] | None:
    if not rel_url or not rel_url.startswith("/media/"):
        return None
    clean_path = rel_url.split("?", 1)[0]
    parts = clean_path.lstrip("/").split("/")
    if len(parts) != 3 or parts[0] != "media":
        return None
    _, category, filename = parts
    if category not in ALLOWED_MEDIA_CATEGORIES:
        return None
    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or Path(filename).name != filename
    ):
        return None
    return category, filename


def unlink_media_rel_url(rel_url: str | None) -> None:
    parsed = parse_local_media_rel_url(rel_url)
    if not parsed:
        return
    category, filename = parsed
    root = ensure_storage_dirs().resolve()
    category_dir = (root / category).resolve()
    target = (category_dir / filename).resolve()
    if target.is_relative_to(category_dir) and target.is_file():
        target.unlink(missing_ok=True)


def _count_media_references(db: Session, category: str, filename: str) -> int:
    from app.models.entities import Course, CourseDocument, VideoResource

    bare = f"/media/{category}/{filename}"
    like_pat = f"{bare}?%"
    total = 0
    if category == "covers":
        total += int(
            db.scalar(
                select(func.count())
                .select_from(Course)
                .where(or_(Course.cover_url == bare, Course.cover_url.like(like_pat)))
            )
            or 0
        )
    elif category == "videos":
        total += int(
            db.scalar(
                select(func.count())
                .select_from(VideoResource)
                .where(or_(VideoResource.media_url == bare, VideoResource.media_url.like(like_pat)))
            )
            or 0
        )
    elif category == "documents":
        total += int(
            db.scalar(
                select(func.count())
                .select_from(CourseDocument)
                .where(or_(CourseDocument.file_url == bare, CourseDocument.file_url.like(like_pat)))
            )
            or 0
        )
    return total


def safe_unlink_media_if_unreferenced(db: Session, rel_url: str | None) -> None:
    """仅当数据库中不再有任何课程/视频/讲义引用该受控本地媒体文件时才从磁盘删除。"""
    parsed = parse_local_media_rel_url(rel_url)
    if not parsed:
        return
    category, filename = parsed
    if _count_media_references(db, category, filename) == 0:
        unlink_media_rel_url(f"/media/{category}/{filename}")


_CGNAT_NET_V4 = ipaddress.ip_network("100.64.0.0/10")


def _is_unsafe_non_global_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET_V4:
        return True
    return bool(
        not ip_obj.is_global
        or ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_reserved
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
    )


def _trusted_origin_tuples() -> set[tuple[str, str, int]]:
    out: set[tuple[str, str, int]] = set()
    for raw in (settings.public_backend_origin, settings.ai_service_base_url):
        if not raw:
            continue
        p = urlparse(raw)
        if p.scheme and p.hostname:
            port = p.port or (443 if p.scheme == "https" else 80)
            out.add((p.scheme.lower(), p.hostname.lower().rstrip("."), port))
    return out


def _validate_external_http_url(raw_url: str, *, allow_private_in_dev: bool, error_code: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PlatformError(error_code, "仅支持合法的 http(s) 资源地址", status_code=400)
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower().rstrip(".")
    if host in _BLOCKED_METADATA_HOSTS:
        raise PlatformError(error_code, "禁止访问云元数据服务地址", status_code=400)
    try:
        eff_port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise PlatformError(error_code, "URL 端口号格式非法", status_code=400) from exc

    is_trusted_origin = (scheme, host, eff_port) in _trusted_origin_tuples()

    is_ip = False
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
        is_ip = True
    except ValueError:
        ip_obj = None

    if is_ip and ip_obj is not None:
        if ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast or (
            isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET_V4
        ):
            raise PlatformError(error_code, "禁止指向链路本地或保留元数据 IP 地址", status_code=400)
        if settings.app_env == "production" and not is_trusted_origin and _is_unsafe_non_global_ip(ip_obj):
            raise PlatformError(error_code, "生产环境禁止指向内网或回环地址", status_code=400)
        return raw_url

    if settings.app_env == "production" and not is_trusted_origin:
        if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
            raise PlatformError(error_code, "生产环境禁止指向本地或内网域名", status_code=400)
        try:
            infos = socket.getaddrinfo(host, eff_port, type=socket.SOCK_STREAM)
            for info in infos:
                resolved_str = info[4][0].split("%")[0]
                try:
                    resolved_ip = ipaddress.ip_address(resolved_str)
                except ValueError:
                    continue
                if _is_unsafe_non_global_ip(resolved_ip):
                    raise PlatformError(error_code, "生产环境禁止目标域名解析到内网、回环或保留地址", status_code=400)
        except socket.gaierror:
            pass
    return raw_url


def _extract_same_origin_media_path(clean_url: str) -> str | None:
    parsed = urlparse(clean_url)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        try:
            eff_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return None
        pub = urlparse(settings.public_backend_origin or "")
        pub_port = pub.port or (443 if pub.scheme == "https" else 80) if pub.scheme else None
        if (
            pub.scheme
            and pub.hostname
            and parsed.scheme.lower() == pub.scheme.lower()
            and parsed.hostname.lower().rstrip(".") == pub.hostname.lower().rstrip(".")
            and eff_port == pub_port
            and parsed.path.startswith("/media/")
        ):
            return parsed.path
    return None


def validate_cover_url(db: Session, cover_url: str, *, current_course_id: str | None = None) -> str:
    from app.models.entities import Course

    clean = (cover_url or "").strip()
    if not clean:
        return ""
    local_override = _extract_same_origin_media_path(clean)
    local_target = local_override or (clean if clean.startswith("/media/") else None)
    if local_target:
        parsed = parse_local_media_rel_url(local_target)
        if not parsed or parsed[0] != "covers":
            raise PlatformError("INVALID_COVER_URL", "非法的本地封面路径", status_code=400)
        bare = f"/media/covers/{parsed[1]}"
        stmt = select(Course.id).where(or_(Course.cover_url == bare, Course.cover_url.like(f"{bare}?%")))
        if current_course_id:
            stmt = stmt.where(Course.id != current_course_id)
        if db.scalar(stmt):
            raise PlatformError("FORBIDDEN_COVER_REFERENCE", "不能引用其他课程已绑定的封面文件", status_code=403)
        return clean
    if clean.startswith(("http://", "https://")):
        return _validate_external_http_url(clean, allow_private_in_dev=True, error_code="INVALID_COVER_URL")
    raise PlatformError("INVALID_COVER_URL", "封面地址仅支持 http(s) 链接或平台上传封面路径", status_code=400)


def validate_video_media_url(db: Session, media_url: str, *, current_course_id: str) -> str:
    from app.models.entities import VideoResource

    clean = (media_url or "").strip()
    if not clean:
        return ""
    local_override = _extract_same_origin_media_path(clean)
    local_target = local_override or (clean if clean.startswith("/media/") else None)
    if local_target:
        parsed = parse_local_media_rel_url(local_target)
        if not parsed or parsed[0] != "videos":
            raise PlatformError("INVALID_MEDIA_URL", "非法的本地视频媒体路径", status_code=400)
        bare = f"/media/videos/{parsed[1]}"
        other_owner = db.scalar(
            select(VideoResource.id).where(
                VideoResource.course_id != current_course_id,
                or_(VideoResource.media_url == bare, VideoResource.media_url.like(f"{bare}?%")),
            )
        )
        if other_owner:
            raise PlatformError("FORBIDDEN_MEDIA_REFERENCE", "不能引用其他课程的视频存储文件", status_code=403)
        return clean
    if clean.startswith(("http://", "https://")):
        return _validate_external_http_url(clean, allow_private_in_dev=True, error_code="INVALID_MEDIA_URL")
    raise PlatformError("INVALID_MEDIA_URL", "视频地址仅支持 http(s) 链接或平台视频路径", status_code=400)


def build_signed_media_url(
    category: str,
    filename: str,
    *,
    ttl_seconds: int | None = None,
    scope: str = "",
) -> str:
    ttl = settings.media_url_ttl_seconds if ttl_seconds is None else ttl_seconds
    scope_suffix = f"&scope={scope}" if scope else ""
    if ttl and ttl > 0:
        exp = int(time.time()) + int(ttl)
        sig = sign_media_path(category, filename, exp=exp, scope=scope)
        return f"/media/{category}/{filename}?sig={sig}&exp={exp}{scope_suffix}"
    sig = sign_media_path(category, filename, scope=scope)
    return f"/media/{category}/{filename}?sig={sig}{scope_suffix}"


def refresh_signed_media_url(raw_url: str | None, *, scope: str = "") -> str:
    """为本地受控 `/media/{category}/{filename}` 资源动态维持有效签名（临近过期、已失效或跨密钥时自动重签）。"""
    if not raw_url:
        return ""
    parsed = parse_local_media_rel_url(raw_url)
    if not parsed:
        return raw_url
    category, filename = parsed
    if category == "covers" and not scope:
        return f"/media/covers/{filename}"

    if not scope and "?" in raw_url:
        qs = parse_qs(urlparse(raw_url).query)
        existing_sig = (qs.get("sig") or [""])[0]
        existing_exp_raw = (qs.get("exp") or [None])[0]
        existing_scope = (qs.get("scope") or [""])[0]
        if existing_sig and not existing_scope and existing_exp_raw is not None:
            try:
                exp_int = int(existing_exp_raw)
                if verify_media_signature(category, filename, existing_sig, exp=exp_int):
                    ttl = int(settings.media_url_ttl_seconds or 0)
                    min_remaining = max(60, ttl // 2) if ttl > 0 else 60
                    if exp_int - int(time.time()) > min_remaining:
                        return raw_url
            except (TypeError, ValueError):
                pass

    return build_signed_media_url(category, filename, scope=scope)


def build_ai_fetch_media_url(raw_url: str | None) -> str:
    """构建供 AI 服务拉取媒体的最新签名完整 URL。"""
    if not raw_url:
        return ""
    refreshed = refresh_signed_media_url(raw_url)
    if refreshed.startswith("/media/"):
        return f"{settings.public_backend_origin.rstrip('/')}{refreshed}"
    return refreshed


async def save_video_upload(upload: UploadFile) -> tuple[Path, str, str, float]:
    orig_name = upload.filename or "lecture.mp4"
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTS:
        raise PlatformError(
            "UNSUPPORTED_VIDEO_FORMAT",
            f"不支持的视频/音频格式 '{ext}'，请上传 {', '.join(sorted(ALLOWED_VIDEO_EXTS))}",
            status_code=400,
        )

    max_bytes = settings.max_video_upload_mb * 1024 * 1024
    root = ensure_storage_dirs()
    stored_name = f"vid_{uuid.uuid4().hex[:10]}_{_safe_stem(orig_name)}{ext}"
    dest = root / "videos" / stored_name

    total_bytes = 0
    with dest.open("wb") as f:
        while True:
            chunk = await upload.read(1024 * 256)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                f.close()
                dest.unlink(missing_ok=True)
                raise PlatformError(
                    "VIDEO_TOO_LARGE",
                    f"视频文件超出最大允许体积 ({settings.max_video_upload_mb} MB)",
                    status_code=413,
                )
            f.write(chunk)

    if total_bytes == 0:
        dest.unlink(missing_ok=True)
        raise PlatformError("EMPTY_VIDEO_FILE", "上传的视频文件为空", status_code=400)

    rel_url = build_signed_media_url("videos", stored_name)
    ai_fetch_url = f"{settings.public_backend_origin.rstrip('/')}{rel_url}"
    size_mb = round(max(0.1, total_bytes / (1024 * 1024)), 2)
    return dest, rel_url, ai_fetch_url, size_mb


async def save_document_upload(upload: UploadFile) -> tuple[bytes, str, float]:
    orig_name = upload.filename or "document.pdf"
    ext = Path(orig_name).suffix.lower()
    max_bytes = settings.max_document_upload_mb * 1024 * 1024

    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        piece = await upload.read(1024 * 256)
        if not piece:
            break
        total_bytes += len(piece)
        if total_bytes > max_bytes:
            raise PlatformError(
                "DOCUMENT_TOO_LARGE",
                f"文档文件超出最大允许体积 ({settings.max_document_upload_mb} MB)",
                status_code=413,
            )
        chunks.append(piece)

    raw = b"".join(chunks)
    if not raw:
        raise PlatformError("EMPTY_DOCUMENT_FILE", "上传的资料文件为空", status_code=400)

    root = ensure_storage_dirs()
    stored_name = f"doc_{uuid.uuid4().hex[:10]}_{_safe_stem(orig_name)}{ext}"
    dest = root / "documents" / stored_name
    dest.write_bytes(raw)

    rel_url = build_signed_media_url("documents", stored_name)
    size_mb = round(max(0.05, len(raw) / (1024 * 1024)), 2)
    return raw, rel_url, size_mb


async def save_cover_upload(upload: UploadFile) -> tuple[str, float]:
    orig_name = upload.filename or "cover.png"
    ext = Path(orig_name).suffix.lower() or ".png"
    if ext not in ALLOWED_COVER_EXTS:
        raise PlatformError(
            "UNSUPPORTED_COVER_FORMAT",
            f"不支持的封面图片格式 '{ext}'，请上传 {', '.join(sorted(ALLOWED_COVER_EXTS))}",
            status_code=400,
        )

    max_bytes = 10 * 1024 * 1024
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        piece = await upload.read(1024 * 128)
        if not piece:
            break
        total_bytes += len(piece)
        if total_bytes > max_bytes:
            raise PlatformError("COVER_TOO_LARGE", "课程封面图片不能超过 10 MB", status_code=413)
        chunks.append(piece)

    raw = b"".join(chunks)
    if not raw:
        raise PlatformError("EMPTY_COVER_FILE", "上传的封面文件为空", status_code=400)

    root = ensure_storage_dirs()
    stored_name = f"cov_{uuid.uuid4().hex[:10]}_{_safe_stem(orig_name)}{ext}"
    dest = root / "covers" / stored_name
    dest.write_bytes(raw)

    rel_url = f"/media/covers/{stored_name}"
    size_mb = round(max(0.02, len(raw) / (1024 * 1024)), 2)
    return rel_url, size_mb


def prepare_chunk_temp_dir(upload_id: str) -> Path:
    root = ensure_storage_dirs()
    temp_dir = root / "chunks" / upload_id
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir


def cleanup_stale_chunk_dirs(max_age_hours: int = 48) -> int:
    """清理超过指定小时数且未完成的遗留分片临时目录，防止大视频断点残留撑爆磁盘。"""
    chunks_root = ensure_storage_dirs() / "chunks"
    if not chunks_root.is_dir():
        return 0
    cutoff = time.time() - max(1, max_age_hours) * 3600
    removed = 0
    for entry in chunks_root.iterdir():
        if not entry.is_dir():
            continue
        try:
            mtime = entry.stat().st_mtime
            for child in entry.iterdir():
                try:
                    c_mtime = child.stat().st_mtime
                    if c_mtime > mtime:
                        mtime = c_mtime
                except OSError:
                    continue
            if mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def merge_chunks_to_video(
    filename: str,
    temp_dir: Path,
    total_chunks: int,
    *,
    remove_temp_dir: bool = False,
) -> tuple[Path, str, str, float]:
    ext = Path(filename or "lecture.mp4").suffix.lower() or ".mp4"
    if ext not in ALLOWED_VIDEO_EXTS:
        raise PlatformError(
            "UNSUPPORTED_VIDEO_FORMAT",
            f"不支持的视频/音频格式 '{ext}'",
            status_code=400,
        )

    root = ensure_storage_dirs()
    stored_name = f"vid_{uuid.uuid4().hex[:10]}_{_safe_stem(filename)}{ext}"
    dest = root / "videos" / stored_name

    max_bytes = settings.max_video_upload_mb * 1024 * 1024
    total_bytes = 0
    with dest.open("wb") as out_f:
        for idx in range(total_chunks):
            part_path = temp_dir / f"chunk_{idx:06d}.part"
            if not part_path.is_file():
                out_f.close()
                dest.unlink(missing_ok=True)
                raise PlatformError("CHUNKS_INCOMPLETE", f"缺少第 {idx} 号视频分片，无法合并", status_code=400)
            with part_path.open("rb") as in_f:
                while True:
                    buf = in_f.read(1024 * 256)
                    if not buf:
                        break
                    total_bytes += len(buf)
                    if total_bytes > max_bytes:
                        out_f.close()
                        dest.unlink(missing_ok=True)
                        raise PlatformError("VIDEO_TOO_LARGE", "合并后视频超出最大允许体积", status_code=413)
                    out_f.write(buf)

    if total_bytes == 0:
        dest.unlink(missing_ok=True)
        raise PlatformError("EMPTY_VIDEO_FILE", "合并后的视频文件为空", status_code=400)

    if remove_temp_dir:
        shutil.rmtree(temp_dir, ignore_errors=True)
    rel_url = build_signed_media_url("videos", stored_name)
    ai_fetch_url = f"{settings.public_backend_origin.rstrip('/')}{rel_url}"
    size_mb = round(max(0.1, total_bytes / (1024 * 1024)), 2)
    return dest, rel_url, ai_fetch_url, size_mb
