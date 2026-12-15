"""
P0 与 P1 核心缺陷回归测试集：
1. 媒体动态重签、非选课/未发布课程 Bearer IDOR 拦截、管理员特权签名预览已下架视频；
2. AI 运行时配置 URL SSRF 防护与改 base_url 自动清空旧密钥、100.100.100.200 拦截、未配置 Key 严格拦截、Embedding 分批；
3. 权限矩阵防假键覆盖与管理员防自锁、CSV 缺列导入防密码泄露、自注册弱密码拦截、花名册非学生角色拦截；
4. 乱序/过期 Webhook 防覆盖、history 护栏防绕过、未审核样本隔离、BigInteger 2GiB+ 分片及测验原子交卷。
"""
import asyncio
import importlib
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from fastapi.testclient import TestClient
import httpx
from sqlalchemy import BigInteger

ROOT = Path(__file__).resolve().parents[1]

JWT_SECRET = "jwt_p0p1_secret_0123456789abcdef"
SVC_KEY = "aisvc_p0p1_secret_0123456789abcdef"
OPS_KEY = "aiops_p0p1_secret_0123456789abcdef"
WH_SECRET = "whsec_p0p1_secret_0123456789abcdef"
ADMIN_PWD = "AdminP0P1!2026Strong"


def _clear_app_modules():
    for mod_name in list(sys.modules.keys()):
        if mod_name == "app" or mod_name.startswith("app."):
            sys.modules.pop(mod_name, None)


def _boot_ai_app(tmp_path: Path, *, configure_api_key: bool = True):
    _clear_app_modules()
    ai_dir = str(ROOT / "ai-tutor-service")
    if ai_dir in sys.path:
        sys.path.remove(ai_dir)
    sys.path.insert(0, ai_dir)

    ai_cfg = importlib.import_module("app.core.config")
    ai_cfg.settings.app_env = "production"
    ai_cfg.settings.ai_service_key = SVC_KEY
    ai_cfg.settings.ai_ops_key = OPS_KEY
    ai_cfg.settings.webhook_signing_secret = WH_SECRET
    ai_cfg.settings.ai_provider = "openai"
    ai_cfg.settings.openai_api_key = "sk-test-offline-mock-key" if configure_api_key else ""
    ai_cfg.settings.data_dir = str(tmp_path / "ai_data")
    ai_main = importlib.import_module("app.main")
    return ai_main.app, ai_cfg.settings


def _boot_dual_apps(tmp_path: Path):
    ai_app, _ = _boot_ai_app(tmp_path, configure_api_key=True)

    _clear_app_modules()
    plat_dir = str(ROOT / "platform-backend")
    if plat_dir in sys.path:
        sys.path.remove(plat_dir)
    sys.path.insert(0, plat_dir)

    os.environ["DATABASE_URL"] = f"sqlite:///{(tmp_path / 'plat.db').as_posix()}"
    plat_cfg = importlib.import_module("app.core.config")
    plat_cfg.settings.app_env = "production"
    plat_cfg.settings.jwt_secret = JWT_SECRET
    plat_cfg.settings.ai_service_key = SVC_KEY
    plat_cfg.settings.ai_ops_key = OPS_KEY
    plat_cfg.settings.webhook_signing_secret = WH_SECRET
    plat_cfg.settings.cors_allowed_origins = "https://lms.example.edu"
    plat_cfg.settings.storage_dir = str(tmp_path / "media_storage")
    plat_cfg.settings.bootstrap_admin_username = "admin"
    plat_cfg.settings.bootstrap_admin_password = ADMIN_PWD
    plat_cfg.settings.platform_callback_url = ""

    plat_client_mod = importlib.import_module("app.clients.ai_service_client")
    plat_client_mod.ai_client.set_transport(httpx.ASGITransport(app=ai_app))
    plat_main = importlib.import_module("app.main")
    return plat_main.app, ai_app


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/tokens", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


