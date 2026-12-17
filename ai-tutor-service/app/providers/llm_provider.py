"""
基于开源统一网关库 `litellm` 的大模型调用适配层：
- `openai`（兼容 OpenAI / 阿里云百炼 DashScope / DeepSeek / 通义千问 / vLLM）统一走 `litellm.acompletion`，
  自动获得重试、真实 Token 统计、多模型路由与原生流式 (`stream_text`) 能力；
- 未配置 API Key 或上游异常时显式抛出 `AppError`，不做本地静默兜底。
"""
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
import logging
import re
from typing import Any
from app.core.config import settings
from app.core.errors import AppError

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


def _extract_json_payload(raw_text: str) -> Any:
    """容错抽取大模型返回的结构化 JSON，兼容说明文字、思考标签及 Markdown 代码围栏。"""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("empty response")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    for match in _CODE_FENCE_RE.finditer(text):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch in "{[":
            try:
                parsed, _ = decoder.raw_decode(text, idx)
                return parsed
            except json.JSONDecodeError:
                continue
    raise json.JSONDecodeError("No valid JSON object or array found", text, 0)


@dataclass
class LlmCallResult:
    content: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    degraded: bool = False


class LlmProviderClient:
    def _resolve_litellm_params(self, *, timeout_seconds: float | None = None) -> tuple[str, dict[str, Any]] | None:
        effective_timeout = float(timeout_seconds if timeout_seconds is not None else settings.llm_timeout_seconds)
        provider = settings.ai_provider.lower().strip()
        api_key = (settings.openai_api_key or "").strip() or (settings.dashscope_api_key or "").strip()
        if provider == "openai" and api_key:
            model = settings.openai_model.strip() or "qwen-plus"
            if model.startswith("openai/"):
                model = model[len("openai/"):]
            kwargs: dict[str, Any] = {
                "api_key": api_key,
                "custom_llm_provider": "openai",
                "timeout": effective_timeout,
            }
            if settings.openai_base_url:
                kwargs["api_base"] = settings.openai_base_url.rstrip("/")
            return ("openai", {"model": model, **kwargs})
        return None

    def is_api_configured(self) -> bool:
        return self._resolve_litellm_params() is not None

    def ensure_api_configured(self) -> None:
        if not self.is_api_configured():
            raise AppError(
                "AI_API_NOT_CONFIGURED",
                "未配置大模型 API Key：请在管理后台「模型与安全设置 -> 模型推理通道、网关与密钥」或 .env 中填写 API Key。",
                status_code=400,
            )

    async def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        history_messages: list[dict[str, str]] | None = None,
        temperature: float = 0.3,
        timeout_seconds: float | None = None,
        num_retries: int | None = None,
    ) -> LlmCallResult:
        history_chars = sum(len(m.get("content", "")) for m in (history_messages or []))
        est_prompt_tokens = max(12, (len(system_prompt) + len(user_prompt) + history_chars) // 2)
        self.ensure_api_configured()
        resolved = self._resolve_litellm_params(timeout_seconds=timeout_seconds)
        assert resolved is not None
        provider_name, call_kwargs = resolved
        retries = (0 if call_kwargs["timeout"] >= 90.0 else 1) if num_retries is None else num_retries
        messages = [
            {"role": "system", "content": system_prompt},
            *(history_messages or []),
            {"role": "user", "content": user_prompt},
        ]
        try:
            import litellm

            resp = await litellm.acompletion(
                messages=messages,
                temperature=temperature,
                num_retries=retries,
                **call_kwargs,
            )
            if not getattr(resp, "choices", None):
                raise AppError(
                    "AI_PROVIDER_EMPTY_RESPONSE",
                    f"大模型 API ({provider_name}) 未返回候选结果，请检查模型或安全过滤策略。",
                    status_code=502,
                )
            text = (getattr(resp.choices[0].message, "content", None) or "").strip()
            if not text:
                raise AppError(
                    "AI_PROVIDER_EMPTY_RESPONSE",
                    f"大模型 API ({provider_name}) 返回空内容，请检查模型名称与接口配置。",
                    status_code=502,
                )
            usage = getattr(resp, "usage", None)
            p_toks = getattr(usage, "prompt_tokens", None) or est_prompt_tokens
            c_toks = getattr(usage, "completion_tokens", None) or max(10, len(text) // 2)
            return LlmCallResult(
                content=text,
                provider=provider_name,
                model=call_kwargs["model"],
                prompt_tokens=int(p_toks),
                completion_tokens=int(c_toks),
                degraded=False,
            )
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                "AI_PROVIDER_CALL_FAILED",
                f"调用大模型 API ({provider_name}) 失败：{exc}",
                status_code=502,
            ) from exc

    async def stream_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        history_messages: list[dict[str, str]] | None = None,
        temperature: float = 0.3,
        state_out: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """流式生成文本切片（供 SSE 实时打字机问答使用）。"""
        self.ensure_api_configured()
        resolved = self._resolve_litellm_params()
        assert resolved is not None
        provider_name, call_kwargs = resolved
        if state_out is not None:
            state_out.update({"provider": f"{provider_name}-stream", "degraded": False})
        emitted = False
        messages = [
            {"role": "system", "content": system_prompt},
            *(history_messages or []),
            {"role": "user", "content": user_prompt},
        ]
        try:
            import litellm

            stream = await litellm.acompletion(
                messages=messages,
                temperature=temperature,
                stream=True,
                **call_kwargs,
            )
            thinking_emitted = False
            async for chunk in stream:
                delta_obj = chunk.choices[0].delta if getattr(chunk, "choices", None) else None
                if delta_obj is None:
                    continue
                delta = getattr(delta_obj, "content", None)
                if delta:
                    if state_out is not None:
                        state_out["phase"] = "answering"
                    emitted = True
                    yield delta
                    continue
                reasoning_delta = getattr(delta_obj, "reasoning_content", None)
                if reasoning_delta and not thinking_emitted:
                    thinking_emitted = True
                    if state_out is not None:
                        state_out["phase"] = "thinking"
                    yield ""
            if not emitted:
                raise AppError(
                    "AI_PROVIDER_EMPTY_RESPONSE",
                    f"大模型流式 API ({provider_name}) 未返回有效文本。",
                    status_code=502,
                )
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                "AI_PROVIDER_CALL_FAILED",
                f"调用大模型流式 API ({provider_name}) 失败：{exc}",
                status_code=502,
            ) from exc

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_seconds: float | None = None,
    ) -> tuple[Any, LlmCallResult]:
        # 结构化 JSON 批量生成（智能命题/视频章节切分）耗时较长，上限设为 5 分钟 (300s) 并避免超时后重复卡顿
        effective_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else max(300.0, float(settings.llm_timeout_seconds))
        )
        res = await self.complete_text(
            system_prompt,
            user_prompt,
            timeout_seconds=effective_timeout,
            num_retries=0,
        )
        try:
            return _extract_json_payload(res.content), res
        except Exception as exc:
            raise AppError(
                "AI_PROVIDER_INVALID_JSON",
                f"大模型返回内容未能解析为结构化 JSON：{exc}",
                status_code=502,
            ) from exc

    def ensure_ocr_configured(self) -> tuple[str, str]:
        api_key = (settings.openai_api_key or "").strip() or (settings.dashscope_api_key or "").strip()
        ocr_model = (settings.openai_ocr_model or "qwen-vl-ocr").strip()
        if not api_key or not ocr_model:
            raise AppError(
                "AI_API_NOT_CONFIGURED",
                "未配置视觉 OCR 模型 API Key：请在管理后台「模型与安全设置 -> 模型推理通道、网关与密钥」或 .env 中填写 API Key。",
                status_code=400,
            )
        return api_key, ocr_model

    async def extract_ocr_markdown(
        self,
        image_data_url: str,
        *,
        prompt: str = "请准确提取图片中的全部文字、标题层级、表格与数学公式，以简洁清晰的 Markdown 输出（公式使用 LaTeX 语法），不要添加额外解释。",
    ) -> LlmCallResult:
        """调用阿里云百炼视觉 OCR 模型（默认 qwen-vl-ocr，输入约 ¥0.3/百万Token）提取扫描页内容。"""
        api_key, ocr_model = self.ensure_ocr_configured()

        if ocr_model.startswith("openai/"):
            ocr_model = ocr_model[len("openai/"):]
        kwargs: dict[str, Any] = {
            "model": ocr_model,
            "api_key": api_key,
            "custom_llm_provider": "openai",
            "timeout": max(30.0, settings.llm_timeout_seconds),
        }
        if settings.openai_base_url:
            kwargs["api_base"] = settings.openai_base_url.rstrip("/")

        try:
            import litellm

            resp = await litellm.acompletion(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": image_data_url}},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
                temperature=0.0,
                num_retries=1,
                **kwargs,
            )
            if not getattr(resp, "choices", None):
                raise AppError(
                    "AI_PROVIDER_CALL_FAILED",
                    f"视觉 OCR 模型 ({ocr_model}) 返回空响应 (choices 为空)",
                    status_code=502,
                )
            text = (getattr(resp.choices[0].message, "content", None) or "").strip()
            usage = getattr(resp, "usage", None)
            p_toks = getattr(usage, "prompt_tokens", None) or 600
            c_toks = getattr(usage, "completion_tokens", None) or max(10, len(text) // 2)
            return LlmCallResult(
                content=text,
                provider="openai",
                model=ocr_model,
                prompt_tokens=int(p_toks),
                completion_tokens=int(c_toks),
                degraded=not bool(text),
            )
        except AppError:
            raise
        except Exception as exc:
            logger.warning("Cloud OCR model '%s' failed: %s", ocr_model, exc)
            raise AppError(
                "AI_PROVIDER_CALL_FAILED",
                f"调用视觉 OCR 模型 ({ocr_model}) 失败：{exc}",
                status_code=502,
            ) from exc


llm_client = LlmProviderClient()
