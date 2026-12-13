"""
多源级联视频语音转写适配器 (Cascading ASR Provider: 阿里云百炼 Paraformer-v2 + OpenAI 兼容 + Local Faster-Whisper)。
优先级策略：
1. `ASR_PROVIDER=dashscope`（默认，或 `auto` 且配置了 DashScope/阿里云百炼 Key）：上传轻量 16kHz 单声道音频至百炼临时空间并调用 `paraformer-v2` 异步识别，获取毫秒级句级时间戳；
2. `ASR_PROVIDER=openai`（或 `auto` 且配置了非百炼 OpenAI 兼容 Key）：调用 `/audio/transcriptions` (`verbose_json` 秒级时间戳)；
3. `ASR_PROVIDER=local_whisper`（或未配置外部 API 时回退）：启用本地离线 `faster-whisper` 模型（内置 PyAV 解码器，无需系统安装 ffmpeg.exe，自带 VAD 静音过滤）；
4. 若视频无音轨或解码异常，优雅降级返回空列表交由上游章节合成器兜底，绝不崩溃。
"""
import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlparse
import uuid
import wave
import httpx
import numpy as np
from app.core.config import settings
from app.core.errors import AppError
from app.core.url_safety import build_pinned_request_args, resolve_safe_outbound_target

logger = logging.getLogger(__name__)
_DLL_REG_LOCK = threading.Lock()
_DLL_DIR_HANDLES: list[Any] = []
_REGISTERED_DLL_DIRS: set[str] = set()
_MAX_MEDIA_REDIRECTS = 3


@dataclass
class AsrResult:
    segments: list[dict[str, Any]]
    provider_used: str
    duration_sec: int | None = None
    degraded: bool = False