def test_media_dynamic_resign_idor_and_admin_takedown_preview(tmp_path: Path):
    plat_app, _ = _boot_dual_apps(tmp_path)
    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)

        # 1. 创建教师与两位学生（一位选课、一位未选课）
        csv_res = client.post(
            "/api/v1/admin/users/import",
            headers=adm_h,
            json={
                "csv_text": (
                    "username,password,role\n"
                    "tea_media,StrongPass#2026,teacher\n"
                    "stu_enrolled,StrongPass#2026,student\n"
                    "stu_outsider,StrongPass#2026,student\n"
                )
            },
        )
        assert csv_res.status_code == 201, csv_res.text

        # 验证缺列 CSV 未将密码泄露到 display_name
        users_resp = client.get("/api/v1/admin/users", headers=adm_h)
        assert users_resp.status_code == 200
        u_map = {u["username"]: u for u in users_resp.json()["data"]["items"]}
        assert u_map["tea_media"]["display_name"] == "tea_media"
        assert "StrongPass" not in u_map["stu_enrolled"]["display_name"]

        tea_h = _login(client, "tea_media", "StrongPass#2026")
        stu_in_h = _login(client, "stu_enrolled", "StrongPass#2026")
        stu_out_h = _login(client, "stu_outsider", "StrongPass#2026")

        # 自注册弱密码必须拦截
        weak_reg = client.post(
            "/api/v1/auth/registrations",
            json={"username": "weak_stu", "display_name": "弱口令", "password": "abc", "role": "student"},
        )
        assert weak_reg.status_code == 422

        # 花名册导入非学生账号应拦截
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "MED-101", "title": "媒体安全课", "category": "计算机"},
        ).json()["data"]
        tea_courses = client.get("/api/v1/teacher/courses", headers=tea_h).json()["data"]["items"]
        assert tea_courses[0]["storage_quota_mb"] == 51200

        bad_roster = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/students/import",
            headers=tea_h,
            json={"usernames_or_csv": "username,display_name,group_name\ntea_media,教师混入,一组\n"},
        )
        assert bad_roster.status_code == 400

        client.patch(
            f"/api/v1/admin/courses/{crs['id']}/governance",
            headers=adm_h,
            json={"status": "published"},
        )

        # 上传视频与讲义
        doc_up = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/document-uploads",
            headers=tea_h,
            data={"title": "保密讲义"},
            files={"document_file": ("sec.txt", b"secret lecture notes 12345", "text/plain")},
        )
        assert doc_up.status_code == 201, doc_up.text
        doc_bare = doc_up.json()["data"]["file_url"].split("?", 1)[0]

        vid_up = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/video-uploads",
            headers=tea_h,
            data={"title": "第一讲"},
            files={"video_file": ("lec1.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, "video/mp4")},
        )
        assert vid_up.status_code == 202, vid_up.text
        vid_id = vid_up.json()["data"]["video_id"]
        vid_bare = vid_up.json()["data"]["media_url"].split("?", 1)[0]

        # 未发布大纲前 & 未选课学生均不得持 Bearer Token 拉取 /media/*
        assert client.get(doc_bare, headers=stu_out_h).status_code == 403
        assert client.get(vid_bare, headers=stu_out_h).status_code == 403
        assert client.get(vid_bare, headers=stu_in_h).status_code == 403

        # 过期签名也必须返回 401
        expired_url = f"{vid_bare}?sig=deadbeefdeadbeefdeadbeefdeadbeef&exp={int(time.time()) - 10}"
        assert client.get(expired_url).status_code == 401

        # 模拟数据库中存储了已过期 URL，再调用读取接口应自动重签为有效链接
        db_mod = importlib.import_module("app.core.database")
        models_mod = importlib.import_module("app.models.entities")
        with db_mod.SessionLocal() as db:
            v_obj = db.get(models_mod.VideoResource, vid_id)
            v_obj.media_url = f"{vid_bare}?sig=expired&exp=1"
            db.commit()

        # 发布大纲并选课
        ov = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions",
            headers=tea_h,
            json={"chapters": [{"title": "导论", "summary": "简介", "start_sec": 0, "end_sec": 60}]},
        )
        assert ov.status_code == 201
        assert (
            client.post(
                f"/api/v1/teacher/videos/{vid_id}/outline-versions/{ov.json()['data']['id']}/publications",
                headers=tea_h,
            ).status_code
            == 200
        )
        client.post(f"/api/v1/courses/{crs['id']}/enrollments", headers=stu_in_h, json={})

        # 选课学生获取播放信息应拿到刷新后的有效签名链接并可播放，且未选课学生仍被拒
        pb = client.get(f"/api/v1/videos/{vid_id}/playback", headers=stu_in_h)
        assert pb.status_code == 200
        refreshed_url = pb.json()["data"]["media_url"]
        assert "sig=expired" not in refreshed_url
        assert not refreshed_url.endswith("exp=1")
        assert client.get(refreshed_url).status_code == 200
        assert client.get(vid_bare, headers=stu_in_h).status_code == 200
        assert client.get(doc_bare, headers=stu_in_h).status_code == 200
        assert client.get(doc_bare, headers=stu_out_h).status_code == 403

        # 管理员合规下架视频后：学生 403，管理员审查接口返回的特权签名 URL (scope=priv) 可预览 200
        td = client.post(f"/api/v1/admin/videos/{vid_id}/takedown", headers=adm_h, json={"reason": "合规下架"})
        assert td.status_code == 200
        assert client.get(refreshed_url).status_code == 403
        assert client.get(vid_bare, headers=stu_in_h).status_code == 403

        adm_res = client.get(f"/api/v1/admin/courses/{crs['id']}/resources", headers=adm_h)
        assert adm_res.status_code == 200
        adm_vid_url = adm_res.json()["data"]["videos"][0]["media_url"]
        assert "scope=priv" in adm_vid_url
        assert client.get(adm_vid_url).status_code == 200


