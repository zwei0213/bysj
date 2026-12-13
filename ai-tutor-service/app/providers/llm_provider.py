"""
基于开源统一网关库 `litellm` 的大模型调用适配层：
- 默认 `local` 模式：零外部依赖，离线可跑通全部功能与基准测试；
- `openai`（兼容 OpenAI / DeepSeek / 通义千问 / vLLM / Ollama）与 `gemini` 统一走 `litellm.acompletion`，
  自动获得重试、真实 Token 统计、多模型路由与原生流式 (`stream_text`) 能力；
- 远端异常时记录告警并优雅回退至本地确定性生成 (`degraded=True`)。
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

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


@dataclass
class LlmCallResult:
    content: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    degraded: bool = False


class LlmProviderClient:
    def _resolve_litellm_params(self) -> tuple[str, dict[str, Any]] | None:
        provider = settings.ai_provider.lower().strip()
        if provider == "openai" and settings.openai_api_key.strip():
            model = settings.openai_model.strip() or "qwen-plus"
            if model.startswith("openai/"):
                model = model[len("openai/"):]
            kwargs: dict[str, Any] = {
                "api_key": settings.openai_api_key.strip(),
                "custom_llm_provider": "openai",
                "timeout": settings.llm_timeout_seconds,
            }
            if settings.openai_base_url:
                kwargs["api_base"] = settings.openai_base_url.rstrip("/")
            return ("openai", {"model": model, **kwargs})

        if provider == "gemini" and settings.gemini_api_key.strip():
            model = settings.gemini_model.strip() or "gemini-2.5-flash"
            model_id = model if "/" in model else f"gemini/{model}"
            return (
                "gemini",
                {
                    "model": model_id,
                    "api_key": settings.gemini_api_key.strip(),
                    "timeout": settings.llm_timeout_seconds,
                },
            )
        return None

    def is_api_configured(self) -> bool:
        return self._resolve_litellm_params() is not None

    def ensure_api_configured(self) -> None:
        if not self.is_api_configured() and not settings.allow_local_fallback:
            raise AppError(
                "AI_API_NOT_CONFIGURED",
                "未配置大模型 API Key：请在管理后台「AI 质量与策略 -> 模型推理通道、接口密钥与运行策略配置」或 .env 中填写 API Key。",
                status_code=400,
            )

    async def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        fallback_text: str,
        temperature: float = 0.3,
    ) -> LlmCallResult:
        est_prompt_tokens = max(12, (len(system_prompt) + len(user_prompt)) // 2)
        self.ensure_api_configured()
        resolved = self._resolve_litellm_params()
        if not resolved:
            return LlmCallResult(
                content=fallback_text,
                provider="local",
                model="local-hybrid-v1",
                prompt_tokens=est_prompt_tokens,
                completion_tokens=max(10, len(fallback_text) // 2),
                degraded=False,
            )

        provider_name, call_kwargs = resolved
        try:
            import litellm

            resp = await litellm.acompletion(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=temperature,
                num_retries=1,
                **call_kwargs,
            )
            if not getattr(resp, "choices", None):
                if not settings.allow_local_fallback:
                    raise AppError(
                        "AI_PROVIDER_EMPTY_RESPONSE",
                        f"大模型 API ({provider_name}) 未返回候选结果，请检查模型或安全过滤策略。",
                        status_code=502,
                    )
                return LlmCallResult(
                    content=fallback_text,
                    provider="local-fallback",
                    model="local-deterministic-v1",
                    prompt_tokens=est_prompt_tokens,
                    completion_tokens=max(10, len(fallback_text) // 2),
                    degraded=True,
                )
            text = (getattr(resp.choices[0].message, "content", None) or "").strip()
            if not text and not settings.allow_local_fallback:
                raise AppError(
                    "AI_PROVIDER_EMPTY_RESPONSE",
                    f"大模型 API ({provider_name}) 返回空内容，请检查模型名称与接口配置。",
                    status_code=502,
                )
            usage = getattr(resp, "usage", None)
            p_toks = getattr(usage, "prompt_tokens", None) or est_prompt_tokens
            c_toks = getattr(usage, "completion_tokens", None) or max(10, len(text) // 2)
            return LlmCallResult(
                content=text or fallback_text,
                provider=provider_name,
                model=call_kwargs["model"],
                prompt_tokens=int(p_toks),
                completion_tokens=int(c_toks),
                degraded=not bool(text),
            )
        except AppError:
            raise
        except Exception as exc:
            if not settings.allow_local_fallback:
                raise AppError(
                    "AI_PROVIDER_CALL_FAILED",
                    f"调用大模型 API ({provider_name}) 失败：{exc}",
                    status_code=502,
                ) from exc
            logger.warning("LLM provider '%s' failed, degraded to local fallback: %s", provider_name, exc)
            return LlmCallResult(
                content=fallback_text,
                provider="local-fallback",
                model="local-deterministic-v1",
                prompt_tokens=est_prompt_tokens,
                completion_tokens=max(10, len(fallback_text) // 2),
                degraded=True,
            )

    async def stream_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        fallback_text: str,
        temperature: float = 0.3,
        state_out: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """流式生成文本切片（供 SSE 实时打字机问答使用）。"""
        self.ensure_api_configured()
        resolved = self._resolve_litellm_params()
        if not resolved:
            if state_out is not None:
                state_out.update({"provider": "local", "degraded": False})
            yield fallback_text
            return

        provider_name, call_kwargs = resolved
        if state_out is not None:
            state_out.update({"provider": f"{provider_name}-stream", "degraded": False})
        try:
            import litellm

            stream = await litellm.acompletion(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=temperature,
                stream=True,
                **call_kwargs,
            )
            emitted = False
            async for chunk in stream:
                delta = getattr(chunk.choices[0].delta, "content", None) if chunk.choices else None
                if delta:
                    emitted = True
                    yield delta
            if not emitted:
                if not settings.allow_local_fallback:
                    raise AppError(
                        "AI_PROVIDER_EMPTY_RESPONSE",
                        f"大模型流式 API ({provider_name}) 未返回有效文本。",
                        status_code=502,
                    )
                if state_out is not None:
                    state_out.update({"provider": f"{provider_name}-fallback", "degraded": True})
                yield fallback_text
        except AppError:
            raise
        except Exception as exc:
            if not settings.allow_local_fallback:
                raise AppError(
                    "AI_PROVIDER_CALL_FAILED",
                    f"调用大模型流式 API ({provider_name}) 失败：{exc}",
                    status_code=502,
                ) from exc
            logger.warning("LLM streaming '%s' failed, degraded to fallback: %s", provider_name, exc)
            if state_out is not None:
                state_out.update({"provider": f"{provider_name}-fallback", "degraded": True})
            if emitted:
                yield "\n\n[提示：流式传输暂时中断，以上为已接收的回答内容]"
            else:
                yield fallback_text

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        fallback_obj: Any,
    ) -> tuple[Any, LlmCallResult]:
        fallback_str = json.dumps(fallback_obj, ensure_ascii=False)
        res = await self.complete_text(system_prompt, user_prompt, fallback_text=fallback_str)
        if res.provider == "local":
            return fallback_obj, res
        try:
            cleaned = _CODE_FENCE_RE.sub("", res.content.strip()).strip()
            return json.loads(cleaned), res
        except Exception as exc:
            if not settings.allow_local_fallback:
                raise AppError(
                    "AI_PROVIDER_INVALID_JSON",
                    f"大模型返回内容未能解析为结构化 JSON：{exc}",
                    status_code=502,
                ) from exc
            logger.warning("Failed to parse JSON from LLM response, using fallback: %s", exc)
            res.degraded = True
            return fallback_obj, res

    async def extract_ocr_markdown(
        self,
        image_data_url: str,
        *,
        prompt: str = "请准确提取图片中的全部文字、标题层级、表格与数学公式，以简洁清晰的 Markdown 输出（公式使用 LaTeX 语法），不要添加额外解释。",
    ) -> LlmCallResult | None:
        """调用阿里云百炼视觉 OCR 模型（默认 qwen-vl-ocr，输入约 ¥0.3/百万Token）提取扫描页内容。"""
        api_key = (settings.openai_api_key or settings.dashscope_api_key).strip()
        ocr_model = (settings.openai_ocr_model or "qwen-vl-ocr").strip()
        if not api_key or not ocr_model:
            return None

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
                return None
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
        except Exception as exc:
            logger.warning("Cloud OCR model '%s' failed, caller will fall back to local OCR: %s", ocr_model, exc)
            return None


llm_client = LlmProviderClient()
