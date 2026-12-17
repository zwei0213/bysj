"""
零依赖契约联调 Mock Server
用途：当 AI 助教服务尚未启动时，仅需 Python 标准库即可在 8001 端口启动协议兼容的 Mock 服务。
特性：
- 严格校验双平面独立鉴权头 `X-Service-Key`（`/v1/*`）与 `X-Ops-Key`（`/v1/ops/*`），支持默认测试密钥或环境变量配置；
- 完整覆盖 GET / POST / PUT / DELETE / PATCH 全部业务接口（含章节重生成、推荐、聚类）与运营治理接口；
- 暴露无需鉴权的 `/healthz` 与 `/metrics` Prometheus 文本指标。
启动方式：python contracts/mock_ai_server.py
"""
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit
import urllib.request
import uuid


def _load_env_defaults() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    merged: dict[str, str] = {}
    for candidate in (root / ".env", root / "platform-backend" / ".env", root / "ai-tutor-service" / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            val = v.strip()
            if val:
                merged[k.strip()] = val
    return merged


_ENV_DEFAULTS = _load_env_defaults()
SERVICE_KEY = os.environ.get("AI_SERVICE_KEY") or _ENV_DEFAULTS.get("AI_SERVICE_KEY", "dev-service-key-change-in-prod")
OPS_KEY = os.environ.get("AI_OPS_KEY") or _ENV_DEFAULTS.get("AI_OPS_KEY", "dev-ops-key-change-in-prod")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SIGNING_SECRET") or _ENV_DEFAULTS.get(
    "WEBHOOK_SIGNING_SECRET", "dev-webhook-hmac-secret-change-in-prod"
)
_STATE_LOCK = threading.RLock()

