from pathlib import Path
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_DEFAULTS = {
    "",
    "dev-service-key-change-in-prod",
    "dev-ops-key-change-in-prod",
    "dev-webhook-hmac-secret-change-in-prod",
    "changeme",
}


class AiServiceSettings(BaseSettings):
    """
    AI 助教服务生产级配置中心。
    - `APP_ENV=production` 时强制校验跨服务鉴权密钥与 Webhook 签名密钥强度，杜绝弱口令上线；
    - 配置了云端大模型 Key 时启用「Qdrant 稠密向量 + 稀疏词法双路检索」与「云端推理/ASR」；
    - 未配置外部 Key 且开启 `ALLOW_LOCAL_FALLBACK=true` 时可回退「本地 Faster-Whisper + 特征哈希混合检索」；生产默认严格要求配置外部大模型 Key。
    """

    app_env: Literal["development", "staging", "production"] = "production"
    service_name: str = "smart-learning-ai-tutor-service"
    version: str = "1.0.0"
    host: str = "0.0.0.0"
    port: int = 8001

    # 跨服务双平面独立鉴权密钥 + Webhook HMAC-SHA256 签名密钥
    ai_service_key: str = "dev-service-key-change-in-prod"
    ai_ops_key: str = "dev-ops-key-change-in-prod"
    webhook_signing_secret: str = "dev-webhook-hmac-secret-change-in-prod"

    # 文本与向量模型提供方：默认使用阿里云百炼 (DashScope OpenAI 兼容协议)
    ai_provider: str = "openai"
    # 是否允许在未配置外部大模型 API Key 时回退到本地模板生成（仅用于自动化测试/离线基准评估）
    allow_local_fallback: bool = False
    openai_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    openai_api_key: str = ""
    openai_model: str = "qwen-plus"
    openai_embedding_model: str = "text-embedding-v4"
    openai_asr_model: str = "paraformer-v2"
    openai_ocr_model: str = "qwen-vl-ocr"
    dashscope_api_base: str = "https://dashscope.aliyuncs.com"
    dashscope_api_key: str = ""
    dashscope_asr_timeout_seconds: float = 300.0

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_embedding_model: str = "text-embedding-004"
    llm_timeout_seconds: float = 30.0

    # 可选 Qdrant HTTP 向量检索后端配置（未配置时默认使用嵌入式本地 Qdrant 稠密向量 + 稀疏词法双路混合检索）
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_collection_prefix: str = "slp_kb"

    # 视频语音识别 (ASR) 策略：默认使用阿里云百炼 Paraformer-v2 云端语音识别（无需本地 GPU）
    asr_provider: str = "dashscope"
    whisper_model_size: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    hf_endpoint: str = "https://hf-mirror.com"

    # 异步长任务最大并发 Worker 数（防止多路长视频同时转写耗尽 CPU/GPU 显存）
    max_concurrent_jobs: int = 2

    # 出站 URL SSRF 防护与媒体流下载大小上限配置
    allowed_internal_hosts: str = "platform-backend,127.0.0.1:8000,localhost:8000,testserver"
    max_media_download_mb: int = 10240

    # AI 服务独占持久化目录（SQLite WAL 向量切片库、任务队列库、遥测库与模型缓存）
    data_dir: str = str(Path(__file__).resolve().parents[2] / ".ai_runtime_data")

    # V2 模块灰度开关初始默认值
    enable_v2_harness: bool = False
    enable_v2_personalization: bool = False
    enable_v2_rsi: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def validate_production_security(self) -> None:
        if self.app_env != "production":
            return
        weak_fields: list[str] = []
        for field_name, val in (
            ("AI_SERVICE_KEY", self.ai_service_key),
            ("AI_OPS_KEY", self.ai_ops_key),
            ("WEBHOOK_SIGNING_SECRET", self.webhook_signing_secret),
        ):
            if val in _INSECURE_DEFAULTS or len(val) < 24:
                weak_fields.append(field_name)
        if self.ai_service_key == self.ai_ops_key:
            weak_fields.append("AI_SERVICE_KEY != AI_OPS_KEY (业务密钥与运营密钥必须物理分离)")
        if weak_fields:
            raise RuntimeError(
                f"[SECURITY_FATAL] 生产环境 (APP_ENV=production) 检测到未配置或过弱的安全密钥: {', '.join(weak_fields)}。"
                "请先运行 `python scripts/init-prod-env.py` 生成高强度商业部署密钥！"
            )


settings = AiServiceSettings()
