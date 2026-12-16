from pathlib import Path
import pytest
import sys
from fastapi.testclient import TestClient

AI_ROOT = Path(__file__).resolve().parents[1] / "ai-tutor-service"
if str(AI_ROOT) not in sys.path:
    sys.path.insert(0, str(AI_ROOT))

PROD_SVC_KEY = "aisvc_commercial_test_key_0123456789abcdef"
PROD_OPS_KEY = "aiops_commercial_test_key_0123456789abcdef"
PROD_WH_SECRET = "whsec_commercial_test_key_0123456789abcdef"

SERVICE_HEADERS = {"X-Service-Key": PROD_SVC_KEY, "X-Request-ID": "req_test_ai_001"}
OPS_HEADERS = {"X-Ops-Key": PROD_OPS_KEY, "X-Request-ID": "req_test_ops_001"}


def _build_prod_ai_app(tmp_path: Path, *, configure_api_key: bool = True):
    from app.core.config import settings
    from app.main import create_app
    from app.services.vector_store import CourseKnowledgeStore

    settings.app_env = "production"
    settings.ai_service_key = PROD_SVC_KEY
    settings.ai_ops_key = PROD_OPS_KEY
    settings.webhook_signing_secret = PROD_WH_SECRET
    settings.ai_provider = "openai"
    settings.openai_api_key = "sk-test-offline-mock-key" if configure_api_key else ""
    settings.dashscope_api_key = ""
    settings.gemini_api_key = ""
    settings.asr_provider = "local_whisper"
    settings.data_dir = str(tmp_path / "ai_prod_runtime")

    return create_app(), CourseKnowledgeStore


def test_production_security_fail_fast():
    from app.core.config import AiServiceSettings

    # 默认弱密钥在 production 模式下必须拒绝启动（屏蔽本地 .env 以测试纯默认值）
    insecure_cfg = AiServiceSettings(app_env="production", _env_file=None)
    with pytest.raises(RuntimeError, match="SECURITY_FATAL"):
        insecure_cfg.validate_production_security()

    # 业务密钥与运营密钥相同时必须拒绝启动
    same_key_cfg = AiServiceSettings(
        app_env="production",
        _env_file=None,
        ai_service_key="identical_long_secret_key_0123456789",
        ai_ops_key="identical_long_secret_key_0123456789",
        webhook_signing_secret=PROD_WH_SECRET,
    )
    with pytest.raises(RuntimeError, match="SECURITY_FATAL"):
        same_key_cfg.validate_production_security()


def test_dual_channel_auth_isolation(tmp_path: Path):
    ai_app, _ = _build_prod_ai_app(tmp_path)
    with TestClient(ai_app) as client:
        # 缺少密钥返回 401 标准错误信封
        r1 = client.post("/v1/tutor/replies", json={"course_id": "c1", "question": "什么是注意力机制？"})
        assert r1.status_code == 401
        assert r1.json()["error"]["code"] == "INVALID_SERVICE_KEY"

        # 业务密钥不能越权访问 /v1/ops 治理接口
        r2 = client.get("/v1/ops/health", headers=SERVICE_HEADERS)
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "INVALID_OPS_KEY"

        # 正确运营密钥访问成功且原样透传 X-Request-ID
        r3 = client.get("/v1/ops/health", headers=OPS_HEADERS)
        assert r3.status_code == 200
        assert r3.headers["X-Request-ID"] == "req_test_ops_001"
        assert r3.json()["data"]["status"] == "healthy"


