"""
AI 运营遥测、问题样本池、角色滑动时间窗限流与运行时配置存储：
- 统一使用 `closing()` 管理 SQLite WAL 连接，杜绝连接泄漏；
- `summarize_usage` 改由 SQL 侧 `WHERE + GROUP BY` 聚合，避免全表拉入内存；
- 持久化的大模型 API Key 使用 `cryptography.Fernet` 加密落盘，不再明文存储。
"""
import base64
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
import uuid
from cryptography.fernet import Fernet, InvalidToken
from app.core.config import settings
from app.core.errors import AppError
from app.core.schemas import utc_now_iso
from app.core.text_utils import lexical_cosine_similarity
from app.core.url_safety import validate_outbound_url

logger = logging.getLogger(__name__)

_GATEWAY_FIELDS = (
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
_GATEWAY_FIELDS_SET = frozenset(_GATEWAY_FIELDS)
_SECRET_GATEWAY_FIELDS = frozenset({"openai_api_key", "dashscope_api_key"})
_FORBIDDEN_RUNTIME_FIELDS = frozenset(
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
        "host",
        "port",
    }
)


def _qa_similarity(query: str, candidate: str) -> float:
    return lexical_cosine_similarity(query, candidate, boost_substring=True)


def parse_iso_timestamp(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value or not value.strip():
        return None
    cleaned = value.strip()
    is_date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned))
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if is_date_only and end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _mask_secret(secret: str | None) -> str:
    val = (secret or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "****"
    return f"{val[:3]}****{val[-4:]}"


def _estimate_cloud_cost_usd(provider: str, total_tokens: int) -> float:
    prov = (provider or "").lower().strip()
    if any(cloud in prov for cloud in ("openai", "anthropic", "deepseek", "qwen", "cloud")):
        return round(total_tokens * 0.0000006, 6)
    return 0.0


def _build_fernet() -> Fernet:
    raw = hashlib.sha256(f"slp_ai_kv_enc:{settings.ai_ops_key}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(raw))


def _encrypt_json(obj: dict[str, Any]) -> str:
    token = _build_fernet().encrypt(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")
    return f"enc:v1:{token}"


def _decrypt_json(raw_value: str) -> tuple[dict[str, Any], bool]:
    if raw_value.startswith("enc:v1:"):
        try:
            plain = _build_fernet().decrypt(raw_value[7:].encode("ascii")).decode("utf-8")
            return json.loads(plain), True
        except (InvalidToken, ValueError):
            logger.warning("Failed to decrypt persisted provider_gateway_secrets (ops key may have changed)")
            return {}, False
    # 向后兼容存量明文配置
    try:
        return json.loads(raw_value), True
    except ValueError:
        return {}, False


class TelemetryAndConfigStore:
    def __init__(self, storage_dir: str | None = None) -> None:
        self._override_dir = storage_dir
        self._lock = threading.RLock()
        self._initialized_path: str | None = None
        self._rate_windows: dict[str, deque[float]] = {}
        self._rate_scope_path: str | None = None
        self._last_rate_sweep: float = 0.0
        self._cached_cfg_path: str | None = None
        self._cached_raw_cfg: dict[str, Any] | None = None
        self._cached_safety: tuple[bool, bool, tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]] | None = None

    def _invalidate_config_cache(self) -> None:
        self._cached_cfg_path = None
        self._cached_raw_cfg = None
        self._cached_safety = None

    def _default_runtime_config(self) -> dict[str, Any]:
        return {
            "active_provider": settings.ai_provider,
            "confidence_threshold": 0.28,
            "feature_flags": {
                "enable_v2_harness": settings.enable_v2_harness,
                "enable_v2_personalization": settings.enable_v2_personalization,
                "enable_v2_rsi": settings.enable_v2_rsi,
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
            "updated_at": utc_now_iso(),
        }

    def _db_path(self) -> Path:
        base = Path(self._override_dir or settings.data_dir)
        base.mkdir(parents=True, exist_ok=True)
        return base / "ops_telemetry.db"

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db_file = self._db_path()
        conn = sqlite3.connect(str(db_file), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with closing(conn):
            if self._initialized_path != str(db_file):
                with self._lock:
                    if self._initialized_path != str(db_file):
                        conn.execute("PRAGMA journal_mode=WAL;")
                        conn.execute("PRAGMA synchronous=NORMAL;")
                        conn.executescript(
                            """
                            CREATE TABLE IF NOT EXISTS usage_events (
                                event_id TEXT PRIMARY KEY,
                                capability TEXT NOT NULL,
                                course_id TEXT NOT NULL,
                                latency_ms INTEGER NOT NULL,
                                prompt_tokens INTEGER NOT NULL,
                                completion_tokens INTEGER NOT NULL,
                                total_tokens INTEGER NOT NULL,
                                estimated_cost_usd REAL NOT NULL,
                                provider TEXT NOT NULL,
                                degraded INTEGER NOT NULL DEFAULT 0,
                                created_at TEXT NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS idx_usage_course ON usage_events(course_id);
                            CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_events(created_at);
                            CREATE TABLE IF NOT EXISTS feedback_samples (
                                sample_id TEXT PRIMARY KEY,
                                course_id TEXT NOT NULL,
                                sample_type TEXT NOT NULL,
                                source_reason TEXT NOT NULL,
                                input_text TEXT NOT NULL,
                                model_output TEXT NOT NULL,
                                expected_correction TEXT,
                                tags_json TEXT NOT NULL,
                                status TEXT NOT NULL,
                                created_at TEXT NOT NULL
                            );
                            CREATE TABLE IF NOT EXISTS runtime_kv (
                                key TEXT PRIMARY KEY,
                                value_json TEXT NOT NULL
                            );
                            """
                        )
                        if not conn.execute("SELECT 1 FROM runtime_kv WHERE key = 'runtime_config'").fetchone():
                            conn.execute(
                                "INSERT INTO runtime_kv (key, value_json) VALUES ('runtime_config', ?)",
                                (json.dumps(self._default_runtime_config(), ensure_ascii=False),),
                            )
                        conn.commit()
                        self._initialized_path = str(db_file)
                        self._invalidate_config_cache()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def record_usage(
        self,
        *,
        capability: str,
        course_id: str,
        latency_ms: int,
        prompt_tokens: int,
        completion_tokens: int,
        provider: str,
        degraded: bool = False,
    ) -> None:
        total_tokens = prompt_tokens + completion_tokens
        est_cost_usd = _estimate_cloud_cost_usd(provider, total_tokens)
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO usage_events (
                    event_id, capability, course_id, latency_ms, prompt_tokens,
                    completion_tokens, total_tokens, estimated_cost_usd, provider, degraded, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"evt_{uuid.uuid4().hex[:12]}",
                    capability,
                    course_id,
                    latency_ms,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    est_cost_usd,
                    provider,
                    1 if degraded else 0,
                    utc_now_iso(),
                ),
            )

    def summarize_usage(
        self,
        course_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        """在 SQL 层完成时间过滤与分组聚合，避免全量拉取 usage_events 进内存。"""
        clauses: list[str] = []
        params: list[Any] = []
        if course_id:
            clauses.append("course_id = ?")
            params.append(course_id)
        start_dt = parse_iso_timestamp(start_time)
        end_dt = parse_iso_timestamp(end_time, end_of_day=True)
        if start_dt:
            clauses.append("created_at >= ?")
            params.append(start_dt.isoformat())
        if end_dt:
            clauses.append("created_at <= ?")
            params.append(end_dt.isoformat())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._conn() as conn:
            agg = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                    COALESCE(SUM(degraded), 0) AS degraded_calls
                FROM usage_events {where_sql}
                """,
                tuple(params),
            ).fetchone()
            cap_rows = conn.execute(
                f"""
                SELECT
                    capability,
                    COUNT(*) AS call_count,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM usage_events {where_sql}
                GROUP BY capability
                ORDER BY call_count DESC
                """,
                tuple(params),
            ).fetchall()

        return {
            "total_calls": int(agg["total_calls"]),
            "prompt_tokens": int(agg["prompt_tokens"]),
            "completion_tokens": int(agg["completion_tokens"]),
            "total_tokens": int(agg["total_tokens"]),
            "estimated_total_cost_usd": round(float(agg["total_cost"]), 6),
            "avg_latency_ms": round(float(agg["avg_latency_ms"]), 1),
            "degraded_calls": int(agg["degraded_calls"]),
            "by_capability": [
                {
                    "capability": r["capability"],
                    "call_count": int(r["call_count"]),
                    "total_tokens": int(r["total_tokens"]),
                    "avg_latency_ms": round(float(r["avg_latency_ms"]), 1),
                    "estimated_cost_usd": round(float(r["estimated_cost_usd"]), 6),
                }
                for r in cap_rows
            ],
        }

    def add_feedback_sample(self, payload: dict[str, Any]) -> dict[str, Any]:
        sample = {
            "sample_id": payload.get("sample_id") or f"smp_{uuid.uuid4().hex[:10]}",
            "course_id": payload.get("course_id", ""),
            "sample_type": payload.get("sample_type", "tutor_reply"),
            "source_reason": payload.get("source_reason", "student_downvote"),
            "input_text": payload.get("input_text", ""),
            "model_output": payload.get("model_output", ""),
            "expected_correction": payload.get("expected_correction"),
            "tags": payload.get("tags", []),
            "status": str(payload.get("status") or "queued_for_harness_eval"),
            "created_at": utc_now_iso(),
        }
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO feedback_samples (
                    sample_id, course_id, sample_type, source_reason, input_text,
                    model_output, expected_correction, tags_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample["sample_id"],
                    sample["course_id"],
                    sample["sample_type"],
                    sample["source_reason"],
                    sample["input_text"],
                    sample["model_output"],
                    sample["expected_correction"],
                    json.dumps(sample["tags"], ensure_ascii=False),
                    sample["status"],
                    sample["created_at"],
                ),
            )
        return sample

    def list_feedback_samples(self, course_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if course_id:
                rows = conn.execute(
                    "SELECT * FROM feedback_samples WHERE course_id = ? ORDER BY created_at DESC",
                    (course_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM feedback_samples ORDER BY created_at DESC").fetchall()
        return [
            {
                "sample_id": r["sample_id"],
                "course_id": r["course_id"],
                "sample_type": r["sample_type"],
                "source_reason": r["source_reason"],
                "input_text": r["input_text"],
                "model_output": r["model_output"],
                "expected_correction": r["expected_correction"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "status": r["status"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_feedback_sample(self, sample_id: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM feedback_samples WHERE sample_id = ?", (sample_id,))
            return cur.rowcount > 0

    def match_corrected_samples(
        self,
        course_id: str,
        question: str,
        *,
        sample_type: str = "tutor_reply",
        top_k: int = 2,
        min_similarity: float = 0.28,
    ) -> list[dict[str, Any]]:
        """检索同一课程（或全站通用）下已人工核准修正的标准 QA 参考，用于方案 A 助教纠偏注入。"""
        q = (question or "").strip()
        if not q:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT sample_id, course_id, input_text, expected_correction, created_at
                FROM feedback_samples
                WHERE sample_type = ?
                  AND (course_id = ? OR course_id IN ('', 'global'))
                  AND expected_correction IS NOT NULL
                  AND TRIM(expected_correction) != ''
                  AND status IN ('corrected', 'synced_eval')
                ORDER BY created_at DESC
                """,
                (sample_type, course_id),
            ).fetchall()

        scored: list[dict[str, Any]] = []
        for r in rows:
            score = _qa_similarity(q, r["input_text"])
            if score >= min_similarity:
                scored.append(
                    {
                        "sample_id": r["sample_id"],
                        "course_id": r["course_id"],
                        "input_text": r["input_text"],
                        "expected_correction": str(r["expected_correction"]).strip(),
                        "score": score,
                        "created_at": r["created_at"],
                    }
                )
        scored.sort(key=lambda x: (x["score"], x["created_at"]), reverse=True)
        return scored[:top_k]

    def _build_masked_model_gateway(self) -> dict[str, Any]:
        return {
            "openai_base_url": settings.openai_base_url,
            "openai_model": settings.openai_model,
            "openai_embedding_model": settings.openai_embedding_model,
            "openai_asr_model": settings.openai_asr_model,
            "openai_ocr_model": settings.openai_ocr_model,
            "has_openai_api_key": bool((settings.openai_api_key or "").strip()),
            "openai_api_key_masked": _mask_secret(settings.openai_api_key),
            "dashscope_api_base": settings.dashscope_api_base,
            "has_dashscope_api_key": bool((settings.dashscope_api_key or "").strip()),
            "dashscope_api_key_masked": _mask_secret(settings.dashscope_api_key),
            "asr_provider": settings.asr_provider,
        }

    def restore_persisted_provider_settings(self) -> None:
        with self._lock:
            with self._conn() as conn:
                cfg_row = conn.execute("SELECT value_json FROM runtime_kv WHERE key = 'runtime_config'").fetchone()
                gw_row = conn.execute("SELECT value_json FROM runtime_kv WHERE key = 'provider_gateway_secrets'").fetchone()
            if cfg_row:
                cfg = json.loads(cfg_row["value_json"])
                if cfg.get("active_provider") == "openai":
                    settings.ai_provider = cfg["active_provider"]
            if gw_row:
                gw, _ = _decrypt_json(gw_row["value_json"])
                for field in _GATEWAY_FIELDS:
                    if field in gw and gw[field] is not None:
                        val = str(gw[field])
                        if field in _SECRET_GATEWAY_FIELDS and not val.strip():
                            continue
                        if field == "asr_provider":
                            val = "dashscope"
                        setattr(settings, field, val)
            self._invalidate_config_cache()

    @staticmethod
    def _compile_safety_cache(
        cfg: dict[str, Any],
    ) -> tuple[bool, bool, tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]]:
        sf = cfg.get("safety_filter") if isinstance(cfg.get("safety_filter"), dict) else {}
        default_enabled = bool(sf.get("enabled", True)) if "enabled" in sf else True
        in_enabled = bool(sf.get("input_filter_enabled", default_enabled))
        out_enabled = bool(sf.get("output_filter_enabled", default_enabled))
        kws: list[str] = []
        patterns: list[tuple[str, re.Pattern[str]]] = []
        for raw_kw in sf.get("blocked_keywords") or []:
            kw = str(raw_kw or "").strip()
            if kw and kw not in kws:
                kws.append(kw)
        kws.sort(key=len, reverse=True)
        for kw in kws:
            patterns.append((kw, re.compile(re.escape(kw), flags=re.IGNORECASE)))
        return in_enabled, out_enabled, tuple(kws), tuple(patterns)

    def _get_cached_config_and_safety(
        self,
    ) -> tuple[dict[str, Any], tuple[bool, bool, tuple[str, ...], tuple[tuple[str, re.Pattern[str]], ...]]]:
        db_key = str(self._db_path())
        with self._lock:
            if (
                self._cached_raw_cfg is not None
                and self._cached_safety is not None
                and self._cached_cfg_path == db_key
            ):
                return self._cached_raw_cfg, self._cached_safety

            with self._conn() as conn:
                row = conn.execute("SELECT value_json FROM runtime_kv WHERE key = 'runtime_config'").fetchone()
            cfg = json.loads(row["value_json"]) if row else self._default_runtime_config()
            cfg.setdefault("active_provider", settings.ai_provider)
            cfg.setdefault("rate_limit_per_minute", {"student": 30, "teacher": 60, "admin": 120})
            safety_compiled = self._compile_safety_cache(cfg)
            self._cached_raw_cfg = cfg
            self._cached_safety = safety_compiled
            self._cached_cfg_path = db_key
            return cfg, safety_compiled

    def get_runtime_config(self) -> dict[str, Any]:
        raw_cfg, _ = self._get_cached_config_and_safety()
        cfg = copy.deepcopy(raw_cfg)
        cfg["model_gateway"] = self._build_masked_model_gateway()
        return cfg

    def get_output_blocked_keywords(self) -> tuple[bool, tuple[str, ...]]:
        _, (_in_en, out_en, kws, _patterns) = self._get_cached_config_and_safety()
        return out_en, kws

    def patch_runtime_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            pending_settings: dict[str, Any] = {}

            raw_gw = patch.get("model_gateway")
            if isinstance(raw_gw, dict):
                for raw_k in raw_gw.keys():
                    if str(raw_k) in _FORBIDDEN_RUNTIME_FIELDS:
                        raise AppError(
                            "FORBIDDEN_CONFIG_FIELD",
                            f"禁止通过运行时配置修改受保护的系统字段: {raw_k}",
                            status_code=400,
                        )
            for raw_k in patch.keys():
                if str(raw_k) in _FORBIDDEN_RUNTIME_FIELDS:
                    raise AppError(
                        "FORBIDDEN_CONFIG_FIELD",
                        f"禁止通过运行时配置修改受保护的系统字段: {raw_k}",
                        status_code=400,
                    )

            validated_rates: dict[str, int] | None = None
            if "rate_limit_per_minute" in patch and isinstance(patch["rate_limit_per_minute"], dict):
                validated_rates = {}
                for role_k, quota_v in patch["rate_limit_per_minute"].items():
                    if isinstance(quota_v, bool):
                        raise AppError("INVALID_RUNTIME_CONFIG", "rate_limit_per_minute 配额必须为正整数 (>= 1)", status_code=400)
                    try:
                        iv = int(quota_v)
                    except (TypeError, ValueError) as exc:
                        raise AppError("INVALID_RUNTIME_CONFIG", "rate_limit_per_minute 配额必须为正整数 (>= 1)", status_code=400) from exc
                    if iv < 1:
                        raise AppError("INVALID_RUNTIME_CONFIG", "rate_limit_per_minute 配额必须为正整数 (>= 1)", status_code=400)
                    validated_rates[str(role_k)] = iv

            validated_safety: dict[str, Any] | None = None
            if "safety_filter" in patch and patch["safety_filter"] is not None:
                raw_sf = patch["safety_filter"]
                if not isinstance(raw_sf, dict):
                    raise AppError("INVALID_RUNTIME_CONFIG", "safety_filter 必须为对象", status_code=400)
                validated_safety = {}
                if "enabled" in raw_sf:
                    en_val = bool(raw_sf["enabled"])
                    validated_safety["enabled"] = en_val
                    if "input_filter_enabled" not in raw_sf:
                        validated_safety["input_filter_enabled"] = en_val
                    if "output_filter_enabled" not in raw_sf:
                        validated_safety["output_filter_enabled"] = en_val
                if "input_filter_enabled" in raw_sf:
                    validated_safety["input_filter_enabled"] = bool(raw_sf["input_filter_enabled"])
                if "output_filter_enabled" in raw_sf:
                    validated_safety["output_filter_enabled"] = bool(raw_sf["output_filter_enabled"])
                if "blocked_keywords" in raw_sf:
                    kws = raw_sf["blocked_keywords"]
                    if not isinstance(kws, list) or not all(isinstance(item, str) for item in kws):
                        raise AppError("INVALID_RUNTIME_CONFIG", "safety_filter.blocked_keywords 必须为字符串数组", status_code=400)
                    validated_safety["blocked_keywords"] = [item.strip() for item in kws if item.strip()]

            with self._conn() as conn:
                row = conn.execute("SELECT value_json FROM runtime_kv WHERE key = 'runtime_config'").fetchone()
                gw_row = conn.execute("SELECT value_json FROM runtime_kv WHERE key = 'provider_gateway_secrets'").fetchone()
                cfg = json.loads(row["value_json"]) if row else self._default_runtime_config()
                gw_persisted, gw_decrypted_ok = _decrypt_json(gw_row["value_json"]) if gw_row else ({}, True)

                if "active_provider" in patch and patch["active_provider"] == "openai":
                    cfg["active_provider"] = patch["active_provider"]
                    pending_settings["ai_provider"] = patch["active_provider"]

                gw_in: dict[str, Any] = {}
                if isinstance(raw_gw, dict):
                    for k, v in raw_gw.items():
                        if k in _GATEWAY_FIELDS_SET and v is not None:
                            gw_in[k] = v
                for k in _GATEWAY_FIELDS:
                    if k in patch and patch[k] is not None:
                        gw_in[k] = patch[k]

                for url_field in ("openai_base_url", "dashscope_api_base"):
                    if url_field in gw_in and gw_in[url_field] is not None:
                        new_url = str(gw_in[url_field]).strip()
                        if new_url:
                            validate_outbound_url(new_url, allow_trusted_internal=True, skip_dns=True)

                gw_modified = False
                for k, raw_v in gw_in.items():
                    if k not in _GATEWAY_FIELDS_SET or raw_v is None:
                        continue
                    v = str(raw_v).strip()
                    if k == "asr_provider":
                        norm_asr = v.lower() or "dashscope"
                        if norm_asr != "dashscope":
                            raise AppError(
                                "UNSUPPORTED_ASR_PROVIDER",
                                f"当前仅支持阿里云百炼语音识别 (dashscope)，不支持 '{norm_asr}'。",
                                status_code=400,
                            )
                        v = norm_asr
                    if k in _SECRET_GATEWAY_FIELDS:
                        if v == "CLEAR":
                            pending_settings[k] = ""
                            gw_persisted.pop(k, None)
                            gw_modified = True
                        elif v and "****" not in v:
                            pending_settings[k] = v
                            gw_persisted[k] = v
                            gw_modified = True
                    else:
                        pending_settings[k] = v
                        gw_persisted[k] = v
                        gw_modified = True

                if gw_modified:
                    if not gw_decrypted_ok:
                        # 密钥解密失败（例如轮换 AI_OPS_KEY）时尽量保留当前运行态已加载的密钥，避免无意清空
                        for sec_field in _SECRET_GATEWAY_FIELDS:
                            if sec_field not in gw_persisted:
                                cur_val = getattr(settings, sec_field, "")
                                if cur_val:
                                    gw_persisted[sec_field] = cur_val
                    conn.execute(
                        "INSERT OR REPLACE INTO runtime_kv (key, value_json) VALUES ('provider_gateway_secrets', ?)",
                        (_encrypt_json(gw_persisted),),
                    )

                if "confidence_threshold" in patch and patch["confidence_threshold"] is not None:
                    cfg["confidence_threshold"] = float(patch["confidence_threshold"])
                if "feature_flags" in patch and isinstance(patch["feature_flags"], dict):
                    cfg.setdefault("feature_flags", {}).update(patch["feature_flags"])
                if validated_safety is not None:
                    cfg.setdefault("safety_filter", {}).update(validated_safety)
                if validated_rates is not None:
                    cfg.setdefault("rate_limit_per_minute", {}).update(validated_rates)
                cfg["updated_at"] = utc_now_iso()
                conn.execute(
                    "INSERT OR REPLACE INTO runtime_kv (key, value_json) VALUES ('runtime_config', ?)",
                    (json.dumps(cfg, ensure_ascii=False),),
                )

            # 仅在 SQLite 事务成功提交后再应用内存 settings 变更并刷新缓存
            for attr_name, attr_val in pending_settings.items():
                setattr(settings, attr_name, attr_val)
            self._invalidate_config_cache()

            result = copy.deepcopy(cfg)
            result["model_gateway"] = self._build_masked_model_gateway()
            return result

    def check_safety_violation(self, text: str, *, direction: str = "input") -> str | None:
        if not text:
            return None
        _, (in_enabled, out_enabled, kws, _patterns) = self._get_cached_config_and_safety()
        enabled = in_enabled if direction == "input" else out_enabled
        if not enabled or not kws:
            return None
        lowered = text.lower()
        for kw in kws:
            if kw.lower() in lowered:
                return kw
        return None

    def sanitize_output_text(self, text: str) -> tuple[str, list[str]]:
        if not text:
            return text, []
        _, (_in_enabled, out_enabled, _kws, patterns) = self._get_cached_config_and_safety()
        if not out_enabled or not patterns:
            return text, []

        sanitized = text
        matched: list[str] = []
        for kw, pattern in patterns:
            if pattern.search(sanitized):
                matched.append(kw)
                sanitized = pattern.sub("***", sanitized)
        return sanitized, matched

    def check_rate_limit(self, caller_role: str | None, caller_id: str | None) -> bool:
        cid = (caller_id or "").strip() or "_anonymous"

        role = (caller_role or "student").lower().strip() or "student"
        raw_cfg, _ = self._get_cached_config_and_safety()
        limits = raw_cfg.get("rate_limit_per_minute") or {}
        quota = int(limits.get(role, limits.get("student", 30)))

        db_key = str(self._db_path())
        now_mono = time.monotonic()
        cutoff = now_mono - 60.0

        with self._lock:
            if self._rate_scope_path != db_key:
                self._rate_windows.clear()
                self._rate_scope_path = db_key
                self._last_rate_sweep = now_mono

            if len(self._rate_windows) > 128 or (now_mono - self._last_rate_sweep) >= 60.0:
                expired_keys: list[str] = []
                for key, dq in self._rate_windows.items():
                    while dq and dq[0] <= cutoff:
                        dq.popleft()
                    if not dq:
                        expired_keys.append(key)
                for key in expired_keys:
                    self._rate_windows.pop(key, None)
                self._last_rate_sweep = now_mono

            bucket_key = f"{role}:{cid}"
            win = self._rate_windows.get(bucket_key)
            if win is not None:
                while win and win[0] <= cutoff:
                    win.popleft()
                if not win:
                    self._rate_windows.pop(bucket_key, None)
                    win = None

            if quota <= 0 or (win is not None and len(win) >= quota):
                raise AppError("RATE_LIMIT_EXCEEDED", "已超出当前角色每分钟 AI 调用配额", status_code=429)

            if win is None:
                win = deque()
                self._rate_windows[bucket_key] = win
            win.append(now_mono)
            return True


telemetry_store = TelemetryAndConfigStore()
