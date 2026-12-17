"""PDF 扫描页云端视觉 OCR 抽取接口 (/v1/ocr/extractions)。"""
import asyncio
import time
from typing import Any
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from app.core.config import settings
from app.core.errors import AppError
from app.core.schemas import ok_response
from app.core.url_safety import validate_ocr_image_uri
from app.providers.llm_provider import llm_client
from app.services.telemetry_store import telemetry_store

router = APIRouter(tags=["OCR"])


class OcrExtractionRequestDTO(BaseModel):
    course_id: str = Field(default="global", min_length=1)
    images: list[str] = Field(..., min_length=1, max_length=30)


@router.post("/ocr/extractions")
async def create_ocr_extractions(body: OcrExtractionRequestDTO, request: Request):
    caller_role = request.headers.get("X-Caller-Role") or "teacher"
    caller_id = request.headers.get("X-Caller-ID") or ""
    telemetry_store.check_rate_limit(caller_role, caller_id)
    llm_client.ensure_ocr_configured()

    validated_images = [validate_ocr_image_uri(img) for img in body.images]

    t0 = time.perf_counter()
    sem = asyncio.Semaphore(3)
    total_prompt_tokens = 0
    total_completion_tokens = 0
    model_used = (settings.openai_ocr_model or "qwen-vl-ocr").strip()
    any_success = False
    last_error: AppError | None = None

    async def _run_one(idx: int, img_url: str) -> dict[str, Any]:
        nonlocal total_prompt_tokens, total_completion_tokens, any_success, model_used, last_error
        async with sem:
            try:
                res = await llm_client.extract_ocr_markdown(img_url)
            except AppError as exc:
                last_error = exc
                return {"index": idx, "text": "", "ok": False}
            total_prompt_tokens += res.prompt_tokens
            total_completion_tokens += res.completion_tokens
            model_used = res.model
            if res.content:
                any_success = True
            return {"index": idx, "text": res.content, "ok": bool(res.content)}

    pages = await asyncio.gather(*[_run_one(i, img) for i, img in enumerate(validated_images)])
    latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
    all_success = bool(pages) and all(p["ok"] for p in pages)

    telemetry_store.record_usage(
        capability="pdf_ocr",
        course_id=body.course_id,
        latency_ms=latency_ms,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=total_completion_tokens,
        provider=(settings.ai_provider or "openai").lower().strip(),
        degraded=not all_success,
    )

    if not any_success and last_error is not None:
        raise last_error

    return ok_response(
        {
            "pages": pages,
            "model": model_used,
            "degraded": not all_success,
        },
        request,
    )
