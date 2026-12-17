"""
阿里云百炼视频语音转写适配器 (DashScope Paraformer-v2 ASR Provider)。
策略：
1. 统一使用阿里云百炼 DashScope (`ASR_PROVIDER=dashscope`)：提取轻量 16kHz 单声道 WAV 音频，上传至百炼临时空间并调用 `paraformer-v2` 异步识别，获取毫秒级句级时间戳；
2. 若视频无音轨则返回空列表；若未配置百炼 API Key、策略非 `dashscope` 或调用失败，显式报错，不做本地或静默伪造兜底。
"""
import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Any
from urllib.parse import urljoin, urlparse
import uuid
import httpx
from app.core.config import settings
from app.core.errors import AppError
from app.core.url_safety import build_pinned_request_args, resolve_safe_outbound_target

logger = logging.getLogger(__name__)
_MAX_MEDIA_REDIRECTS = 3


@dataclass
class AsrResult:
    segments: list[dict[str, Any]]
    provider_used: str
    duration_sec: int | None = None
    degraded: bool = False


class CascadingAsrClient:
    def __init__(self) -> None:
        self._media_transport: httpx.AsyncBaseTransport | None = None
        self._dashscope_transport: httpx.AsyncBaseTransport | None = None

    def set_media_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        """供进程内集成测试注入媒体下载 Transport。"""
        self._media_transport = transport

    def set_dashscope_transport(self, transport: httpx.AsyncBaseTransport | None) -> None:
        """供单元测试注入阿里云百炼 DashScope API Mock Transport。"""
        self._dashscope_transport = transport

    def cleanup_stale_tmp_media(self, max_age_hours: int = 24) -> int:
        """启动时清理崩溃残留的临时音视频文件，避免长期占用容器磁盘。"""
        tmp_dir = Path(settings.data_dir) / "tmp_media"
        if not tmp_dir.is_dir():
            return 0
        cutoff = time.time() - max(1, max_age_hours) * 3600
        removed = 0
        for f in tmp_dir.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed

    async def transcribe_from_url(self, media_url: str) -> AsrResult:
        if not media_url:
            return AsrResult(segments=[], provider_used="none", degraded=False)

        tmp_dir = Path(settings.data_dir) / "tmp_media"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(urlparse(media_url).path).suffix or ".mp4"
        local_media = tmp_dir / f"asr_in_{uuid.uuid4().hex[:10]}{suffix}"
        extracted_wav = tmp_dir / f"asr_16k_{uuid.uuid4().hex[:10]}.wav"

        try:
            try:
                await self._download_media(media_url, local_media)
            except AppError:
                raise
            except Exception as exc:
                raise RuntimeError(f"无法从对象存储拉取视频媒体流 ({media_url}): {exc}") from exc

            has_audio, probed_duration = await asyncio.to_thread(
                self._extract_16k_mono_wav, local_media, extracted_wav
            )
            if not has_audio:
                logger.info("Media %s has no audio track; skipping ASR.", media_url)
                return AsrResult(
                    segments=[],
                    provider_used="silent_video",
                    duration_sec=probed_duration,
                    degraded=False,
                )

            mode = settings.asr_provider.lower().strip() or "dashscope"
            if mode != "dashscope":
                raise AppError(
                    "UNSUPPORTED_ASR_PROVIDER",
                    f"不支持的语音识别策略 '{mode}'，当前仅支持阿里云百炼 (dashscope)。",
                    status_code=400,
                )
            dashscope_key = self._resolve_dashscope_api_key()
            if not dashscope_key:
                raise AppError(
                    "AI_API_NOT_CONFIGURED",
                    "未配置阿里云百炼 (DashScope) API Key：请在管理后台「模型与安全设置」或 .env 中填写百炼 API Key。",
                    status_code=400,
                )

            # 阿里云百炼 DashScope Paraformer-v2 语音识别（带毫秒级句级时间戳）
            try:
                segs = await self._transcribe_via_dashscope(extracted_wav, probed_duration or 300)
                asr_model_used = self._resolve_dashscope_asr_model()
                return AsrResult(
                    segments=segs,
                    provider_used=f"dashscope_{asr_model_used}",
                    duration_sec=probed_duration,
                    degraded=False,
                )
            except Exception as exc:
                raise AppError(
                    "ASR_PROVIDER_CALL_FAILED",
                    f"调用阿里云百炼语音识别接口失败：{exc}",
                    status_code=502,
                ) from exc
        except AppError:
            raise
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"视频语音识别失败: {exc}") from exc
        finally:
            for f in (local_media, extracted_wav):
                try:
                    if f.exists():
                        f.unlink()
                except OSError:
                    pass

    async def _download_media(self, media_url: str, dest: Path) -> None:
        skip_dns = self._media_transport is not None
        current_url, pinned_ip = resolve_safe_outbound_target(
            media_url,
            allow_trusted_internal=True,
            skip_dns=skip_dns,
        )
        max_bytes = max(1, int(getattr(settings, "max_media_download_mb", 512))) * 1024 * 1024

        async with httpx.AsyncClient(
            timeout=120.0,
            transport=self._media_transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for _hop in range(_MAX_MEDIA_REDIRECTS + 1):
                req_url, host_headers, sni_ext = build_pinned_request_args(current_url, pinned_ip)
                async with client.stream(
                    "GET",
                    req_url,
                    headers=host_headers or None,
                    extensions=sni_ext or None,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            resp.raise_for_status()
                        next_url = urljoin(current_url, location)
                        current_url, pinned_ip = resolve_safe_outbound_target(
                            next_url,
                            allow_trusted_internal=True,
                            skip_dns=skip_dns,
                        )
                        continue
                    resp.raise_for_status()
                    content_len = resp.headers.get("content-length")
                    if content_len:
                        try:
                            if int(content_len) > max_bytes:
                                raise AppError(
                                    "MEDIA_TOO_LARGE",
                                    f"视频媒体文件超过允许下载上限 ({settings.max_media_download_mb} MB)",
                                    status_code=400,
                                )
                        except ValueError:
                            pass

                    downloaded = 0
                    with dest.open("wb") as out:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            downloaded += len(chunk)
                            if downloaded > max_bytes:
                                raise AppError(
                                    "MEDIA_TOO_LARGE",
                                    f"视频媒体流超过允许下载上限 ({settings.max_media_download_mb} MB)",
                                    status_code=400,
                                )
                            await asyncio.to_thread(out.write, chunk)
                    return

            raise AppError("UNSAFE_OUTBOUND_URL", "视频媒体流重定向次数过多", status_code=400)

    @staticmethod
    def _extract_16k_mono_wav(input_path: Path, output_wav: Path) -> tuple[bool, int | None]:
        """
        使用 PyAV（内置编译好的 FFmpeg 库，无需系统安装 ffmpeg.exe）
        探测视频真实时长并将音轨重采样为 16kHz 单声道 WAV，降低云端语音识别上传体积。
        """
        import av

        with av.open(str(input_path)) as in_container:
            duration_sec = int(in_container.duration / av.time_base) if in_container.duration else None
            audio_streams = [s for s in in_container.streams if s.type == "audio"]
            if not audio_streams:
                return False, duration_sec

            in_stream = audio_streams[0]
            with av.open(str(output_wav), mode="w", format="wav") as out_container:
                out_stream = out_container.add_stream("pcm_s16le", rate=16000, layout="mono")
                resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                for frame in in_container.decode(in_stream):
                    frame.pts = None
                    for out_frame in resampler.resample(frame):
                        for packet in out_stream.encode(out_frame):
                            out_container.mux(packet)
                for out_frame in resampler.resample(None):
                    for packet in out_stream.encode(out_frame):
                        out_container.mux(packet)
                for packet in out_stream.encode(None):
                    out_container.mux(packet)

            return True, duration_sec

    @staticmethod
    def _resolve_dashscope_asr_model() -> str:
        raw = (settings.openai_asr_model or "").strip()
        if not raw or raw == "whisper-1":
            return "paraformer-v2"
        return raw

    @staticmethod
    def _resolve_dashscope_oss_url(upload_host: str, object_key: str) -> str:
        clean_key = object_key.lstrip("/")
        host = urlparse(upload_host).hostname or ""
        bucket = (host.split(".oss-", 1)[0] if ".oss-" in host else "") or "dashscope-instant"
        # 百炼 getPolicy 返回的 upload_dir 通常已包含 `dashscope-instant/...` 前缀，避免重复拼接桶名
        if clean_key.startswith(f"{bucket}/") or clean_key.startswith("dashscope-instant/"):
            return f"oss://{clean_key}"
        return f"oss://{bucket}/{clean_key}"

    @staticmethod
    def _resolve_dashscope_api_key() -> str:
        explicit = (settings.dashscope_api_key or "").strip()
        if explicit:
            return explicit
        # 管理后台在阿里云百炼模式下将统一网关密钥写入 openai_api_key；仅当网关指向百炼或未自定义第三方地址时允许复用，避免误把 OpenAI/DeepSeek 密钥发往百炼。
        base_url = (settings.openai_base_url or "").strip().lower()
        if not base_url or "dashscope" in base_url:
            return (settings.openai_api_key or "").strip()
        return ""

    @staticmethod
    def _raise_for_dashscope_status(resp: httpx.Response, step: str) -> None:
        if resp.status_code >= 400:
            raise RuntimeError(f"{step}失败 (HTTP {resp.status_code}): {resp.text[:300]}")

    async def _transcribe_via_dashscope(self, wav_path: Path, duration_sec: int) -> list[dict[str, Any]]:
        api_key = self._resolve_dashscope_api_key()
        api_base = (settings.dashscope_api_base or "https://dashscope.aliyuncs.com").strip().rstrip("/")
        if api_base.endswith("/api/v1"):
            api_base = api_base[:-7]
        asr_model = self._resolve_dashscope_asr_model()
        if wav_path.stat().st_size > 950 * 1024 * 1024:
            raise ValueError("Extracted WAV exceeds DashScope 1GB temporary upload limit")

        auth_headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=300.0, transport=self._dashscope_transport, trust_env=False) as client:
            # 1. 获取临时 OSS 上传凭证
            policy_resp = await client.get(
                f"{api_base}/api/v1/uploads",
                headers=auth_headers,
                params={"action": "getPolicy", "model": asr_model},
            )
            self._raise_for_dashscope_status(policy_resp, "获取百炼临时上传凭证")
            policy_body = policy_resp.json() or {}
            policy_data = policy_body.get("data") or {}
            upload_host = str(policy_data.get("upload_host") or "").strip()
            if not upload_host:
                raise RuntimeError(f"百炼 getPolicy 响应缺少 upload_host: {policy_body}")
            raw_dir = policy_data.get("upload_dir")
            if raw_dir is None:
                raw_dir = policy_data.get("file_dir")
            if raw_dir is None:
                raise RuntimeError(f"百炼 getPolicy 响应缺少 upload_dir: {policy_data}")
            upload_dir = str(raw_dir).strip("/")
            object_key = f"{upload_dir}/{wav_path.name}" if upload_dir else wav_path.name

            # 2. 直传 16kHz 单声道 WAV 至百炼临时 OSS
            form_data: dict[str, str] = {
                "OSSAccessKeyId": str(policy_data["oss_access_key_id"]),
                "policy": str(policy_data["policy"]),
                "Signature": str(policy_data["signature"]),
                "key": object_key,
                "success_action_status": "200",
            }
            if policy_data.get("x_oss_object_acl"):
                form_data["x-oss-object-acl"] = str(policy_data["x_oss_object_acl"])
            if policy_data.get("x_oss_forbid_overwrite") is not None:
                forbid_val = policy_data["x_oss_forbid_overwrite"]
                form_data["x-oss-forbid-overwrite"] = (
                    str(forbid_val).lower() if isinstance(forbid_val, bool) else str(forbid_val)
                )
            if policy_data.get("callback"):
                form_data["callback"] = str(policy_data["callback"])

            with wav_path.open("rb") as audio_file:
                upload_resp = await client.post(
                    upload_host,
                    data=form_data,
                    files={"file": (wav_path.name, audio_file, "audio/wav")},
                )
            if upload_resp.status_code not in (200, 204):
                self._raise_for_dashscope_status(upload_resp, "上传音频至百炼临时 OSS")

            oss_url = self._resolve_dashscope_oss_url(upload_host, object_key)

            # 3. 提交 Paraformer-v2 异步识别任务
            submit_resp = await client.post(
                f"{api_base}/api/v1/services/audio/asr/transcription",
                headers={
                    **auth_headers,
                    "X-DashScope-Async": "enable",
                    "X-DashScope-OssResourceResolve": "enable",
                },
                json={
                    "model": asr_model,
                    "input": {"file_urls": [oss_url]},
                    "parameters": {
                        "channel_id": [0],
                        "language_hints": ["zh", "en"],
                    },
                },
            )
            self._raise_for_dashscope_status(submit_resp, "提交百炼语音识别任务")
            task_id = str(((submit_resp.json() or {}).get("output") or {}).get("task_id") or "").strip()
            if not task_id:
                raise RuntimeError(f"DashScope did not return task_id: {submit_resp.text[:300]}")

            # 4. 轮询异步任务直至完成并拉取带句子时间戳的 JSON 结果
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(30.0, float(settings.dashscope_asr_timeout_seconds))
            poll_interval = 0.8
            transcription_url = ""
            poll_errors = 0
            while loop.time() < deadline:
                try:
                    task_resp = await client.get(
                        f"{api_base}/api/v1/tasks/{task_id}",
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                    if task_resp.status_code in (429, 500, 502, 503, 504):
                        raise httpx.HTTPStatusError(
                            f"Transient poll status {task_resp.status_code}",
                            request=task_resp.request,
                            response=task_resp,
                        )
                    task_resp.raise_for_status()
                    poll_errors = 0
                except (httpx.HTTPError, asyncio.TimeoutError) as poll_exc:
                    poll_errors += 1
                    if poll_errors >= 3:
                        raise
                    logger.warning("DashScope ASR poll transient error (%d/3): %s", poll_errors, poll_exc)
                    await asyncio.sleep(poll_interval)
                    poll_interval = min(3.0, poll_interval + 0.5)
                    continue
                output = (task_resp.json() or {}).get("output") or {}
                task_status = str(output.get("task_status") or "").upper()
                if task_status == "SUCCEEDED":
                    for item in output.get("results") or []:
                        if str(item.get("subtask_status") or "SUCCEEDED").upper() == "SUCCEEDED" and item.get("transcription_url"):
                            transcription_url = str(item["transcription_url"])
                            break
                    if not transcription_url:
                        raise RuntimeError(f"DashScope ASR succeeded without transcription_url: {output}")
                    break
                if task_status in ("FAILED", "CANCELED", "UNKNOWN"):
                    raise RuntimeError(f"DashScope ASR task {task_status}: {output}")
                await asyncio.sleep(poll_interval)
                poll_interval = min(2.0, poll_interval + 0.3)

            if not transcription_url:
                raise TimeoutError(f"DashScope ASR task {task_id} timed out after {settings.dashscope_asr_timeout_seconds}s")

            result_resp = await client.get(transcription_url)
            result_resp.raise_for_status()
            payload = result_resp.json() or {}

        segments: list[dict[str, Any]] = []
        for transcript in payload.get("transcripts") or []:
            sentences = transcript.get("sentences") or []
            if sentences:
                for sent in sentences:
                    txt = str(sent.get("text") or "").strip()
                    if not txt:
                        continue
                    begin_ms = int(sent.get("begin_time") or 0)
                    end_ms = int(sent.get("end_time") or begin_ms + 1000)
                    start_sec = max(0, begin_ms // 1000)
                    end_sec = max(start_sec + 1, int(round(end_ms / 1000.0)))
                    segments.append({"start_sec": start_sec, "end_sec": end_sec, "text": txt})
            elif transcript.get("text"):
                txt = str(transcript["text"]).strip()
                if txt:
                    segments.append({"start_sec": 0, "end_sec": max(1, duration_sec), "text": txt})
        return segments


asr_client = CascadingAsrClient()
