"""
多格式教学资料与字幕解析服务（接入开源成熟本地模型）：
- `.pdf`：优先使用 `pymupdf.layout` + `pymupdf4llm` 本地版面识别模型提取标题层级与表格结构转为 Markdown；
  对扫描件/纯图片页自动渲染图像并调用本地 `RapidOCR`（PaddleOCR PP-OCRv4 ONNX 模型）离线识别文字，异常时回退 `pypdf`；
- `.pptx`：使用 `python-pptx` 提取幻灯片正文、表格与演讲者备注；
- `.docx`：使用 `python-docx` 提取段落与表格；
- `.md` / `.txt` / `.csv`、`.srt` / `.vtt` 外挂字幕与视频时长探测。
"""
import asyncio
import base64
from collections.abc import Awaitable, Callable
import io
from pathlib import Path
import re
import struct
import threading
from typing import Any
from app.core.errors import PlatformError

_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE: Any = None


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_INSTANCE
    if _RAPID_OCR_INSTANCE is None:
        with _RAPID_OCR_LOCK:
            if _RAPID_OCR_INSTANCE is None:
                from rapidocr_onnxruntime import RapidOCR

                _RAPID_OCR_INSTANCE = RapidOCR()
    return _RAPID_OCR_INSTANCE


def decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _ocr_pdf_page_via_rapidocr(page: Any) -> str:
    """将扫描件/图片 PDF 页面渲染为高分辨率位图，并调用本地 RapidOCR (PP-OCRv4 ONNX) 识别文字。"""
    import numpy as np

    pix = page.get_pixmap(dpi=200, alpha=False)
    img_np = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    ocr = _get_rapid_ocr()
    result, _ = ocr(img_np)
    if not result:
        return ""
    lines = [str(item[1]).strip() for item in result if len(item) >= 2 and str(item[1]).strip()]
    return "\n".join(lines).strip()


def _extract_pdf_markdown(raw_bytes: bytes) -> str:
    # 1. 优先使用 PyMuPDF + pymupdf.layout (本地 ONNX 版面识别模型) + pymupdf4llm 提取版面感知 Markdown
    try:
        import pymupdf
        try:
            import pymupdf.layout  # noqa: F401  # 激活本地 ONNX 版面分析模型
        except Exception:
            pass
        import pymupdf4llm

        with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
            page_texts = [(page.get_text("text") or "").strip() for page in doc]
            has_sparse_or_scanned_pages = any(len(t) < 15 for t in page_texts)

            if not has_sparse_or_scanned_pages:
                md_text = (pymupdf4llm.to_markdown(doc) or "").strip()
                if md_text:
                    return md_text

            # 2. 存在扫描页或纯图片页：逐页结合 PyMuPDF 版面提取与本地 RapidOCR (PP-OCRv4 ONNX) 识别
            combined_pages: list[str] = []
            for idx, page in enumerate(doc):
                txt = page_texts[idx]
                if len(txt) < 15:
                    ocr_txt = _ocr_pdf_page_via_rapidocr(page)
                    if ocr_txt:
                        combined_pages.append(f"【第 {idx + 1} 页（本地 OCR 识别）】\n{ocr_txt}")
                    elif txt:
                        combined_pages.append(f"【第 {idx + 1} 页】\n{txt}")
                else:
                    try:
                        page_md = (pymupdf4llm.to_markdown(doc, pages=[idx]) or "").strip()
                    except Exception:
                        page_md = ""
                    combined_pages.append(page_md or f"【第 {idx + 1} 页】\n{txt}")
            if combined_pages:
                return "\n\n".join(combined_pages).strip()
    except Exception:
        pass

    # 3. 兜底回退 pypdf 逐页提取
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw_bytes))
    pages: list[str] = []
    for idx, page in enumerate(reader.pages):
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(f"【第 {idx + 1} 页】\n{txt}")
    return "\n\n".join(pages).strip()


def _extract_pptx_slides(raw_bytes: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(raw_bytes))
    slides_out: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    parts.append(txt)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"[备注] {notes}")
        if parts:
            slides_out.append(f"【课件第 {idx} 页】\n" + "\n".join(parts))
    return "\n\n".join(slides_out).strip()