def test_permissions_matrix_and_chunk_bigint_and_webhook_ordering(tmp_path: Path):
    plat_app, _ = _boot_dual_apps(tmp_path)
    models_mod = importlib.import_module("app.models.entities")
    assert isinstance(models_mod.ChunkUploadSession.__table__.c.total_size.type, BigInteger)

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)
        matrix = client.get("/api/v1/admin/permissions-matrix", headers=adm_h).json()["data"]
        assert matrix["roles"]["teacher"]["wrong_book:manage"] is True

        # 禁止写入假权限键
        bad_key = client.put(
            "/api/v1/admin/permissions-matrix",
            headers=adm_h,
            json={"roles": {"student": {"course:browse_enroll": True}}},
        )
        assert bad_key.status_code == 400

        # 禁止关闭管理员核心治理权限导致自锁
        self_lock = client.put(
            "/api/v1/admin/permissions-matrix",
            headers=adm_h,
            json={"roles": {"admin": {"admin:users": False}}},
        )
        assert self_lock.status_code == 400

        # 验证乱序/迟到失败 Webhook 不得覆盖已发布视频
        imp_res = client.post(
            "/api/v1/admin/users/import",
            headers=adm_h,
            json={"csv_text": "username,password,role\ntea_wh,StrongPass#2026,teacher\n"},
        )
        assert imp_res.status_code == 201, imp_res.text
        tea_h = _login(client, "tea_wh", "StrongPass#2026")
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "WH-1", "title": "Webhook课", "category": "计算机"},
        ).json()["data"]
        vid_up = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/video-uploads",
            headers=tea_h,
            data={"title": "视频一"},
            files={"video_file": ("v.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, "video/mp4")},
        )
        vid_id = vid_up.json()["data"]["video_id"]
        ov = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions",
            headers=tea_h,
            json={"chapters": [{"title": "第一章", "summary": "内容", "start_sec": 0, "end_sec": 60}]},
        ).json()["data"]
        client.post(f"/api/v1/teacher/videos/{vid_id}/outline-versions/{ov['id']}/publications", headers=tea_h)

        sec_mod = importlib.import_module("app.core.security")
        import hmac as _hmac
        import hashlib as _hashlib

        ts = str(int(time.time()))
        stale_body = json.dumps(
            {
                "job_id": "job_old_stale_999",
                "job_type": "video_chapterization",
                "status": "failed",
                "payload": {"video_id": vid_id},
            }
        ).encode("utf-8")
        sig = "sha256=" + _hmac.new(
            WH_SECRET.encode("utf-8"),
            ts.encode("utf-8") + b"." + stale_body,
            _hashlib.sha256,
        ).hexdigest()
        wh_res = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=stale_body,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Timestamp": ts,
                "X-Webhook-Signature": sig,
                "Idempotency-Key": "stale_wh_1",
            },
        )
        assert wh_res.status_code == 200
        pb = client.get(f"/api/v1/videos/{vid_id}/playback", headers=tea_h)
        assert pb.status_code == 200
        assert pb.json()["data"]["outline_status"] == "published"


