"""
稠密向量嵌入适配层 (Dense Embedding Provider，基于 `litellm` 统一云端接口 + 本地 64 维有符号特征哈希兜底)。
- 配置 OpenAI 兼容或 Gemini API Key 时，经 `litellm.embedding` / `litellm.aembedding` 生成高维语义向量；
- `local` 离线模式或网络异常时，自动回退至确定性 64 维有符号特征哈希归一化向量 (Signed Feature Hashing)。
"""
import hashlib
import logging
import math
import re
from typing import Any
from app.core.config import settings
from app.core.text_utils import extract_weighted_features

logger = logging.getLogger(__name__)

LOCAL_EMBEDDING_DIM = 64


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a)) or 1.0
    norm_b = math.sqrt(sum(b * b for b in vec_b)) or 1.0
    return max(0.0, dot / (norm_a * norm_b))


def compute_local_feature_hash_vector(text: str, dim: int = LOCAL_EMBEDDING_DIM) -> list[float]:
    """基于 Weinberger 有符号特征哈希生成确定性 64 维 L2 归一化向量。"""
    vec = [0.0] * dim
    for feat, weight in extract_weighted_features(text):
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [round(v / norm, 6) for v in vec]


class EmbeddingClient:
    def embed_local_hash(self, texts: list[str], dim: int = LOCAL_EMBEDDING_DIM) -> list[list[float]]:
        return [compute_local_feature_hash_vector(t, dim=dim) for t in texts]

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
            return self.embed_local_hash(texts), False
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
        except Exception as exc:
            logger.warning("Sync embedding degraded to local 64d feature-hash vector: %s", exc)
            return self.embed_local_hash(texts), True

    async def embed_texts_with_status_async(self, texts: list[str]) -> tuple[list[list[float]], bool]:
        if not texts:
            return [], False
        kwargs = self._resolve_litellm_embedding_kwargs()
        if not kwargs:
            return self.embed_local_hash(texts), False
        batch_size = self._embedding_batch_size(kwargs)
        try:
            import litellm

            vectors: list[list[float]] = []
            for start in range(0, len(texts), batch_size):
                batch = texts[start : start + batch_size]
                resp = await litellm.aembedding(input=batch, **kwargs)
                data = sorted(resp.data, key=lambda x: x["index"])
                vectors.extend(item["embedding"] for item in data)
            return vectors, False
        except Exception as exc:
            logger.warning("Async embedding degraded to local 64d feature-hash vector: %s", exc)
            return self.embed_local_hash(texts), True

    def embed_texts_sync(self, texts: list[str]) -> list[list[float]]:
        vectors, _degraded = self.embed_texts_with_status_sync(texts)
        return vectors

    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        vectors, _degraded = await self.embed_texts_with_status_async(texts)
        return vectors


embedding_client = EmbeddingClient()