def _render_pdf_page_jpeg_data_url(page: Any) -> str:
    """将扫描页渲染为轻量 150 DPI JPEG Data URL，兼顾清晰度与最低视觉 Token 成本。"""
    pix = page.get_pixmap(dpi=150, alpha=False)
    jpg_bytes = pix.tobytes("jpeg", jpg_quality=82)
    b64 = base64.b64encode(jpg_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _prepare_pdf_for_hybrid_ocr(
    raw_bytes: bytes,
) -> tuple[str, list[str], list[int], dict[int, str], dict[int, str]]:
    """在单次工作线程中打开 PyMuPDF 文档，完成数字页抽取与扫描页 JPEG 渲染，严禁跨线程传递 doc/page 对象。"""
    import pymupdf
    try:
        import pymupdf.layout  # noqa: F401
    except Exception:
        pass
    import pymupdf4llm

    with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
        page_texts = [(page.get_text("text") or "").strip() for page in doc]
        scanned_indices = [idx for idx, t in enumerate(page_texts) if len(t) < 15]

        if not scanned_indices:
            md_text = (pymupdf4llm.to_markdown(doc) or "").strip()
            if md_text:
                return md_text, page_texts, [], {}, {}

        scanned_img_urls = {i: _render_pdf_page_jpeg_data_url(doc[i]) for i in scanned_indices}
        digital_page_md: dict[int, str] = {}
        for idx, txt in enumerate(page_texts):
            if len(txt) >= 15:
                try:
                    page_md = (pymupdf4llm.to_markdown(doc, pages=[idx]) or "").strip()
                except Exception:
                    page_md = ""
                digital_page_md[idx] = page_md or f"【第 {idx + 1} 页】\n{txt}"
        return "", page_texts, scanned_indices, scanned_img_urls, digital_page_md


def _finalize_pdf_hybrid_pages(
    raw_bytes: bytes,
    page_texts: list[str],
    digital_page_md: dict[int, str],
    cloud_results: dict[int, str],
) -> str:
    """在工作线程中为云端 OCR 未命中的扫描页执行本地 RapidOCR 兜底，并按页序拼接结果。"""
    missing_scanned = [
        idx for idx, txt in enumerate(page_texts)
        if len(txt) < 15 and not cloud_results.get(idx)
    ]
    local_ocr_results: dict[int, str] = {}
    if missing_scanned:
        import pymupdf

        with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
            for idx in missing_scanned:
                local_ocr_results[idx] = _ocr_pdf_page_via_rapidocr(doc[idx])

    combined_pages: list[str] = []
    for idx, txt in enumerate(page_texts):
        if len(txt) < 15:
            cloud_txt = cloud_results.get(idx, "")
            if cloud_txt:
                combined_pages.append(f"【第 {idx + 1} 页（云端 OCR 识别）】\n{cloud_txt}")
            else:
                ocr_txt = local_ocr_results.get(idx, "")
                if ocr_txt:
                    combined_pages.append(f"【第 {idx + 1} 页（本地 OCR 识别）】\n{ocr_txt}")
                elif txt:
                    combined_pages.append(f"【第 {idx + 1} 页】\n{txt}")
        else:
            combined_pages.append(digital_page_md.get(idx) or f"【第 {idx + 1} 页】\n{txt}")
    return "\n\n".join(combined_pages).strip()


async def _extract_pdf_markdown_async(
    raw_bytes: bytes,
    *,
    cloud_ocr_fn: Callable[[list[str]], Awaitable[list[str] | None]] | None = None,
) -> str:
    """混合 PDF 解析：数字文字页走本地 PyMuPDF（0 成本），扫描/图片页优先走百炼 qwen-vl-ocr，失败回退本地 RapidOCR。"""
    if cloud_ocr_fn is None:
        return await asyncio.to_thread(_extract_pdf_markdown, raw_bytes)

    try:
        full_md, page_texts, scanned_indices, scanned_img_urls, digital_page_md = await asyncio.to_thread(
            _prepare_pdf_for_hybrid_ocr,
            raw_bytes,
        )
        if full_md:
            return full_md

        # 仅对扫描页批量调用阿里云百炼 qwen-vl-ocr（每批最多 20 页）
        cloud_results: dict[int, str] = {}
        if scanned_indices:
            batch_size = 20
            for start in range(0, len(scanned_indices), batch_size):
                batch_idxs = scanned_indices[start : start + batch_size]
                img_urls = [scanned_img_urls[i] for i in batch_idxs]
                try:
                    ocr_texts = await cloud_ocr_fn(img_urls)
                except Exception:
                    ocr_texts = None
                if ocr_texts:
                    for page_i, txt in zip(batch_idxs, ocr_texts):
                        cleaned = (txt or "").strip()
                        if cleaned:
                            cloud_results[page_i] = cleaned

        combined = await asyncio.to_thread(
            _finalize_pdf_hybrid_pages,
            raw_bytes,
            page_texts,
            digital_page_md,
            cloud_results,
        )
        if combined:
            return combined
    except Exception:
        pass

    return await asyncio.to_thread(_extract_pdf_markdown, raw_bytes)


async def parse_document_bytes_async(
    filename: str,
    raw_bytes: bytes,
    *,
    cloud_ocr_fn: Callable[[list[str]], Awaitable[list[str] | None]] | None = None,
) -> tuple[str, str]:
    ext = Path(filename).suffix.lower()
    if not raw_bytes:
        raise PlatformError("EMPTY_FILE", "上传的文件内容为空", status_code=400)
    if ext == ".pdf":
        combined = await _extract_pdf_markdown_async(raw_bytes, cloud_ocr_fn=cloud_ocr_fn)
        if not combined:
            raise PlatformError(
                "SCANNED_OR_EMPTY_PDF",
                "未能从该 PDF 提取到文字层（可能是纯图片扫描版 PDF），请确认阿里云百炼 API Key 已配置或上传带文字层的 PDF/Word/Markdown 讲义",
                status_code=400,
            )
        return "pdf", combined
    return await asyncio.to_thread(parse_document_bytes, filename, raw_bytes)


def parse_document_bytes(filename: str, raw_bytes: bytes) -> tuple[str, str]:
    ext = Path(filename).suffix.lower()
    if not raw_bytes:
        raise PlatformError("EMPTY_FILE", "上传的文件内容为空", status_code=400)

    if ext == ".pdf":
        combined = _extract_pdf_markdown(raw_bytes)
        if not combined:
            raise PlatformError(
                "SCANNED_OR_EMPTY_PDF",
                "未能从该 PDF 提取到文字层（可能是纯图片扫描版 PDF），请上传带文字层的 PDF 或 Word/Markdown 讲义",
                status_code=400,
            )
        return "pdf", combined

    if ext == ".docx":
        import docx

        document = docx.Document(io.BytesIO(raw_bytes))
        blocks = [p.text.strip() for p in document.paragraphs if p.text.strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells if c.text.strip()]
                if cells:
                    blocks.append(" | ".join(cells))
        combined = "\n\n".join(blocks).strip()
        if not combined:
            raise PlatformError("EMPTY_DOCX", "Word 文档中未提取到有效文字内容", status_code=400)
        return "docx", combined

    if ext == ".pptx":
        slides_text = _extract_pptx_slides(raw_bytes)
        if not slides_text:
            raise PlatformError("EMPTY_PPTX", "PPTX 课件中未提取到有效文字内容", status_code=400)
        return "pptx", slides_text

    if ext in (".md", ".markdown", ".txt", ".csv"):
        text = decode_text_bytes(raw_bytes).strip()
        if not text:
            raise PlatformError("EMPTY_TEXT_FILE", "文本文件内容为空", status_code=400)
        fmt = "markdown" if ext in (".md", ".markdown") else ext.lstrip(".")
        return fmt, text

    raise PlatformError(
        "UNSUPPORTED_DOCUMENT_FORMAT",
        f"暂不支持的文件后缀 '{ext}'，请上传 .pdf, .docx, .pptx, .md 或 .txt 文件",
        status_code=400,
    )


_SRT_TIME_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{1,3})"
)


