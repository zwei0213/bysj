"""出站 URL SSRF 防护与 OCR 图片 URI 安全校验助手。"""
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse
from app.core.config import settings
from app.core.errors import AppError

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
    }
)

_OCR_DATA_URI_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|webp|gif|bmp|tiff);base64,([A-Za-z0-9+/=\r\n]+)$",
    re.IGNORECASE,
)

MAX_OCR_IMAGE_BASE64_BYTES = 10 * 1024 * 1024
_CGNAT_NET_V4 = ipaddress.ip_network("100.64.0.0/10")


def _is_always_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET_V4:
        return True
    return bool(ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def _is_private_or_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_reserved
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
    )


def _matches_trusted_internal_host(host: str, port: int | None, scheme: str) -> bool:
    raw_allowed = getattr(settings, "allowed_internal_hosts", "") or ""
    allowed_entries = [e.strip().lower() for e in raw_allowed.split(",") if e.strip()]
    if not allowed_entries:
        return False
    norm_host = host.lower().strip("[]").rstrip(".")
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    host_port = f"{norm_host}:{eff_port}"
    for entry in allowed_entries:
        if ":" in entry:
            if host_port == entry:
                return True
        else:
            if norm_host == entry:
                return True
    return False


def resolve_safe_outbound_target(
    url: str,
    *,
    allow_trusted_internal: bool = True,
    skip_dns: bool = False,
) -> tuple[str, str | None]:
    """
    校验出站请求 URL 安全性并返回 `(cleaned_url, pinned_ip)` 以消除 DNS Rebinding TOCTOU：
    1. 仅允许 http / https 协议；
    2. 始终拦截链路本地地址（169.254.0.0/16、fe80::/10）、共享/阿里云元数据网段（100.64.0.0/10 含 100.100.100.200）、云元数据域名与未指定地址（0.0.0.0/::）；
    3. 生产环境 (APP_ENV=production) 下默认拦截非公网/回环/私网/保留地址，除非显式命中受信任内部主机白名单。
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise AppError("UNSAFE_OUTBOUND_URL", "出站 URL 不能为空", status_code=400)

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise AppError("UNSAFE_OUTBOUND_URL", f"仅允许 http/https 协议，已拒绝: {scheme or 'unknown'}", status_code=400)

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise AppError("UNSAFE_OUTBOUND_URL", "URL 缺少有效主机名", status_code=400)

    if host in _BLOCKED_METADATA_HOSTS:
        raise AppError("UNSAFE_OUTBOUND_URL", f"禁止访问受保护的云元数据地址: {host}", status_code=400)

    try:
        port = parsed.port
    except ValueError as exc:
        raise AppError("UNSAFE_OUTBOUND_URL", "URL 端口号格式非法", status_code=400) from exc

    is_prod = settings.app_env == "production"
    trusted_internal = allow_trusted_internal and _matches_trusted_internal_host(host, port, scheme)

    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal_ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_always_blocked_ip(literal_ip):
            raise AppError("UNSAFE_OUTBOUND_URL", f"禁止访问链路本地或保留元数据 IP: {host}", status_code=400)
        if is_prod and not trusted_internal and _is_private_or_loopback_ip(literal_ip):
            raise AppError("UNSAFE_OUTBOUND_URL", f"生产环境禁止访问未授权的内网或回环地址: {host}", status_code=400)
        return cleaned, str(literal_ip)

    if is_prod and not trusted_internal and (host == "localhost" or host.endswith(".localhost")):
        raise AppError("UNSAFE_OUTBOUND_URL", f"生产环境禁止访问未授权的本地地址: {host}", status_code=400)

    pinned_ip: str | None = None
    if not skip_dns and not trusted_internal:
        target_port = port if port is not None else (443 if scheme == "https" else 80)
        try:
            addr_infos = socket.getaddrinfo(host, target_port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            if is_prod:
                raise AppError("UNSAFE_OUTBOUND_URL", f"无法解析目标主机域名: {host}", status_code=400) from exc
            return cleaned, None
        first_v6: str | None = None
        for info in addr_infos:
            ip_str = info[4][0].split("%")[0]
            try:
                resolved_ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _is_always_blocked_ip(resolved_ip):
                raise AppError("UNSAFE_OUTBOUND_URL", f"目标域名解析到受保护的链路本地/元数据地址: {host}", status_code=400)
            if is_prod and _is_private_or_loopback_ip(resolved_ip):
                raise AppError("UNSAFE_OUTBOUND_URL", f"生产环境禁止目标域名解析到内网或回环地址: {host}", status_code=400)
            if isinstance(resolved_ip, ipaddress.IPv4Address) and pinned_ip is None:
                pinned_ip = str(resolved_ip)
            elif first_v6 is None:
                first_v6 = str(resolved_ip)
        if pinned_ip is None:
            pinned_ip = first_v6

    return cleaned, pinned_ip


def validate_outbound_url(
    url: str,
    *,
    allow_trusted_internal: bool = True,
    skip_dns: bool = False,
) -> str:
    cleaned, _ = resolve_safe_outbound_target(
        url,
        allow_trusted_internal=allow_trusted_internal,
        skip_dns=skip_dns,
    )
    return cleaned


def build_pinned_request_args(url: str, pinned_ip: str | None) -> tuple[str, dict[str, str], dict[str, Any]]:
    """将请求目标固定到已校验 IP，同时保留原始 Host 与 TLS SNI，防止 DNS Rebinding。"""
    if not pinned_ip:
        return url, {}, {}
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host or host.strip("[]") == pinned_ip:
        return url, {}, {}
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    pinned_url = parsed._replace(netloc=netloc).geturl()
    host_header = f"{host}:{parsed.port}" if parsed.port else host
    extensions = {"sni_hostname": host} if (parsed.scheme or "").lower() == "https" else {}
    return pinned_url, {"Host": host_header}, extensions


def validate_ocr_image_uri(
    uri: str,
    *,
    max_base64_bytes: int = MAX_OCR_IMAGE_BASE64_BYTES,
) -> str:
    """
    校验 OCR 图片输入：
    - 优先接受 `data:image/<fmt>;base64,...` 内联图片（并限制单张 base64 大小不超过 10MB）；
    - 若传入 http/https URL，则强制通过非内网白名单的 SSRF 校验，杜绝向视觉模型传入内网探测地址。
    """
    cleaned = (uri or "").strip()
    if not cleaned:
        raise AppError("INVALID_OCR_IMAGE", "OCR 图片内容不能为空", status_code=400)

    if cleaned.lower().startswith("data:"):
        m = _OCR_DATA_URI_RE.match(cleaned)
        if not m:
            raise AppError(
                "INVALID_OCR_IMAGE",
                "仅支持合法的 data:image/<png|jpeg|jpg|webp|gif|bmp|tiff>;base64,... 图片数据 URI",
                status_code=400,
            )
        b64_payload = m.group(2)
        if len(b64_payload) > max_base64_bytes:
            raise AppError(
                "OCR_IMAGE_TOO_LARGE",
                f"单张 OCR 图片超过最大允许大小限制 ({max_base64_bytes // (1024 * 1024)} MB base64)",
                status_code=400,
            )
        return cleaned

    parsed = urlparse(cleaned)
    if (parsed.scheme or "").lower() in ("http", "https"):
        return validate_outbound_url(cleaned, allow_trusted_internal=False)

    raise AppError(
        "INVALID_OCR_IMAGE",
        "OCR 图片必须为 data:image/<fmt>;base64,... URI 或受允许的公网 HTTP(S) 图片地址",
        status_code=400,
    )