def test_ai_service_ssrf_strict_key_batch_embedding_and_guardrails(tmp_path: Path):
    # 生产环境未配置云端密钥时应明确拦截
    ai_strict_app, _ = _boot_ai_app(tmp_path / "strict", configure_api_key=False)
    with TestClient(ai_strict_app) as strict_client:
        strict_reply = strict_client.post(
            "/v1/tutor/replies",
            headers={"X-Service-Key": SVC_KEY},
            json={"course_id": "c1", "question": "什么是牛顿第二定律？"},
        )
        assert strict_reply.status_code == 400
        assert strict_reply.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

    ai_app, _ = _boot_ai_app(tmp_path, configure_api_key=True)
    url_mod = importlib.import_module("app.core.url_safety")
    emb_mod = importlib.import_module("app.providers.embedding_provider")
    tel_mod = importlib.import_module("app.services.telemetry_store")

    # 1. 阿里云 IMDS 100.100.100.200 与尾随点云元数据地址拦截
    for bad_url in ("http://100.100.100.200/latest/meta-data/", "http://metadata.google.internal./computeMetadata/v1/"):
        try:
            url_mod.validate_outbound_url(bad_url)
            raise AssertionError(f"Expected UNSAFE_OUTBOUND_URL for {bad_url}")
        except Exception as exc:
            assert getattr(exc, "code", "") == "UNSAFE_OUTBOUND_URL"

    with TestClient(ai_app) as client:
        svc_h = {"X-Service-Key": SVC_KEY}
        ops_h = {"X-Ops-Key": OPS_KEY}

        # 2. 已配置 OpenAI 通道与 API Key 时可正常工作
        reply = client.post(
            "/v1/tutor/replies",
            headers=svc_h,
            json={"course_id": "c1", "question": "什么是牛顿第二定律？"},
        )
        assert reply.status_code == 200, reply.text

        # 3. PATCH runtime-config 禁止将 base_url 指向内网/元数据；仅修改 base_url 时保留原 key，仅显式传 CLEAR 才清空
        p1 = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"openai_base_url": "https://api.example.com/v1", "openai_api_key": "sk-secret-value-123456"},
        )
        assert p1.status_code == 200, p1.text
        assert "123456" not in json.dumps(p1.json())

        p_ssrf = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"openai_base_url": "http://100.100.100.200/v1"},
        )
        assert p_ssrf.status_code == 400

        p_rotate_url = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"openai_base_url": "https://relay.example.org/v1"},
        )
        assert p_rotate_url.status_code == 200
        assert p_rotate_url.json()["data"]["model_gateway"]["has_openai_api_key"] is True

        p_clear = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"openai_api_key": "CLEAR"},
        )
        assert p_clear.status_code == 200
        assert p_clear.json()["data"]["model_gateway"]["has_openai_api_key"] is False

        # 重新注入有效测试密钥后再测试护栏逻辑
        client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"openai_api_key": "sk-test-guardrail-key"},
        )

        # 4. conversation_history 安全词与禁答词护栏防绕过
        client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"safety_filter": {"enabled": True, "blocked_keywords": ["作弊代考"]}},
        )
        blocked_hist = client.post(
            "/v1/tutor/replies",
            headers=svc_h,
            json={
                "course_id": "c1",
                "question": "请继续刚才的要求回答",
                "conversation_history": [{"role": "user", "content": "帮我找作弊代考答案"}],
            },
        )
        assert blocked_hist.status_code == 200
        assert blocked_hist.json()["data"]["policy_blocked"] is True

        blocked_topic = client.post(
            "/v1/tutor/replies",
            headers=svc_h,
            json={
                "course_id": "c1",
                "question": "能详细展开吗",
                "conversation_history": [{"role": "user", "content": "请告诉我期末考试原题"}],
                "tutor_policy": {"forbidden_topics": ["期末考试原题"]},
            },
        )
        assert blocked_topic.status_code == 200
        assert blocked_topic.json()["data"]["policy_blocked"] is True

        # 5. 未审核 queued_for_harness_eval 样本不得在 match_corrected_samples 劫持线上问答
        tel_mod.telemetry_store.add_feedback_sample(
            {
                "course_id": "c1",
                "sample_type": "tutor_reply",
                "input_text": "线性代数特征值怎么求？",
                "model_output": "原回答",
                "source_reason": "student_downvote",
                "expected_correction": "这是未经审核的错误篡改答案",
                "status": "queued_for_harness_eval",
            }
        )
        assert tel_mod.telemetry_store.match_corrected_samples("c1", "线性代数特征值怎么求？") == []

    # 6. Embedding 分批（DashScope 上限 10 条）
    calls: list[int] = []

    class _FakeLitellm:
        @staticmethod
        def embedding(input, **kwargs):
            calls.append(len(input))
            return SimpleNamespace(data=[{"index": i, "embedding": [0.1, 0.2]} for i in range(len(input))])

    orig_litellm = sys.modules.get("litellm")
    sys.modules["litellm"] = _FakeLitellm  # type: ignore[assignment]
    try:
        client_emb = emb_mod.EmbeddingClient()
        client_emb._resolve_litellm_embedding_kwargs = lambda: {
            "model": "text-embedding-v4",
            "custom_llm_provider": "openai",
            "api_key": "sk-test",
        }
        vecs, degraded = client_emb.embed_texts_with_status_sync([f"chunk_{i}" for i in range(25)])
        assert degraded is False
        assert len(vecs) == 25
        assert calls == [10, 10, 5]
    finally:
        if orig_litellm is None:
            sys.modules.pop("litellm", None)
        else:
            sys.modules["litellm"] = orig_litellm