def parse_subtitle_bytes(filename: str, raw_bytes: bytes) -> list[dict[str, Any]]:
    ext = Path(filename).suffix.lower()
    if ext not in (".srt", ".vtt"):
        raise PlatformError("UNSUPPORTED_SUBTITLE_FORMAT", "字幕文件请使用 .srt 或 .vtt 格式", status_code=400)

    content = decode_text_bytes(raw_bytes)
    segments: list[dict[str, Any]] = []
    for block in re.split(r"\r?\n\r?\n", content.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip() and ln.strip() != "WEBVTT"]
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if ts_idx == -1:
            continue
        m = _SRT_TIME_RE.search(lines[ts_idx])
        if not m:
            continue
        h1, m1, s1, _ms1, h2, m2, s2, _ms2 = m.groups()
        start_sec = int(h1 or 0) * 3600 + int(m1) * 60 + int(s1)
        end_sec = max(start_sec + 1, int(h2 or 0) * 3600 + int(m2) * 60 + int(s2))
        text = re.sub(r"<[^>]+>", "", " ".join(lines[ts_idx + 1 :])).strip()
        if text:
            segments.append({"start_sec": start_sec, "end_sec": end_sec, "text": text})
    return segments


def probe_video_duration_sec(file_path: Path, default_sec: int = 300) -> int:
    """优先使用 PyAV 读取精确媒体时长，回退 MP4 mvhd 头解析。"""
    try:
        import av

        with av.open(str(file_path)) as container:
            if container.duration:
                return max(1, int(container.duration / av.time_base))
    except Exception:
        pass

    try:
        return _probe_mp4_mvhd_duration(file_path) or default_sec
    except Exception:
        return default_sec


def _probe_mp4_mvhd_duration(file_path: Path) -> int | None:
    with file_path.open("rb") as f:
        data = f.read(2 * 1024 * 1024)
    idx = data.find(b"mvhd")
    if idx == -1 or idx + 24 > len(data):
        return None
    version = data[idx + 4]
    if version == 0:
        timescale, duration = struct.unpack(">II", data[idx + 16 : idx + 24])
    elif version == 1 and idx + 36 <= len(data):
        timescale, duration = struct.unpack(">IQ", data[idx + 24 : idx + 36])
    else:
        return None
    return max(1, int(duration // max(1, timescale)))