def test_full_ai_capabilities_sqlite_persistence_and_ops_governance(tmp_path: Path):
    ai_app, CourseKnowledgeStore = _build_prod_ai_app(tmp_path)
    with TestClient(ai_app) as client:
        course_id = "crs_pytest_dl"

        # 1. 文档入库（写入 SQLite WAL 混合检索引擎）
        up = client.put(
            f"/v1/knowledge-bases/{course_id}/documents/doc_attn",
            headers=SERVICE_HEADERS,
            json={
                "title": "Transformer 自注意力机制讲义",
                "source_type": "document",
                "content": "缩放点积注意力通过 Query 与 Key 的点积除以根号 dk，再经 Softmax 加权 Value，有效缓解梯度消失。",
                "metadata": {"file_format": "markdown"},
            },
        )
        assert up.status_code == 200
        assert up.json()["data"]["status"] == "ready"

        # 验证重启后 SQLite WAL 持久化不丢失
        reopened_store = CourseKnowledgeStore()
        assert len(reopened_store.search(course_id=course_id, query="缩放点积注意力", top_k=2)) >= 1

        # 2. 异步视频章节化任务（测试幂等键与 Location 头）
        idem_headers = {**SERVICE_HEADERS, "Idempotency-Key": "idem_vid_001"}
        j1 = client.post(
            "/v1/jobs",
            headers=idem_headers,
            json={
                "job_type": "video_chapterization",
                "course_id": course_id,
                "run_inline": True,
                "payload": {
                    "video_id": "vid_01",
                    "video_title": "自注意力机制推导",
                    "duration_sec": 360,
                    "raw_transcript_text": "首先我们回顾序列建模瓶颈。接着推导缩放点积注意力公式除以根号dk的原因。最后对比多头注意力并行子空间表示。",
                },
            },
        )
        assert j1.status_code == 202
        assert j1.headers["Location"].startswith("/v1/jobs/job_")
        job_id = j1.json()["data"]["job_id"]
        assert j1.json()["data"]["status"] == "succeeded"
        assert len(j1.json()["data"]["result"]["chapters"]) >= 2

        # 重复提交相同 Idempotency-Key 返回同一个 job_id
        j_dup = client.post(
            "/v1/jobs",
            headers=idem_headers,
            json={"job_type": "video_chapterization", "course_id": course_id, "run_inline": True, "payload": {}},
        )
        assert j_dup.json()["data"]["job_id"] == job_id

        # 3. RAG 助教问答（高置信度带引用出处 + 边看边问上下文）
        qa = client.post(
            "/v1/tutor/replies",
            headers=SERVICE_HEADERS,
            json={
                "course_id": course_id,
                "question": "缩放点积注意力为什么要除以根号 dk？",
                "video_context": {"video_id": "vid_01", "chapter_title": "缩放点积注意力", "timestamp_sec": 125},
            },
        )
        assert qa.status_code == 200
        qa_data = qa.json()["data"]
        assert qa_data["needs_teacher_review"] is False
        assert len(qa_data["citations"]) >= 1

        # 3b. SSE 流式问答接口验证（delta 增量 + done 完整引用元数据）
        stream_resp = client.post(
            "/v1/tutor/replies/stream",
            headers=SERVICE_HEADERS,
            json={"course_id": course_id, "question": "缩放点积注意力为什么要除以根号 dk？"},
        )
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers.get("content-type", "")
        assert "event: delta" in stream_resp.text and "event: done" in stream_resp.text

        # 4. 超纲无关问题自动触发 needs_teacher_review=True
        low_qa = client.post(
            "/v1/tutor/replies",
            headers=SERVICE_HEADERS,
            json={
                "course_id": course_id,
                "question": "量子色动力学中的夸克禁闭拉格朗日量如何重整化？",
            },
        )
        assert low_qa.status_code == 200
        assert low_qa.json()["data"]["needs_teacher_review"] is True

        # 5. 个性化薄弱点测验生成
        quiz = client.post(
            "/v1/assessments/generations",
            headers=SERVICE_HEADERS,
            json={
                "course_id": course_id,
                "mode": "personalized_diagnostic",
                "scope": {"count": 3, "difficulty": "mixed"},
                "learner_profile": {"weak_knowledge_points": ["缩放点积注意力", "Softmax 梯度"]},
            },
        )
        assert quiz.status_code == 200
        assert len(quiz.json()["data"]["questions"]) == 3

        # 6. 真实不可达媒体流触发任务失败 -> 运营接口修正参数一键重试恢复
        failed_job = client.post(
            "/v1/jobs",
            headers=SERVICE_HEADERS,
            json={
                "job_type": "video_chapterization",
                "course_id": course_id,
                "run_inline": True,
                "payload": {
                    "video_id": "vid_unreachable",
                    "video_title": "网络异常测试视频",
                    "media_url": "http://127.0.0.1:9/nonexistent_lecture.mp4",
                },
            },
        )
        failed_id = failed_job.json()["data"]["job_id"]
        assert failed_job.json()["data"]["status"] == "failed"
        assert failed_job.json()["data"]["error_message"]

        retried = client.post(
            f"/v1/ops/jobs/{failed_id}/retries",
            headers=OPS_HEADERS,
            json={
                "run_inline": True,
                "override_payload": {
                    "media_url": "",
                    "raw_transcript_text": "修复存储地址后补充完整字幕转写稿，成功完成章节结构化切分。",
                },
            },
        )
        assert retried.status_code == 202
        assert retried.json()["data"]["status"] == "succeeded"
        assert retried.json()["data"]["retry_count"] == 1

        # 7. 运营指标、问题样本回传、方案 A 助教实时纠偏生效与删除清理
        smp = client.post(
            "/v1/ops/feedback-samples",
            headers=OPS_HEADERS,
            json={
                "course_id": course_id,
                "sample_type": "tutor_reply",
                "source_reason": "student_downvote",
                "input_text": "注意力复杂度是多少？",
                "model_output": "回答不够精确",
                "expected_correction": "自注意力机制的时间与空间复杂度为 O(n^2·d)，其中 n 为序列长度。",
                "status": "synced_eval",
            },
        )
        assert smp.status_code == 201
        smp_id = smp.json()["data"]["sample_id"]

        corrected_qa = client.post(
            "/v1/tutor/replies",
            headers=SERVICE_HEADERS,
            json={"course_id": course_id, "question": "请问注意力复杂度是多少？"},
        )
        assert corrected_qa.status_code == 200
        qa_data = corrected_qa.json()["data"]
        assert qa_data["needs_teacher_review"] is False
        assert "O(n^2" in qa_data["answer"]
        assert any(c.get("source_type") == "correction" for c in qa_data["citations"])

        del_smp = client.delete(f"/v1/ops/feedback-samples/{smp_id}", headers=OPS_HEADERS)
        assert del_smp.status_code == 200
        assert del_smp.json()["data"]["deleted"] is True

        usage = client.get("/v1/ops/metrics/usage", headers=OPS_HEADERS)
        assert usage.status_code == 200
        assert usage.json()["data"]["total_calls"] >= 3