class CascadingAsrClient:
    def __init__(self) -> None:
        self._whisper_lock = threading.Lock()
        self._whisper_model: Any = None
        self._whisper_model_key: tuple[str, str, str] | None = None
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
        suffix = Path(media_url.split("?")[0]).suffix or ".mp4"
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

            mode = settings.asr_provider.lower().strip()
            if mode == "gemini":
                mode = "dashscope"
            dashscope_key = (settings.dashscope_api_key or settings.openai_api_key).strip()
            is_dashscope_base = "dashscope" in (settings.openai_base_url or "").lower() or "aliyuncs.com" in (settings.openai_base_url or "").lower()

            if mode == "dashscope" and not dashscope_key and not settings.allow_local_fallback:
                raise AppError(
                    "AI_API_NOT_CONFIGURED",
                    "语音识别通道已设为阿里云百炼 (DashScope)，但未配置 API Key。",
                    status_code=400,
                )
            if mode == "openai" and not settings.openai_api_key.strip() and not settings.allow_local_fallback:
                raise AppError(
                    "AI_API_NOT_CONFIGURED",
                    "语音识别通道已设为 OpenAI，但未配置 OPENAI_API_KEY。",
                    status_code=400,
                )

            # 方案 B-0：阿里云百炼 DashScope Paraformer-v2 语音识别（带毫秒级句级时间戳）
            use_dashscope = (
                mode == "dashscope"
                or (
                    mode == "auto"
                    and settings.ai_provider.lower() == "openai"
                    and (bool(settings.dashscope_api_key.strip()) or is_dashscope_base)
                )
            ) and bool(dashscope_key)
            if use_dashscope:
                try:
                    segs = await self._transcribe_via_dashscope(extracted_wav, probed_duration or 300)
                    asr_model_used = self._resolve_dashscope_asr_model()
                    if segs:
                        return AsrResult(
                            segments=segs,
                            provider_used=f"dashscope_{asr_model_used}",
                            duration_sec=probed_duration,
                        )
                    if mode == "dashscope" and not settings.allow_local_fallback:
                        return AsrResult(
                            segments=[],
                            provider_used=f"dashscope_{asr_model_used}",
                            duration_sec=probed_duration,
                            degraded=False,
                        )
                except Exception as exc:
                    if mode == "dashscope" and not settings.allow_local_fallback:
                        raise AppError(
                            "ASR_PROVIDER_CALL_FAILED",
                            f"调用阿里云百炼语音识别接口失败：{exc}",
                            status_code=502,
                        ) from exc
                    logger.warning("DashScope ASR failed, falling back to local faster-whisper: %s", exc)

            # 方案 B-1：OpenAI 兼容云端 Whisper API
            use_openai = (
                mode == "openai"
                or (mode == "auto" and settings.ai_provider.lower() == "openai" and not is_dashscope_base)
            ) and bool(settings.openai_api_key.strip())
            if use_openai:
                try:
                    segs = await self._transcribe_via_openai(extracted_wav)
                    if segs:
                        return AsrResult(segments=segs, provider_used="openai_whisper_api", duration_sec=probed_duration)
                    if mode == "openai" and not settings.allow_local_fallback:
                        return AsrResult(
                            segments=[],
                            provider_used="openai_whisper_api",
                            duration_sec=probed_duration,
                            degraded=False,
                        )
                except Exception as exc:
                    if mode == "openai" and not settings.allow_local_fallback:
                        raise AppError(
                            "ASR_PROVIDER_CALL_FAILED",
                            f"调用 OpenAI 语音识别接口失败：{exc}",
                            status_code=502,
                        ) from exc
                    logger.warning("OpenAI ASR failed, falling back to local faster-whisper: %s", exc)

            # 方案 A：本地离线 Faster-Whisper 语音识别（默认无 API Key 时自动启用）
            segs = await asyncio.to_thread(self._transcribe_via_local_whisper, extracted_wav)
            return AsrResult(
                segments=segs,
                provider_used=f"local_faster_whisper({settings.whisper_model_size})",
                duration_sec=probed_duration,
                degraded=False,
            )
        except AppError:
            raise
        except RuntimeError:
            raise
        except Exception as exc:
            if not settings.allow_local_fallback:
                raise RuntimeError(f"视频语音识别失败: {exc}") from exc
            logger.warning("ASR pipeline degraded for %s: %s", media_url, exc)
            return AsrResult(segments=[], provider_used="asr_fallback", degraded=True)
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
        使用 PyAV（随 faster-whisper 内置编译好的 FFmpeg 库，无需系统安装 ffmpeg.exe）
        探测视频真实时长并将音轨重采样为 16kHz 单声道 WAV，兼顾云端上传体积与本地 Whisper 推理速度。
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

    async def _transcribe_via_openai(self, wav_path: Path) -> list[dict[str, Any]]:
        url = f"{settings.openai_base_url.rstrip('/')}/audio/transcriptions"
        async with httpx.AsyncClient(timeout=180.0) as client:
            with wav_path.open("rb") as audio_file:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                    data={"model": settings.openai_asr_model, "response_format": "verbose_json"},
                    files={"file": ("audio.wav", audio_file, "audio/wav")},
                )
                resp.raise_for_status()
                payload = resp.json()

        segments = []
        for seg in payload.get("segments") or []:
            text = str(seg.get("text", "")).strip()
            if text:
                segments.append({
                    "start_sec": max(0, int(float(seg.get("start", 0)))),
                    "end_sec": max(1, int(float(seg.get("end", 1)))),
                    "text": text,
                })
        if not segments and payload.get("text"):
            segments.append({"start_sec": 0, "end_sec": 60, "text": str(payload["text"]).strip()})
        return segments

    @staticmethod
    def _resolve_dashscope_asr_model() -> str:
        raw = (settings.openai_asr_model or "").strip()
        if not raw or raw == "whisper-1":
            return "paraformer-v2"
        return raw

    @staticmethod
    def _resolve_dashscope_oss_url(upload_host: str, object_key: str) -> str:
        host = urlparse(upload_host).hostname or ""
        bucket = host.split(".oss-", 1)[0] if ".oss-" in host else "dashscope-instant"
        return f"oss://{bucket or 'dashscope-instant'}/{object_key.lstrip('/')}"

    async def _transcribe_via_dashscope(self, wav_path: Path, duration_sec: int) -> list[dict[str, Any]]:
        api_key = (settings.dashscope_api_key or settings.openai_api_key).strip()
        api_base = (settings.dashscope_api_base or "https://dashscope.aliyuncs.com").strip().rstrip("/")
        asr_model = self._resolve_dashscope_asr_model()
        if wav_path.stat().st_size > 950 * 1024 * 1024:
            raise ValueError("Extracted WAV exceeds DashScope 1GB temporary upload limit")

        auth_headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=300.0, transport=self._dashscope_transport) as client:
            # 1. 获取临时 OSS 上传凭证
            policy_resp = await client.get(
                f"{api_base}/api/v1/uploads",
                headers=auth_headers,
                params={"action": "getPolicy", "model": asr_model},
            )
            policy_resp.raise_for_status()
            policy_data = (policy_resp.json() or {}).get("data") or {}
            upload_host = str(policy_data["upload_host"])
            file_dir = str(policy_data["file_dir"]).strip("/")
            object_key = f"{file_dir}/{wav_path.name}" if file_dir else wav_path.name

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
            if policy_data.get("callback"):
                form_data["callback"] = str(policy_data["callback"])

            with wav_path.open("rb") as audio_file:
                upload_resp = await client.post(
                    upload_host,
                    data=form_data,
                    files={"file": (wav_path.name, audio_file, "audio/wav")},
                )
            if upload_resp.status_code not in (200, 204):
                upload_resp.raise_for_status()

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
            submit_resp.raise_for_status()
            task_id = str(((submit_resp.json() or {}).get("output") or {}).get("task_id") or "").strip()
            if not task_id:
                raise RuntimeError(f"DashScope did not return task_id: {submit_resp.text[:300]}")

            # 4. 轮询异步任务直至完成并拉取带句子时间戳的 JSON 结果
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(30.0, float(settings.dashscope_asr_timeout_seconds))
            poll_interval = 0.8
            transcription_url = ""
            while loop.time() < deadline:
                task_resp = await client.get(
                    f"{api_base}/api/v1/tasks/{task_id}",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                task_resp.raise_for_status()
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

    @staticmethod
    def _register_nvidia_pip_dll_dirs() -> None:
        """若在虚拟环境中通过 pip 安装了 nvidia-cublas-cu12 / nvidia-cudnn-cu12，自动注册其 DLL 目录。"""
        if os.name != "nt":
            return
        import site

        with _DLL_REG_LOCK:
            candidate_roots = [Path(p) for p in site.getsitepackages()]
            for root in candidate_roots:
                nvidia_dir = root / "nvidia"
                if not nvidia_dir.is_dir():
                    continue
                for bin_dir in nvidia_dir.glob("*/bin"):
                    if bin_dir.is_dir():
                        bin_str = str(bin_dir)
                        if bin_str not in _REGISTERED_DLL_DIRS:
                            _REGISTERED_DLL_DIRS.add(bin_str)
                            try:
                                _DLL_DIR_HANDLES.append(os.add_dll_directory(bin_str))
                            except OSError:
                                pass
                        cur_path = os.environ.get("PATH", "")
                        if bin_str not in cur_path:
                            os.environ["PATH"] = f"{bin_str};{cur_path}"

    @staticmethod
    def _resolve_whisper_device_and_compute() -> tuple[str, str]:
        req_dev = (settings.whisper_device or "auto").strip().lower()
        req_compute = (settings.whisper_compute_type or "int8").strip().lower()
        if req_dev == "cpu":
            return "cpu", req_compute if req_compute in ("int8", "float32") else "int8"
        try:
            import ctypes
            import ctranslate2

            CascadingAsrClient._register_nvidia_pip_dll_dirs()
            if ctranslate2.get_cuda_device_count() > 0:
                if sys.platform == "win32":
                    ctypes.WinDLL("cublas64_12.dll")
                    ctypes.WinDLL("cudnn_ops64_9.dll")
                else:
                    ctypes.CDLL("libcublas.so.12")
                return "cuda", "float16" if req_dev == "auto" else req_compute
        except Exception:
            if req_dev == "cuda":
                logger.warning("Requested CUDA for Whisper, but CUDA/cuDNN runtime libraries are missing; falling back to CPU int8.")
        return "cpu", "int8"

    def _get_or_load_whisper_model(self, model_size: str, device: str, compute_type: str) -> Any:
        from faster_whisper import WhisperModel

        key = (model_size, device, compute_type)
        with self._whisper_lock:
            if self._whisper_model is not None and self._whisper_model_key == key:
                return self._whisper_model

            model_cache = Path(settings.data_dir) / "whisper_models"
            model_cache.mkdir(parents=True, exist_ok=True)
            logger.info("Loading local Faster-Whisper model '%s' on %s (%s)...", model_size, device, compute_type)
            try:
                self._whisper_model = WhisperModel(
                    model_size,
                    device=device,
                    compute_type=compute_type,
                    download_root=str(model_cache),
                )
                self._whisper_model_key = key
            except Exception as exc:
                if device == "cuda":
                    logger.warning("Failed to initialize Whisper '%s' on CUDA (%s), falling back to CPU int8.", model_size, exc)
                    self._whisper_model = WhisperModel(
                        model_size,
                        device="cpu",
                        compute_type="int8",
                        download_root=str(model_cache),
                    )
                    self._whisper_model_key = (model_size, "cpu", "int8")
                else:
                    raise
            return self._whisper_model

    def _transcribe_via_local_whisper(self, wav_path: Path) -> list[dict[str, Any]]:
        if settings.hf_endpoint:
            os.environ.setdefault("HF_ENDPOINT", settings.hf_endpoint)

        model_size = (settings.whisper_model_size or "small").strip() or "small"
        device, compute_type = self._resolve_whisper_device_and_compute()
        model = self._get_or_load_whisper_model(model_size, device, compute_type)

        with wave.open(str(wav_path), "rb") as wf:
            raw_frames = wf.readframes(wf.getnframes())
        if not raw_frames:
            return []
        audio_input = np.frombuffer(raw_frames, dtype=np.int16).astype(np.float32) / 32768.0

        raw_segments, _info = model.transcribe(
            audio_input,
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
        )
        segments: list[dict[str, Any]] = []
        for seg in raw_segments:
            txt = seg.text.strip()
            if txt:
                segments.append({
                    "start_sec": max(0, int(seg.start)),
                    "end_sec": max(int(seg.start) + 1, int(round(seg.end))),
                    "text": txt,
                })
        return segments


asr_client = CascadingAsrClient()