_MOCK_GATEWAY_FIELDS = (
    "openai_base_url",
    "openai_api_key",
    "openai_model",
    "openai_embedding_model",
    "openai_asr_model",
    "openai_ocr_model",
    "dashscope_api_base",
    "dashscope_api_key",
    "asr_provider",
)
_MOCK_GATEWAY_FIELDS_SET = frozenset(_MOCK_GATEWAY_FIELDS)
_MOCK_SECRET_FIELDS = frozenset({"openai_api_key", "dashscope_api_key"})
_MOCK_FORBIDDEN_FIELDS = frozenset(
    {
        "ai_service_key",
        "ai_ops_key",
        "webhook_signing_secret",
        "data_dir",
        "qdrant_url",
        "qdrant_api_key",
        "qdrant_collection_prefix",
        "app_env",
        "allowed_internal_hosts",
        "max_media_download_mb",
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    date_only = len(raw) == 10 and raw[4:5] == "-" and raw[7:8] == "-"
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if date_only and end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
    return dt


def _build_mock_job_result(job_type: str, course_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if job_type == "knowledge_index_build":
        docs = _MOCK_STATE["kb_docs"].get(course_id, {})
        return {
            "course_id": course_id,
            "status": "ready",
            "document_count": len(docs),
            "chunk_count": len(docs) * 4,
        }
    pl = payload or {}
    duration_sec = max(60, int(pl.get("duration_sec") or 360))
    mid_sec = duration_sec // 2
    return {
        "video_id": pl.get("video_id", "vid_mock"),
        "duration_sec": duration_sec,
        "asr_provider_used": "mock_asr",
        "chapters": [
            {
                "order_index": 1,
                "title": "第 1 节：课程导引与核心概念",
                "summary": "介绍本讲背景与关键定义。",
                "start_sec": 0,
                "end_sec": mid_sec,
                "knowledge_points": ["核心概念"],
            },
            {
                "order_index": 2,
                "title": "第 2 节：机制推导与工程实践",
                "summary": "拆解核心推导步骤与复杂度边界。",
                "start_sec": mid_sec,
                "end_sec": duration_sec,
                "knowledge_points": ["机制推导"],
            },
        ],
        "transcript_segments": [
            {"start_sec": 0, "end_sec": mid_sec, "text": "第一部分介绍课程背景与关键定义。"},
            {"start_sec": mid_sec, "end_sec": duration_sec, "text": "第二部分拆解核心推导步骤与工程实践。"},
        ],
        "degraded": False,
    }


def _public_job_view(job_obj: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in job_obj.items() if k != "callback_url"}


def _complete_and_dispatch_webhook(job_id: str) -> None:
    with _STATE_LOCK:
        job_obj = _MOCK_STATE["jobs"].get(job_id)
        if not job_obj:
            return
        if job_obj.get("status") in ("queued", "running"):
            job_obj["status"] = "succeeded"
            job_obj["progress"] = 100
            if job_obj.get("result") is None:
                job_obj["result"] = _build_mock_job_result(
                    job_obj.get("job_type", "video_chapterization"),
                    job_obj.get("course_id", "crs_mock"),
                    job_obj.get("payload") or {},
                )
            if job_obj.get("duration_ms") is None:
                job_obj["duration_ms"] = 18
            job_obj["updated_at"] = _now()
        callback_url = str(job_obj.get("callback_url") or "").strip()
        request_id = str(job_obj.get("request_id") or f"mock_{job_id}")
        snapshot = _public_job_view(job_obj)

    if not callback_url.startswith(("http://", "https://")):
        return
    raw_body = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(WEBHOOK_SECRET.encode("utf-8"), ts.encode("utf-8") + b"." + raw_body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        callback_url,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Signature": sig,
            "Idempotency-Key": f"mock_wh_{job_id}_{snapshot.get('retry_count', 0)}",
            "X-Request-ID": request_id,
        },
    )
    try:
        parsed_cb = urlsplit(callback_url)
        if (parsed_cb.hostname or "").lower() in ("127.0.0.1", "localhost", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5):
                pass
        else:
            with urllib.request.urlopen(req, timeout=5):
                pass
    except Exception:
        pass


def _mask_secret(val: str) -> str:
    cleaned = val.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "****"
    return f"{cleaned[:3]}****{cleaned[-4:]}"


_MOCK_STATE: dict[str, Any] = {
    "jobs": {},
    "idempotency": {},
    "kb_docs": {},
    "feedback_samples": [],
    "calls_total": 0,
    "tokens_total": 0,
    "runtime_config": {
        "active_provider": "openai",
        "confidence_threshold": 0.28,
        "feature_flags": {
            "enable_v2_harness": False,
            "enable_v2_personalization": False,
            "enable_v2_rsi": False,
        },
        "safety_filter": {
            "input_filter_enabled": True,
            "output_filter_enabled": True,
            "blocked_keywords": ["代考", "作弊器", "破解题库", "违法违规"],
        },
        "rate_limit_per_minute": {
            "student": 30,
            "teacher": 60,
            "admin": 120,
        },
        "model_gateway": {
            "openai_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "openai_model": "qwen-plus",
            "openai_embedding_model": "text-embedding-v4",
            "openai_asr_model": "paraformer-v2",
            "openai_ocr_model": "qwen-vl-ocr",
            "dashscope_api_base": "https://dashscope.aliyuncs.com",
            "has_dashscope_api_key": False,
            "dashscope_api_key_masked": "",
            "asr_provider": "dashscope",
            "has_openai_api_key": False,
            "openai_api_key_masked": "",
        },
        "updated_at": _now(),
    },
}


def _envelope(data: Any, req_id: str, pagination: dict[str, int] | None = None) -> bytes:
    meta: dict[str, Any] = {
        "request_id": req_id,
        "timestamp": _now(),
    }
    if pagination is not None:
        meta["pagination"] = pagination
    return json.dumps({"data": data, "meta": meta}, ensure_ascii=False).encode("utf-8")


def _error_envelope(code: str, message: str, req_id: str, details: list[dict[str, Any]] | None = None) -> bytes:
    return json.dumps(
        {
            "error": {
                "code": code,
                "message": message,
                "details": details or [],
                "request_id": req_id,
            }
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _parse_int_query(query: dict[str, list[str]], name: str, default: int, *, min_val: int = 1, max_val: int | None = None) -> int:
    raw = (query.get(name) or [str(default)])[0]
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"查询参数 {name} 必须为整数") from exc
    if val < min_val or (max_val is not None and val > max_val):
        raise ValueError(f"查询参数 {name} 超出允许范围")
    return val


def _paginate(items: list[Any], query: dict[str, list[str]]) -> tuple[list[Any], dict[str, int]]:
    page = _parse_int_query(query, "page", 1, min_val=1)
    page_size = _parse_int_query(query, "page_size", 20, min_val=1, max_val=100)
    total = len(items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    start = (page - 1) * page_size
    return items[start : start + page_size], {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


class ContractMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _req_id(self) -> str:
        return self.headers.get("X-Request-ID") or f"mock_{uuid.uuid4().hex[:10]}"

    def _read_json(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            self._send_error(400, "INVALID_CONTENT_LENGTH", "请求头 Content-Length 必须为非负整数")
            return None
        if length <= 0:
            return {}
        try:
            raw = self.rfile.read(length).decode("utf-8")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_error(400, "INVALID_JSON", f"请求体不是合法的 JSON 格式: {exc}")
            return None
        if not isinstance(parsed, dict):
            self._send_error(422, "VALIDATION_ERROR", "请求体 JSON 顶层必须为对象")
            return None
        return parsed

    def _send(
        self,
        status: int,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
        pagination: dict[str, int] | None = None,
    ) -> None:
        req_id = self._req_id()
        raw = _envelope(payload, req_id, pagination=pagination)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Request-ID", req_id)
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self, status: int, code: str, message: str) -> None:
        req_id = self._req_id()
        raw = _error_envelope(code, message, req_id)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Request-ID", req_id)
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, status: int, text: str, content_type: str = "text/plain; version=0.0.4; charset=utf-8") -> None:
        req_id = self._req_id()
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Request-ID", req_id)
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self, route_path: str) -> bool:
        if route_path in ("/healthz", "/metrics"):
            return True
        if route_path.startswith("/v1/ops"):
            key = self.headers.get("X-Ops-Key") or ""
            if not key or not secrets.compare_digest(key, OPS_KEY):
                self._send_error(401, "INVALID_OPS_KEY", "缺少或无效的 X-Ops-Key 运营治理凭证")
                return False
            return True
        if route_path.startswith("/v1/"):
            key = self.headers.get("X-Service-Key") or ""
            if not key or not secrets.compare_digest(key, SERVICE_KEY):
                self._send_error(401, "INVALID_SERVICE_KEY", "缺少或无效的 X-Service-Key 业务调用凭证")
                return False
            return True
        return True

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        if not self._check_auth(path):
            return

        if path == "/healthz":
            self._send(200, {"status": "ok", "service": "smart-learning-ai-tutor-service-mock"})
            return

        if path == "/metrics":
            jobs_list = list(_MOCK_STATE["jobs"].values())
            tokens = int(_MOCK_STATE["tokens_total"])
            prompt_tokens = int(tokens * 0.6)
            completion_tokens = tokens - prompt_tokens
            status_counts = {
                st: sum(1 for j in jobs_list if j.get("status") == st)
                for st in ("queued", "running", "succeeded", "failed", "cancelled")
            }
            prom_lines = [
                "# HELP ai_tutor_calls_total Total number of AI capability invocations",
                "# TYPE ai_tutor_calls_total counter",
                f'ai_tutor_calls_total{{capability="all"}} {_MOCK_STATE["calls_total"]}',
                "# HELP ai_tutor_tokens_total Total prompt and completion tokens processed",
                "# TYPE ai_tutor_tokens_total counter",
                f'ai_tutor_tokens_total{{type="prompt"}} {prompt_tokens}',
                f'ai_tutor_tokens_total{{type="completion"}} {completion_tokens}',
                "# HELP ai_tutor_degraded_calls_total Total number of degraded fallback AI calls",
                "# TYPE ai_tutor_degraded_calls_total counter",
                "ai_tutor_degraded_calls_total 0",
                "# HELP ai_tutor_jobs_count Current count of async AI jobs by status",
                "# TYPE ai_tutor_jobs_count gauge",
                f'ai_tutor_jobs_count{{status="queued"}} {status_counts["queued"]}',
                f'ai_tutor_jobs_count{{status="running"}} {status_counts["running"]}',
                f'ai_tutor_jobs_count{{status="succeeded"}} {status_counts["succeeded"]}',
                f'ai_tutor_jobs_count{{status="failed"}} {status_counts["failed"]}',
                f'ai_tutor_jobs_count{{status="cancelled"}} {status_counts["cancelled"]}',
                "",
            ]
            self._send_text(200, "\n".join(prom_lines))
            return

        if path == "/v1/ops/health":
            self._send(
                200,
                {
                    "service": "smart-learning-ai-tutor-service-mock",
                    "version": "1.0.0",
                    "status": "healthy",
                    "provider": _MOCK_STATE["runtime_config"]["active_provider"],
                    "active_strategies": {
                        "chapterizer": "v1_semantic_window_chapterizer",
                        "rag_engine": "v1_course_isolated_rag",
                        "assessment_generator": "v1_knowledge_driven_quiz_generator",
                        "recommender": "v1_rule_and_topic_similarity",
                        "question_clusterer": "v1_keyword_semantic_clusterer",
                        "v2_flags_snapshot": str(_MOCK_STATE["runtime_config"]["feature_flags"]),
                    },
                },
            )
            return

        if path == "/v1/ops/jobs":
            jobs = list(_MOCK_STATE["jobs"].values())
            status_f = (query.get("status") or [None])[0]
            course_f = (query.get("course_id") or [None])[0]
            type_f = (query.get("job_type") or [None])[0]
            start_f = (query.get("start_time") or [None])[0]
            end_f = (query.get("end_time") or [None])[0]
            if status_f:
                jobs = [j for j in jobs if j["status"] == status_f]
            if course_f:
                jobs = [j for j in jobs if j["course_id"] == course_f]
            if type_f:
                jobs = [j for j in jobs if j["job_type"] == type_f]
            if start_f:
                start_dt = _parse_iso_ts(start_f, end_of_day=False)
                if start_dt is not None:
                    jobs = [
                        j
                        for j in jobs
                        if (created_dt := _parse_iso_ts(j.get("created_at"))) is not None and created_dt >= start_dt
                    ]
                else:
                    jobs = [j for j in jobs if (j.get("created_at") or "") >= start_f]
            if end_f:
                end_dt = _parse_iso_ts(end_f, end_of_day=True)
                if end_dt is not None:
                    jobs = [
                        j
                        for j in jobs
                        if (created_dt := _parse_iso_ts(j.get("created_at"))) is not None and created_dt <= end_dt
                    ]
                else:
                    jobs = [j for j in jobs if (j.get("created_at") or "") <= end_f]
            try:
                items, pagination = _paginate(jobs, query)
            except ValueError as exc:
                self._send_error(422, "VALIDATION_ERROR", str(exc))
                return
            self._send(200, {"items": items}, pagination=pagination)
            return

        if path == "/v1/ops/knowledge-bases":
            statuses = []
            for cid, docs in _MOCK_STATE["kb_docs"].items():
                statuses.append(
                    {
                        "course_id": cid,
                        "status": "ready" if docs else "unindexed",
                        "document_count": len(docs),
                        "chunk_count": len(docs) * 4,
                        "last_built_at": _now() if docs else None,
                        "updated_at": _now(),
                    }
                )
            self._send(200, {"items": statuses})
            return

        if path.startswith("/v1/ops/knowledge-bases/"):
            course_id = path.rsplit("/", 1)[-1]
            docs = _MOCK_STATE["kb_docs"].get(course_id, {})
            self._send(
                200,
                {
                    "course_id": course_id,
                    "status": "ready" if docs else "unindexed",
                    "document_count": len(docs),
                    "chunk_count": len(docs) * 4,
                    "last_built_at": _now() if docs else None,
                    "updated_at": _now(),
                },
            )
            return

        if path == "/v1/ops/metrics/usage":
            calls = _MOCK_STATE["calls_total"]
            tokens = _MOCK_STATE["tokens_total"]
            prompt_tokens = int(tokens * 0.6)
            completion_tokens = tokens - prompt_tokens
            prov = _MOCK_STATE["runtime_config"]["active_provider"]
            cost = round(tokens * 0.0000006, 6) if str(prov).lower().strip() == "openai" else 0.0
            self._send(
                200,
                {
                    "total_calls": calls,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": tokens,
                    "estimated_total_cost_usd": cost,
                    "avg_latency_ms": 12.5 if calls > 0 else 0.0,
                    "degraded_calls": 0,
                    "by_capability": [
                        {
                            "capability": "tutor_rag_reply",
                            "call_count": calls,
                            "total_tokens": tokens,
                            "avg_latency_ms": 12.5 if calls > 0 else 0.0,
                            "estimated_cost_usd": cost,
                        }
                    ]
                    if calls > 0
                    else [],
                },
            )
            return

        if path == "/v1/ops/feedback-samples":
            samples = list(_MOCK_STATE["feedback_samples"])
            course_f = (query.get("course_id") or [None])[0]
            if course_f:
                samples = [s for s in samples if s["course_id"] == course_f]
            try:
                items, pagination = _paginate(samples, query)
            except ValueError as exc:
                self._send_error(422, "VALIDATION_ERROR", str(exc))
                return
            self._send(200, {"items": items}, pagination=pagination)
            return

        if path == "/v1/ops/runtime-config":
            self._send(200, _MOCK_STATE["runtime_config"])
            return

        if path.startswith("/v1/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            with _STATE_LOCK:
                existing = _MOCK_STATE["jobs"].get(job_id)
                if existing:
                    if existing.get("status") == "queued":
                        existing["status"] = "succeeded"
                        existing["progress"] = 100
                        if existing.get("result") is None:
                            existing["result"] = _build_mock_job_result(
                                existing.get("job_type", "video_chapterization"),
                                existing.get("course_id", "crs_mock"),
                                existing.get("payload") or {},
                            )
                        if existing.get("duration_ms") is None:
                            existing["duration_ms"] = 18
                        existing["updated_at"] = _now()
                    public_job = _public_job_view(existing)
                else:
                    public_job = None
            if public_job is not None:
                self._send(200, public_job)
                return
            self._send_error(404, "JOB_NOT_FOUND", f"未找到异步任务: {job_id}")
            return

        self._send_error(404, "NOT_FOUND", f"未找到路由: {path}")

    def do_PUT(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._check_auth(path):
            return
        body = self._read_json()
        if body is None:
            return
        parts = path.strip("/").split("/")
        # /v1/knowledge-bases/{course_id}/documents/{document_id}
        if len(parts) == 5 and parts[0] == "v1" and parts[1] == "knowledge-bases" and parts[3] == "documents":
            course_id, doc_id = parts[2], parts[4]
            course_docs = _MOCK_STATE["kb_docs"].setdefault(course_id, {})
            course_docs[doc_id] = body
            self._send(
                200,
                {
                    "course_id": course_id,
                    "document_id": doc_id,
                    "status": "ready",
                    "document_chunk_count": 4,
                    "total_chunk_count": len(course_docs) * 4,
                    "last_built_at": _now(),
                },
            )
            return
        self._send_error(404, "NOT_FOUND", f"未找到路由: {path}")

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._check_auth(path):
            return
        parts = path.strip("/").split("/")
        if len(parts) == 5 and parts[0] == "v1" and parts[1] == "knowledge-bases" and parts[3] == "documents":
            course_id, doc_id = parts[2], parts[4]
            course_docs = _MOCK_STATE["kb_docs"].setdefault(course_id, {})
            removed = course_docs.pop(doc_id, None) is not None
            self._send(
                200,
                {
                    "course_id": course_id,
                    "document_id": doc_id,
                    "removed": removed,
                    "status": "ready" if course_docs else "unindexed",
                    "total_chunk_count": len(course_docs) * 4,
                },
            )
            return
        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "ops" and parts[2] == "feedback-samples":
            sample_id = parts[3]
            before = len(_MOCK_STATE["feedback_samples"])
            _MOCK_STATE["feedback_samples"] = [s for s in _MOCK_STATE["feedback_samples"] if s.get("sample_id") != sample_id]
            deleted = len(_MOCK_STATE["feedback_samples"]) < before
            self._send(200, {"deleted": deleted, "sample_id": sample_id})
            return
        self._send_error(404, "NOT_FOUND", f"未找到路由: {path}")

    def do_PATCH(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._check_auth(path):
            return
        body = self._read_json()
        if body is None:
            return
        if path == "/v1/ops/runtime-config":
            raw_gw = body.get("model_gateway")
            if isinstance(raw_gw, dict):
                for k in raw_gw.keys():
                    if str(k) in _MOCK_FORBIDDEN_FIELDS:
                        self._send_error(400, "FORBIDDEN_CONFIG_FIELD", f"禁止通过运行时配置修改受保护的系统字段: {k}")
                        return
            for k in body.keys():
                if str(k) in _MOCK_FORBIDDEN_FIELDS:
                    self._send_error(400, "FORBIDDEN_CONFIG_FIELD", f"禁止通过运行时配置修改受保护的系统字段: {k}")
                    return

            validated_rates: dict[str, int] | None = None
            if body.get("rate_limit_per_minute") is not None:
                if not isinstance(body.get("rate_limit_per_minute"), dict):
                    self._send_error(422, "VALIDATION_ERROR", "rate_limit_per_minute 必须为对象")
                    return
                validated_rates = {}
                for role_k, quota_v in body["rate_limit_per_minute"].items():
                    if isinstance(quota_v, bool):
                        self._send_error(422, "VALIDATION_ERROR", "rate_limit_per_minute 配额必须为 >= 1 的正整数")
                        return
                    try:
                        iv = int(quota_v)
                    except (TypeError, ValueError):
                        self._send_error(422, "VALIDATION_ERROR", "rate_limit_per_minute 配额必须为 >= 1 的正整数")
                        return
                    if iv < 1:
                        self._send_error(422, "VALIDATION_ERROR", "rate_limit_per_minute 配额必须为 >= 1 的正整数")
                        return
                    validated_rates[str(role_k)] = iv

            cfg = _MOCK_STATE["runtime_config"]
            if body.get("active_provider") == "openai":
                cfg["active_provider"] = body["active_provider"]
            if body.get("confidence_threshold") is not None:
                try:
                    cfg["confidence_threshold"] = float(body["confidence_threshold"])
                except (TypeError, ValueError):
                    self._send_error(422, "VALIDATION_ERROR", "confidence_threshold 必须为数值")
                    return
            if isinstance(body.get("feature_flags"), dict):
                cfg["feature_flags"].update(body["feature_flags"])
            if isinstance(body.get("safety_filter"), dict):
                sf = body["safety_filter"]
                if "blocked_keywords" in sf and not isinstance(sf["blocked_keywords"], list):
                    self._send_error(400, "INVALID_RUNTIME_CONFIG", "safety_filter.blocked_keywords 必须为字符串列表")
                    return
                cfg["safety_filter"].update(sf)
            if validated_rates is not None:
                cfg["rate_limit_per_minute"].update(validated_rates)

            gw_in: dict[str, Any] = {}
            if isinstance(raw_gw, dict):
                for k, v in raw_gw.items():
                    if k in _MOCK_GATEWAY_FIELDS_SET and v is not None:
                        gw_in[k] = v
            for k in _MOCK_GATEWAY_FIELDS:
                if body.get(k) is not None:
                    gw_in[k] = body[k]

            if "asr_provider" in gw_in:
                norm_asr = str(gw_in["asr_provider"]).strip().lower() or "dashscope"
                if norm_asr != "dashscope":
                    self._send_error(400, "UNSUPPORTED_ASR_PROVIDER", f"当前仅支持阿里云百炼语音识别 (dashscope)，不支持 '{norm_asr}'。")
                    return

            gw_state = cfg.setdefault("model_gateway", {})
            for k, raw_v in gw_in.items():
                v = str(raw_v).strip()
                if k in _MOCK_SECRET_FIELDS:
                    has_key = f"has_{k}"
                    masked_key = f"{k}_masked"
                    if v == "CLEAR":
                        gw_state[has_key] = False
                        gw_state[masked_key] = ""
                    elif v and "****" not in v:
                        gw_state[has_key] = True
                        gw_state[masked_key] = _mask_secret(v)
                else:
                    gw_state[k] = v
            cfg["updated_at"] = _now()
            self._send(200, cfg)
            return
        self._send_error(404, "NOT_FOUND", f"未找到路由: {path}")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._check_auth(path):
            return
        body = self._read_json()
        if body is None:
            return

        if path == "/v1/jobs":
            idem_key = self.headers.get("Idempotency-Key")
            if idem_key and idem_key in _MOCK_STATE["idempotency"]:
                cached_job = _MOCK_STATE["jobs"][_MOCK_STATE["idempotency"][idem_key]]
                self._send(202, cached_job, headers={"Location": f"/v1/jobs/{cached_job['job_id']}"})
                return

            job_id = f"job_mock_{uuid.uuid4().hex[:8]}"
            job_type = body.get("job_type", "video_chapterization")
            course_id = body.get("course_id", "crs_mock")
            run_inline = bool(body.get("run_inline"))
            payload = body.get("payload", {})
            callback_url = str(body.get("callback_url") or "").strip()
            job_obj = {
                "job_id": job_id,
                "job_type": job_type,
                "course_id": course_id,
                "status": "succeeded" if run_inline else "queued",
                "progress": 100 if run_inline else 0,
                "retry_count": 0,
                "callback_url": callback_url,
                "request_id": self._req_id(),
                "payload": payload,
                "result": _build_mock_job_result(job_type, course_id, payload) if run_inline else None,
                "error_message": None,
                "duration_ms": 18 if run_inline else None,
                "created_at": _now(),
                "updated_at": _now(),
            }
            with _STATE_LOCK:
                _MOCK_STATE["jobs"][job_id] = job_obj
                if idem_key:
                    _MOCK_STATE["idempotency"][idem_key] = job_id
                public_job = _public_job_view(job_obj)
            if not run_inline:
                timer = threading.Timer(0.15, _complete_and_dispatch_webhook, args=(job_id,))
                timer.daemon = True
                timer.start()
            self._send(202, public_job, headers={"Location": f"/v1/jobs/{job_id}"})
            return

        if path == "/v1/chapters/regenerations":
            try:
                start_sec = max(0, int(body.get("start_sec", 0)))
                end_sec = max(start_sec + 1, int(body.get("end_sec", 60)))
            except (TypeError, ValueError):
                self._send_error(422, "VALIDATION_ERROR", "start_sec 与 end_sec 必须为整数")
                return
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 120
            instr = body.get("instruction") or "结构化精修"
            base_title = body.get("current_title") or body.get("video_title") or "核心章节"
            self._send(
                200,
                {
                    "title": f"{base_title}（{instr[:12]}）",
                    "summary": "根据指定时间区间字幕与教师指令重新提炼的章节核心摘要。",
                    "start_sec": start_sec,
                    "end_sec": end_sec,
                    "knowledge_points": [base_title[:16]],
                    "strategy_used": "v1_semantic_window_chapterizer",
                    "degraded": False,
                },
            )
            return

        if path == "/v1/tutor/replies":
            if not str(body.get("question") or "").strip():
                self._send_error(422, "VALIDATION_ERROR", "question 不能为空")
                return
            with _STATE_LOCK:
                _MOCK_STATE["calls_total"] += 1
                _MOCK_STATE["tokens_total"] += 160
            self._send(
                200,
                {
                    "answer": f"【Mock 助教回答】针对您的问题「{body.get('question', '')}」，根据课程讲义，核心要点在于分层解耦与契约先行。",
                    "confidence": 0.91,
                    "needs_teacher_review": False,
                    "policy_blocked": False,
                    "degraded": False,
                    "strategy_used": "v1_course_isolated_rag",
                    "citations": [
                        {
                            "source_type": "document",
                            "source_id": "doc_mock_1",
                            "title": "第一章讲义",
                            "snippet": "核心要点在于分层解耦与契约先行。",
                            "timestamp_sec": None,
                            "score": 0.89,
                        }
                    ],
                },
            )
            return

        if path == "/v1/tutor/replies/stream":
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 160
            answer = f"【Mock 助教回答】针对您的问题「{body.get('question', '')}」，根据课程讲义，核心要点在于分层解耦与契约先行。"
            payload_done = {
                "answer": answer,
                "confidence": 0.91,
                "needs_teacher_review": False,
                "policy_blocked": False,
                "degraded": False,
                "strategy_used": "v1_course_isolated_rag",
                "citations": [
                    {
                        "source_type": "document",
                        "source_id": "doc_mock_1",
                        "title": "第一章讲义",
                        "snippet": "核心要点在于分层解耦与契约先行。",
                        "timestamp_sec": None,
                        "score": 0.89,
                    }
                ],
            }
            sse_text = (
                f"event: delta\ndata: {json.dumps({'event': 'delta', 'delta': answer}, ensure_ascii=False)}\n\n"
                f"event: done\ndata: {json.dumps({'event': 'done', 'data': payload_done}, ensure_ascii=False)}\n\n"
            )
            self._send_text(200, sse_text, content_type="text/event-stream; charset=utf-8")
            return

        if path == "/v1/ocr/extractions":
            images = body.get("images")
            if not isinstance(images, list) or not images or len(images) > 30:
                self._send_error(422, "VALIDATION_ERROR", "images 必须为 1~30 项的非空列表")
                return
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 100 * len(images)
            ocr_model = (_MOCK_STATE["runtime_config"].get("model_gateway") or {}).get("openai_ocr_model", "qwen-vl-ocr")
            pages = [
                {
                    "index": idx,
                    "text": f"# Mock OCR 第 {idx + 1} 页\n\n已抽取扫描页课程正文与公式内容。",
                    "ok": True,
                }
                for idx, _ in enumerate(images)
            ]
            self._send(200, {"pages": pages, "model": ocr_model, "degraded": False})
            return

        if path == "/v1/assessments/generations":
            scope = body.get("scope") or {}
            if not isinstance(scope, dict):
                self._send_error(422, "VALIDATION_ERROR", "scope 必须为对象")
                return
            try:
                count = max(1, min(20, int(scope.get("count") or 4)))
            except (TypeError, ValueError):
                self._send_error(422, "VALIDATION_ERROR", "scope.count 必须为整数")
                return
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 220
            vid = scope.get("video_id") or ((scope.get("video_ids") or [None])[0])
            keys = ["A", "B", "C", "D"]
            questions = []
            for idx in range(count):
                ans_key = keys[idx % 4]
                opts = []
                for pos, k in enumerate(keys):
                    text = (
                        "提交异步作业 (202 Accepted) + 状态轮询或签名 Webhook 回调"
                        if pos == (idx % 4)
                        else f"干扰项 {k}：跨层直连或阻塞式反模式设计"
                    )
                    opts.append({"key": k, "text": text})
                questions.append(
                    {
                        "question_type": "single_choice",
                        "stem": f"（第 {idx + 1} 题）在前后端与 AI 服务解耦架构中，长耗时视频章节化应采用哪种通信模式？",
                        "options": opts,
                        "answer": [ans_key],
                        "explanation": f"正确答案 {ans_key}：通过异步任务协议可彻底解耦并避免网关超时。",
                        "difficulty": "medium",
                        "knowledge_point": "异步任务协议",
                        "video_id": vid,
                        "chapter_id": None,
                    }
                )
            self._send(
                200,
                {
                    "mode": body.get("mode", "chapter_practice"),
                    "strategy_used": "v1_knowledge_driven_quiz_generator",
                    "targeted_knowledge_points": ["异步任务协议"],
                    "degraded": False,
                    "questions": questions,
                },
            )
            return

        if path == "/v1/recommendations/generations":
            try:
                top_k = max(1, min(10, int(body.get("top_k") or 4)))
            except (TypeError, ValueError):
                self._send_error(422, "VALIDATION_ERROR", "top_k 必须为整数")
                return
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 90
            candidates = body.get("candidate_items") or [
                {"item_id": "ch_mock_1", "item_type": "chapter", "course_id": body.get("course_id", "crs_mock"), "title": "第一章重点复习"}
            ]
            items = [
                {
                    "item_id": c.get("item_id", f"item_{i}"),
                    "item_type": c.get("item_type", "chapter"),
                    "course_id": c.get("course_id", body.get("course_id", "crs_mock")),
                    "video_id": c.get("video_id"),
                    "chapter_id": c.get("chapter_id"),
                    "document_id": c.get("document_id"),
                    "start_sec": c.get("start_sec"),
                    "title": c.get("title", "推荐学习单元"),
                    "score": round(0.92 - i * 0.05, 3),
                    "priority_tag": "薄弱点攻坚",
                    "reason": "针对近期薄弱知识点进行定向巩固复习",
                }
                for i, c in enumerate(candidates[:top_k])
            ]
            self._send(200, {"strategy_used": "v1_rule_and_topic_similarity", "degraded": False, "items": items})
            return

        if path == "/v1/analytics/question-clusters":
            _MOCK_STATE["calls_total"] += 1
            _MOCK_STATE["tokens_total"] += 80
            q_list = body.get("questions") or []
            sample_qs = [str(q.get("question", "")) for q in q_list[:3] if q.get("question")] or ["什么是注意力机制？"]
            self._send(
                200,
                {
                    "strategy_used": "v1_keyword_semantic_clusterer",
                    "degraded": False,
                    "clusters": [
                        {
                            "topic_label": (body.get("known_knowledge_points") or ["核心知识点"])[0],
                            "question_count": max(1, len(q_list)),
                            "avg_confidence": 0.82,
                            "unanswered_count": 0,
                            "sample_questions": sample_qs,
                            "teaching_suggestion": "建议结合课堂实例进一步强化推导边界讲解。",
                        }
                    ],
                },
            )
            return

        if path.startswith("/v1/ops/jobs/") and path.endswith("/retries"):
            job_id = path.split("/")[4]
            with _STATE_LOCK:
                job_obj = _MOCK_STATE["jobs"].get(job_id)
                if not job_obj:
                    self._send_error(404, "JOB_NOT_FOUND", f"未找到异步任务: {job_id}")
                    return
                if job_obj.get("status") in ("queued", "running"):
                    self._send_error(409, "JOB_ALREADY_ACTIVE", f"任务 {job_id} 当前状态为 {job_obj.get('status')}，不可重复触发重试")
                    return
                if isinstance(body.get("override_payload"), dict):
                    job_obj.setdefault("payload", {}).update(body["override_payload"])
                job_obj["retry_count"] = int(job_obj.get("retry_count", 0)) + 1
                run_inline = bool(body.get("run_inline"))
                job_obj["status"] = "succeeded" if run_inline else "queued"
                job_obj["progress"] = 100 if run_inline else 0
                if run_inline:
                    job_obj["result"] = _build_mock_job_result(
                        job_obj.get("job_type", "video_chapterization"),
                        job_obj.get("course_id", "crs_mock"),
                        job_obj.get("payload") or {},
                    )
                job_obj["error_message"] = None
                job_obj["updated_at"] = _now()
                public_job = _public_job_view(job_obj)
            if not run_inline:
                timer = threading.Timer(0.15, _complete_and_dispatch_webhook, args=(job_id,))
                timer.daemon = True
                timer.start()
            self._send(202, public_job, headers={"Location": f"/v1/jobs/{job_id}"})
            return

        if path.startswith("/v1/ops/knowledge-bases/") and path.endswith("/rebuilds"):
            course_id = path.split("/")[4]
            job_id = f"job_reb_{uuid.uuid4().hex[:8]}"
            run_inline = bool(body.get("run_inline"))
            callback_url = str(body.get("callback_url") or "").strip()
            job_obj = {
                "job_id": job_id,
                "job_type": "knowledge_index_build",
                "course_id": course_id,
                "status": "succeeded" if run_inline else "queued",
                "progress": 100 if run_inline else 0,
                "retry_count": 0,
                "callback_url": callback_url,
                "payload": {"action": "full_rebuild"},
                "result": _build_mock_job_result("knowledge_index_build", course_id) if run_inline else None,
                "error_message": None,
                "duration_ms": 18 if run_inline else None,
                "created_at": _now(),
                "updated_at": _now(),
            }
            with _STATE_LOCK:
                _MOCK_STATE["jobs"][job_id] = job_obj
            if not run_inline:
                timer = threading.Timer(0.15, _complete_and_dispatch_webhook, args=(job_id,))
                timer.daemon = True
                timer.start()
            self._send(202, job_obj, headers={"Location": f"/v1/jobs/{job_id}"})
            return

        if path == "/v1/ops/feedback-samples":
            sample_id = body.get("sample_id") or f"smp_mock_{uuid.uuid4().hex[:8]}"
            sample = {
                "sample_id": sample_id,
                "course_id": body.get("course_id", "crs_mock"),
                "sample_type": body.get("sample_type", "tutor_reply"),
                "source_reason": body.get("source_reason", "student_downvote"),
                "input_text": body.get("input_text", ""),
                "model_output": body.get("model_output", ""),
                "expected_correction": body.get("expected_correction"),
                "tags": body.get("tags", []),
                "status": str(body.get("status") or "queued_for_harness_eval"),
                "created_at": _now(),
            }
            with _STATE_LOCK:
                _MOCK_STATE["feedback_samples"] = [
                    s for s in _MOCK_STATE["feedback_samples"] if s.get("sample_id") != sample_id
                ]
                _MOCK_STATE["feedback_samples"].insert(0, sample)
            self._send(201, sample)
            return

        self._send_error(404, "NOT_FOUND", f"未找到路由: {path}")


if __name__ == "__main__":
    host = os.environ.get("MOCK_HOST", "127.0.0.1")
    port = int(os.environ.get("MOCK_PORT", "8001"))
    server = ThreadingHTTPServer((host, port), ContractMockHandler)
    print(f"Contract Mock AI Server listening on http://{host}:{port}")
    server.serve_forever()