def test_missing_api_key_returns_explicit_error_without_fake_content(tmp_path: Path):
    ai_app, _ = _build_prod_ai_app(tmp_path, configure_api_key=False)
    with TestClient(ai_app) as client:
        # 1. AI 助教问答同步/流式接口直接返回 AI_API_NOT_CONFIGURED
        qa = client.post(
            "/v1/tutor/replies",
            headers=SERVICE_HEADERS,
            json={"course_id": "c_no_key", "question": "什么是注意力机制？"},
        )
        assert qa.status_code == 400
        assert qa.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        stream_qa = client.post(
            "/v1/tutor/replies/stream",
            headers=SERVICE_HEADERS,
            json={"course_id": "c_no_key", "question": "什么是注意力机制？"},
        )
        assert stream_qa.status_code == 400
        assert stream_qa.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 2. 单章节重生成直接报错而非合成模板
        regen = client.post(
            "/v1/chapters/regenerations",
            headers=SERVICE_HEADERS,
            json={"course_id": "c_no_key", "video_id": "v1", "start_sec": 0, "end_sec": 60},
        )
        assert regen.status_code == 400
        assert regen.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 3. 智能出题直接报错
        quiz = client.post(
            "/v1/assessments/generations",
            headers=SERVICE_HEADERS,
            json={"course_id": "c_no_key", "mode": "chapter_practice", "scope": {"count": 2}},
        )
        assert quiz.status_code == 400
        assert quiz.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 4. 视频章节化任务直接失败并记录明确错误，不伪造“背景与问题定义”等无关内容
        job = client.post(
            "/v1/jobs",
            headers=SERVICE_HEADERS,
            json={
                "job_type": "video_chapterization",
                "course_id": "c_no_key",
                "run_inline": True,
                "payload": {"video_id": "v_no_key", "video_title": "1727079157021", "duration_sec": 120},
            },
        )
        assert job.status_code == 202
        job_data = job.json()["data"]
        assert job_data["status"] == "failed"
        assert "API Key" in (job_data.get("error_message") or "")
        assert job_data.get("result") is None


