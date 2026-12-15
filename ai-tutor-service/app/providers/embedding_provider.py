"""
稠密向量嵌入适配层 (Dense Embedding Provider，基于 `litellm` 统一云端接口)。
- 通过 OpenAI 兼容或 Gemini API Key 经 `litellm.embedding` / `litellm.aembedding` 生成高维语义向量；
- 未配置向量嵌入 Key 或上游调用失败时显式抛出 `AppError`，不做本地 64 维特征哈希兜底。
"""
import asyncio
import logging
import math
from typing import Any
from app.core.config import settings
from app.core.errors import AppError

logger = logging.getLogger(__name__)


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a)) or 1.0
    norm_b = math.sqrt(sum(b * b for b in vec_b)) or 1.0
    return max(0.0, dot / (norm_a * norm_b))


class EmbeddingClient:

    def _resolve_litellm_embedding_kwargs(self) -> dict[str, Any] | None:
        provider = settings.ai_provider.lower().strip()
        if provider == "openai" and settings.openai_api_key and settings.openai_embedding_model:
            model = settings.openai_embedding_model.strip()
            if model.startswith("openai/"):
                model = model[len("openai/"):]
            kwargs: dict[str, Any] = {
                "model": model,
                "custom_llm_provider": "openai",
                "api_key": settings.openai_api_key,
                "timeout": 20.0,
            }
            if settings.openai_base_url:
                kwargs["api_base"] = settings.openai_base_url.rstrip("/")
            return kwargs

        if provider == "gemini" and settings.gemini_api_key and settings.gemini_embedding_model:
            model = settings.gemini_embedding_model.strip()
            return {
                "model": model if "/" in model else f"gemini/{model}",
                "api_key": settings.gemini_api_key,
                "timeout": 20.0,
            }
        return None

    def _embedding_batch_size(self, kwargs: dict[str, Any]) -> int:
        # 阿里云百炼 text-embedding-v4 单次上限为 10 条；Gemini batchEmbedContents 单次上限为 100 条
        return 10 if kwargs.get("custom_llm_provider") == "openai" else 100

    def embed_texts_with_status_sync(self, texts: list[str]) -> tuple[list[list[float]], bool]:
        if not texts:
            return [], False
        kwargs = self._resolve_litellm_embedding_kwargs()
        if not kwargs:
            raise AppError(
                "AI_API_NOT_CONFIGURED",
                "未配置向量嵌入 API Key：请在管理后台「模型与安全设置 -> 模型推理通道、网关与密钥」或 .env 中填写 API Key。",
                status_code=400,
            )
        batch_size = self._embedding_batch_size(kwargs)
        try:
            import litellm

            vectors: list[list[float]] = []
            for start in range(0, len(texts), batch_size):
                batch = texts[start : start + batch_size]
                resp = litellm.embedding(input=batch, **kwargs)
                data = sorted(resp.data, key=lambda x: x["index"])
                vectors.extend(item["embedding"] for item in data)
            return vectors, False
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                "EMBEDDING_PROVIDER_CALL_FAILED",
                f"调用向量嵌入 API 失败：{exc}",
                status_code=502,
            ) from exc

    async def embed_texts_with_status_async(self, texts: list[str]) -> tuple[list[list[float]], bool]:
        if not texts:
            return [], False
        kwargs = self._resolve_litellm_embedding_kwargs()
        if not kwargs:
            raise AppError(
                "AI_API_NOT_CONFIGURED",
                "未配置向量嵌入 API Key：请在管理后台「模型与安全设置 -> 模型推理通道、网关与密钥」或 .env 中填写 API Key。",
                status_code=400,
            )
        batch_size = self._embedding_batch_size(kwargs)
        batches = [texts[start : start + batch_size] for start in range(0, len(texts), batch_size)]
        try:
            import litellm

            has_running_loop = True
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                has_running_loop = False

            if has_running_loop and len(batches) > 1:
                sem = asyncio.Semaphore(4)

                async def _embed_batch(batch: list[str]) -> list[list[float]]:
                    async with sem:
                        resp = await litellm.aembedding(input=batch, **kwargs)
                    data = sorted(resp.data, key=lambda x: x["index"])
                    return [item["embedding"] for item in data]

                batch_results = await asyncio.gather(*[_embed_batch(b) for b in batches])
                vectors: list[list[float]] = []
                for part in batch_results:
                    vectors.extend(part)
            else:
                vectors = []
                for batch in batches:
                    resp = await litellm.aembedding(input=batch, **kwargs)
                    data = sorted(resp.data, key=lambda x: x["index"])
                    vectors.extend(item["embedding"] for item in data)
            return vectors, False
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                "EMBEDDING_PROVIDER_CALL_FAILED",
                f"调用向量嵌入 API 失败：{exc}",
                status_code=502,
            ) from exc

    def embed_texts_sync(self, texts: list[str]) -> list[list[float]]:
        vectors, _degraded = self.embed_texts_with_status_sync(texts)
        return vectors

    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        vectors, _degraded = await self.embed_texts_with_status_async(texts)
        return vectors


embedding_client = EmbeddingClient()