def test_dashscope_paraformer_v2_asr_pipeline(tmp_path: Path):
    import asyncio
    import io
    import wave
    import httpx
    from app.core.config import settings
    from app.core.errors import AppError
    from app.providers.asr_provider import CascadingAsrClient

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * 16000)
    wav_bytes = buf.getvalue()

    seen_calls: list[tuple[str, str, dict[str, str]]] = []
    poll_count = 0

    def media_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=wav_bytes)

    def dashscope_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        url = str(request.url)
        seen_calls.append((request.method, url, dict(request.headers)))

        if request.method == "GET" and "/api/v1/uploads" in url:
            assert "/api/v1/api/v1" not in url
            assert "model=paraformer-v2" in url
            return httpx.Response(
                200,
                json={
                    "data": {
                        "upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com",
                        "upload_dir": "dashscope-instant/uid_test/2026-12-15/01",
                        "oss_access_key_id": "ak_test",
                        "policy": "policy_test",
                        "signature": "sig_test",
                        "x_oss_object_acl": "private",
                        "x_oss_forbid_overwrite": "true",
                    }
                },
            )
        if request.method == "POST" and "oss-cn-beijing.aliyuncs.com" in url:
            form_body = request.read().decode("utf-8", errors="ignore")
            assert 'name="x-oss-object-acl"' in form_body
            assert 'name="x-oss-forbid-overwrite"' in form_body
            assert "dashscope-instant/uid_test/2026-12-15/01/" in form_body
            return httpx.Response(200)
        if request.method == "POST" and "/api/v1/services/audio/asr/transcription" in url:
            assert "/api/v1/api/v1" not in url
            assert request.headers.get("x-dashscope-async") == "enable"
            assert request.headers.get("x-dashscope-ossresolveresource") is None
            assert request.headers.get("x-dashscope-ossresourceresolve") == "enable"
            body = request.read().decode("utf-8")
            assert '"model": "paraformer-v2"' in body or '"model":"paraformer-v2"' in body
            assert "oss://dashscope-instant/uid_test/2026-12-15/01/" in body
            assert "oss://dashscope-file-mgr/" not in body
            assert "oss://dashscope-instant/dashscope-instant/" not in body
            return httpx.Response(200, json={"output": {"task_id": "ds_task_001"}})
        if request.method == "GET" and "/api/v1/tasks/ds_task_001" in url:
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"output": {"task_status": "RUNNING"}})
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": "https://dashscope-result.example.com/result.json",
                            }
                        ],
                    }
                },
            )
        if request.method == "GET" and "dashscope-result.example.com" in url:
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {
                            "channel_id": 0,
                            "text": "欢迎来到智能学习平台。本节讲解注意力机制。",
                            "sentences": [
                                {"begin_time": 200, "end_time": 3400, "text": "欢迎来到智能学习平台。"},
                                {"begin_time": 3500, "end_time": 8200, "text": "本节讲解注意力机制。"},
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404, text=f"unexpected call: {request.method} {url}")

    old_vals = (
        settings.data_dir,
        settings.asr_provider,
        settings.openai_api_key,
        settings.dashscope_api_key,
        settings.dashscope_api_base,
        settings.openai_asr_model,
    )
    try:
        settings.data_dir = str(tmp_path / "ai_ds_test")
        settings.asr_provider = "dashscope"
        settings.openai_api_key = ""
        settings.dashscope_api_key = ""
        settings.dashscope_api_base = "https://dashscope.aliyuncs.com/api/v1"
        settings.openai_asr_model = "whisper-1"

        client = CascadingAsrClient()
        client.set_media_transport(httpx.MockTransport(media_handler))
        client.set_dashscope_transport(httpx.MockTransport(dashscope_handler))

        with pytest.raises(AppError) as missing_exc:
            asyncio.run(client.transcribe_from_url("http://mock.local/audio.wav"))
        assert missing_exc.value.code == "AI_API_NOT_CONFIGURED"

        settings.openai_api_key = "sk-dashscope-test-key"
        res = asyncio.run(client.transcribe_from_url("http://mock.local/audio.wav"))
        assert res.provider_used == "dashscope_paraformer-v2"
        assert res.degraded is False
        assert res.segments == [
            {"start_sec": 0, "end_sec": 3, "text": "欢迎来到智能学习平台。"},
            {"start_sec": 3, "end_sec": 8, "text": "本节讲解注意力机制。"},
        ]
        assert poll_count == 2
        assert len(seen_calls) == 6
    finally:
        (
            settings.data_dir,
            settings.asr_provider,
            settings.openai_api_key,
            settings.dashscope_api_key,
            settings.dashscope_api_base,
            settings.openai_asr_model,
        ) = old_vals


def test_v1_dashscope_config_streaming_metadata_and_diagnostic_profile(tmp_path: Path):
    import json

    ai_app, CourseKnowledgeStore = _build_prod_ai_app(tmp_path, configure_api_key=True)
    with TestClient(ai_app) as client:
        # 1. 热配置持久化并脱敏返回 dashscope_api_base 与 dashscope_api_key
        patch_cfg = client.patch(
            "/v1/ops/runtime-config",
            headers=OPS_HEADERS,
            json={
                "model_gateway": {
                    "asr_provider": "gemini",
                    "dashscope_api_base": "https://dashscope.aliyuncs.com/api/v1",
                    "dashscope_api_key": "sk-dashscope-secret-9876",
                }
            },
        )
        assert patch_cfg.status_code == 200
        cfg_data = client.get("/v1/ops/runtime-config", headers=OPS_HEADERS).json()["data"]
        gw = cfg_data["model_gateway"]
        assert gw["asr_provider"] == "dashscope"
        assert gw["dashscope_api_base"] == "https://dashscope.aliyuncs.com/api/v1"
        assert gw["has_dashscope_api_key"] is True
        assert "9876" in gw["dashscope_api_key_masked"] and "sk-dashscope-secret" not in gw["dashscope_api_key_masked"]

        # 2. 长讲义多切片入库与流式问答 degraded/citations 元数据检查
        course_id = "c_v1_extra_01"
        long_paragraphs = "\n\n".join(
            [
                f"第 {i} 节：反向传播算法通过链式法则逐层计算损失函数对各层权重的梯度，其中第 {i} 层梯度需要保留中间激活值。"
                for i in range(1, 28)
            ]
        )
        ing = client.put(
            f"/v1/knowledge-bases/{course_id}/documents/doc_bp_long",
            headers=SERVICE_HEADERS,
            json={
                "title": "反向传播与链式法则长讲义",
                "content": long_paragraphs,
                "source_type": "document",
                "metadata": {"file_format": "markdown"},
            },
        )
        assert ing.status_code == 200
        assert ing.json()["data"]["status"] == "ready"
        assert len(CourseKnowledgeStore().list_course_chunks(course_id)) >= 5

        stream_resp = client.post(
            "/v1/tutor/replies/stream",
            headers=SERVICE_HEADERS,
            json={"course_id": course_id, "question": "反向传播为什么需要链式法则？"},
        )
        assert stream_resp.status_code == 200
        assert "event: done" in stream_resp.text
        done_lines = [line[6:] for line in stream_resp.text.splitlines() if line.startswith("data: ") and '"degraded"' in line]
        assert len(done_lines) >= 1
        done_payload = json.loads(done_lines[-1])
        done_data = done_payload.get("data", done_payload)
        assert done_data["degraded"] is False
        assert len(done_data["citations"]) >= 1

        # 3. 个性化薄弱点测验注入 mastery_by_topic (<0.7) 与 recent_asked_questions
        diag = client.post(
            "/v1/assessments/generations",
            headers=SERVICE_HEADERS,
            json={
                "course_id": course_id,
                "mode": "personalized_diagnostic",
                "scope": {"count": 2, "difficulty": "medium"},
                "learner_profile": {
                    "weak_knowledge_points": [],
                    "mastery_by_topic": {"反向传播": 0.42, "梯度消失": 0.91},
                    "recent_asked_questions": ["如何推导链式法则？"],
                },
            },
        )
        assert diag.status_code == 200
        assert len(diag.json()["data"]["questions"]) == 2


def test_llm_complete_json_uses_extended_timeout_without_retry(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import litellm
    from app.core.config import settings
    from app.providers.llm_provider import LlmProviderClient

    seen_calls: list[dict] = []

    async def fake_acompletion(**kwargs):
        seen_calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='[{"ok": true}]'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    old_vals = (settings.ai_provider, settings.openai_api_key, settings.llm_timeout_seconds)
    try:
        settings.ai_provider = "openai"
        settings.openai_api_key = "sk-test-timeout-check"
        settings.llm_timeout_seconds = 30.0

        client = LlmProviderClient()
        parsed, _res = asyncio.run(client.complete_json("sys", "usr"))
        assert parsed == [{"ok": True}]
        assert len(seen_calls) == 1
        assert seen_calls[0]["timeout"] >= 300.0
        assert seen_calls[0]["num_retries"] == 0
    finally:
        settings.ai_provider, settings.openai_api_key, settings.llm_timeout_seconds = old_vals


def test_rag_deduplicates_citations_from_same_source():
    from app.strategies.v1_default.rag_engine import V1CourseRagEngine

    engine = V1CourseRagEngine()
    hits = [
        {
            "chunk_id": "doc1#0",
            "source_type": "document",
            "source_id": "doc_1",
            "title": "第一章讲义",
            "snippet": "第一段内容",
            "score": 0.91,
        },
        {
            "chunk_id": "doc1#1",
            "source_type": "document",
            "source_id": "doc_1",
            "title": "第一章讲义",
            "snippet": "第二段内容",
            "score": 0.85,
        },
        {
            "chunk_id": "vid1#0",
            "source_type": "video_transcript",
            "source_id": "vid_1_ch1",
            "title": "第一讲 - 注意力",
            "snippet": "视频切片A",
            "video_id": "vid_1",
            "chapter_id": "ch_1",
            "timestamp_sec": 120,
            "score": 0.82,
        },
        {
            "chunk_id": "vid1#1",
            "source_type": "video_transcript",
            "source_id": "vid_1_ch1",
            "title": "第一讲 - 注意力",
            "snippet": "视频切片B",
            "video_id": "vid_1",
            "chapter_id": "ch_1",
            "timestamp_sec": 120,
            "score": 0.78,
        },
        {
            "chunk_id": "vid1#2",
            "source_type": "video_transcript",
            "source_id": "vid_1_ch2",
            "title": "第一讲 - 多头注意力",
            "snippet": "不同时间段切片",
            "video_id": "vid_1",
            "chapter_id": "ch_2",
            "timestamp_sec": 240,
            "score": 0.74,
        },
    ]
    prepared = engine._prepare_rag_prompts(
        question="注意力机制原理是什么？",
        tone="encouraging_academic",
        history_block="",
        hits=hits,
        top_score=0.91,
        threshold=0.28,
        corrected_refs=[],
    )
    assert "第二段内容" in prepared["usr_prompt"]
    assert len(prepared["citations"]) == 3
    assert [c["snippet"] for c in prepared["citations"]] == ["第一段内容", "视频切片A", "不同时间段切片"]


def test_personalized_quiz_requires_learning_history_without_fallback(tmp_path: Path):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai-tutor-service"))
    from fastapi.testclient import TestClient
    from app.core.config import settings
    from app.main import app as ai_app

    old_dir, old_provider = settings.data_dir, settings.ai_provider
    settings.data_dir = str(tmp_path)
    settings.ai_provider = "local"
    try:
        with TestClient(ai_app) as client:
            res_empty = client.post(
                "/v1/assessments/generations",
                headers={"X-Service-Key": settings.ai_service_key},
                json={"course_id": "crs_empty", "mode": "personalized_diagnostic", "scope": {"count": 3}, "learner_profile": {}},
            )
            assert res_empty.status_code == 400
            assert res_empty.json()["error"]["message"] == "请进行课程学习"
    finally:
        settings.data_dir, settings.ai_provider = old_dir, old_provider


def test_rag_chained_followup_keeps_topic_anchor(monkeypatch):
    import asyncio
    from app.strategies.v1_default import rag_engine as mod

    seen_queries: list[str] = []

    async def fake_search_async(course_id, query, top_k=3, chapter_id=None, video_id=None):
        seen_queries.append(query)
        return []

    monkeypatch.setattr(mod.knowledge_store, "search_async", fake_search_async)
    engine = mod.V1CourseRagEngine()
    history = [
        {"role": "user", "content": "什么是 PagedAttention 的显存分页机制？"},
        {"role": "assistant", "content": "它把 KV Cache 切分成固定大小物理块并按页表映射。"},
        {"role": "user", "content": "用更通俗的方式讲一遍"},
        {"role": "assistant", "content": "就像租房按小单间切块分配，不用整套连续大房子。"},
    ]
    asyncio.run(
        engine._retrieve_context_hits(
            course_id="crs_test",
            question="举个例子",
            history_turns=history,
            video_ctx=None,
        )
    )
    assert len(seen_queries) == 2
    assert "PagedAttention" in seen_queries[0]
    assert "举个例子" in seen_queries[0]
    assert "PagedAttention" in seen_queries[1]


def test_recommender_matches_spoken_questions_via_lexical_and_dense_similarity(monkeypatch):
    import asyncio
    from app.strategies.v1_default import recommender as mod

    rec = mod.V1RuleSimilarityRecommender()
    candidates = [
        {
            "item_id": "ch_unrelated",
            "item_type": "chapter",
            "course_id": "crs_1",
            "title": "第 1 讲：并发数据加载器设计",
            "summary": "多线程异步队列预处理输入样本",
            "knowledge_points": ["DataLoader", "流水线并发"],
        },
        {
            "item_id": "ch_paged",
            "item_type": "chapter",
            "course_id": "crs_1",
            "title": "第 2 讲：KV Cache 推理显存优化",
            "summary": "剖析自回归解码中的显存碎片成因与 PagedAttention 分页机制",
            "knowledge_points": ["KV Cache", "PagedAttention"],
        },
    ]

    # 1. 无向量 API 配置时：通过中英文分词余弦相似度准确识别整句口语提问对应的章节
    monkeypatch.setattr(mod.embedding_client, "_resolve_litellm_embedding_kwargs", lambda: None)
    res_lex = asyncio.run(
        rec.recommend(
            {
                "course_id": "crs_1",
                "candidate_items": candidates,
                "learner_history": {
                    "completed_item_ids": [],
                    "weak_knowledge_points": [],
                    "recent_asked_topics": ["老师，能详细解释一下为什么显存碎片要用分页缓存解决吗？"],
                },
                "top_k": 2,
            }
        )
    )
    assert res_lex["items"][0]["chapter_id"] if res_lex["items"][0].get("chapter_id") else res_lex["items"][0]["item_id"] == "ch_paged"
    assert res_lex["items"][0]["item_id"] == "ch_paged"
    assert res_lex["items"][0]["priority_tag"] == "疑问延伸"
    assert res_lex["items"][0]["score"] > res_lex["items"][1]["score"]

    # 2. 配置了向量嵌入时：即使完全同义改写（零重叠词），也可通过稠密向量余弦相似度命中
    monkeypatch.setattr(mod.embedding_client, "_resolve_litellm_embedding_kwargs", lambda: {"model": "text-embedding-v4"})

    async def fake_embed(texts):
        vecs = []
        for t in texts:
            if "显卡空间不够用" in t or "PagedAttention" in t:
                vecs.append([0.98, 0.12])
            else:
                vecs.append([0.05, 0.99])
        return vecs, False

    monkeypatch.setattr(mod.embedding_client, "embed_texts_with_status_async", fake_embed)
    res_dense = asyncio.run(
        rec.recommend(
            {
                "course_id": "crs_1",
                "candidate_items": candidates,
                "learner_history": {
                    "completed_item_ids": [],
                    "weak_knowledge_points": [],
                    "recent_asked_topics": ["显卡空间不够用怎么解决？"],
                },
                "top_k": 2,
            }
        )
    )
    assert res_dense["items"][0]["item_id"] == "ch_paged"
    assert res_dense["items"][0]["priority_tag"] == "疑问延伸"
    assert res_dense["items"][0]["score"] > res_dense["items"][1]["score"]


def test_question_clusterer_strips_meta_wrappers_and_merges_followups(monkeypatch):
    import asyncio
    from app.strategies.v1_default import question_clusterer as mod

    clusterer = mod.V1QuestionHotspotClusterer()
    monkeypatch.setattr(mod.llm_client, "_resolve_litellm_params", lambda: None)

    res = asyncio.run(
        clusterer.cluster_questions(
            {
                "course_id": "crs_tcm",
                "known_knowledge_points": ["绪论与中医学定义", "文化背景与中医学习难点"],
                "questions": [
                    {
                        "question": "我在阅读「道与理：中医论道之学的思维特征」时有个问题：中医学发祥于",
                        "context_question": "",
                        "chapter_title": "绪论与中医学定义",
                        "confidence": 0.98,
                    },
                    {
                        "question": "请提炼刚才回答的核心要点",
                        "context_question": "我在阅读「道与理：中医论道之学的思维特征」时有个问题：中医学发祥于",
                        "chapter_title": "绪论与中医学定义",
                        "confidence": 0.98,
                    },
                    {
                        "question": "请针对刚才的知识点举一个具体例子",
                        "context_question": "我在阅读「道与理：中医论道之学的思维特征」时有个问题：中医学发祥于",
                        "chapter_title": "绪论与中医学定义",
                        "confidence": 0.98,
                    },
                    {
                        "question": "中医学习难点",
                        "context_question": "",
                        "chapter_title": "文化背景与中医学习难点",
                        "confidence": 0.98,
                    },
                    {
                        "question": "用更通俗的方式讲一遍",
                        "context_question": "中医学习难点",
                        "chapter_title": "文化背景与中医学习难点",
                        "confidence": 0.98,
                    },
                ],
            }
        )
    )
    labels = [c["topic_label"] for c in res["clusters"]]
    for bad in ("我在阅读", "请提炼", "请针对", "用更通俗", "举个例子"):
        assert all(bad not in lb for lb in labels), f"unexpected noise label in {labels}"
    assert len(labels) == 2
    counts = sorted(c["question_count"] for c in res["clusters"])
    assert counts == [2, 3]


def test_custom_tutor_tone_passed_into_rag_prompt():
    from app.strategies.v1_default.rag_engine import _resolve_tone_instruction, V1CourseRagEngine

    custom_tone = "幽默通俗、善用生活类比、分点精炼作答"
    assert _resolve_tone_instruction(custom_tone) == custom_tone
    assert "苏格拉底" in _resolve_tone_instruction("socratic")

    engine = V1CourseRagEngine()
    prepared = engine._prepare_rag_prompts(
        question="什么是梯度下降？",
        tone=_resolve_tone_instruction(custom_tone),
        history_block="",
        hits=[{"chunk_id": "c1", "source_type": "document", "source_id": "d1", "title": "讲义", "snippet": "梯度下降沿负梯度方向迭代更新参数", "score": 0.9}],
        top_score=0.9,
        threshold=0.28,
        corrected_refs=[],
    )
    assert custom_tone in prepared["sys_prompt"]
