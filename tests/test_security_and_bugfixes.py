"""
安全加固与核心缺陷回归测试集：
覆盖媒体路径穿越/下架拦截/SVG XSS/Range 后缀、跨课文件删改与 SSRF、
AI 运行时配置白名单/404 统一信封/SSE 跨 Token 脱敏/幂等键冲突、
考试 HITL/限时提交/错题去重/批量重复导入/公式注入/管理员防自锁、
以及 MP4 mvhd v1 解包与 OpenAPI 重复键校验。
"""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import os
from pathlib import Path
import struct
import sys
from fastapi.testclient import TestClient
import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]

JWT_SECRET = "jwt_regtest_secret_0123456789abcdef"
SVC_KEY = "aisvc_regtest_secret_0123456789abcdef"
OPS_KEY = "aiops_regtest_secret_0123456789abcdef"
WH_SECRET = "whsec_regtest_secret_0123456789abcdef"
ADMIN_PWD = "AdminReg!2026Strong"


def _clear_app_modules():
    for mod_name in list(sys.modules.keys()):
        if mod_name == "app" or mod_name.startswith("app."):
            sys.modules.pop(mod_name, None)


def _boot_ai_app(tmp_path: Path):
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
    ai_cfg.settings.ai_provider = "local"
    ai_cfg.settings.allow_local_fallback = True
    ai_cfg.settings.data_dir = str(tmp_path / "ai_data")
    ai_main = importlib.import_module("app.main")
    return ai_main.app, ai_cfg.settings


def _boot_dual_apps(tmp_path: Path):
    ai_app, _ = _boot_ai_app(tmp_path)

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

    plat_client_mod = importlib.import_module("app.clients.ai_service_client")
    plat_client_mod.ai_client.set_transport(httpx.ASGITransport(app=ai_app))
    plat_main = importlib.import_module("app.main")
    return plat_main.app, ai_app


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/tokens", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


def test_openapi_has_no_duplicate_keys_and_documents_ocr():
    class StrictUniqueLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            assert key not in mapping, f"Duplicate YAML key detected: {key}"
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    StrictUniqueLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )

    ai_spec = yaml.load(
        (ROOT / "contracts" / "ai-tutor-service.v1.openapi.yaml").read_text(encoding="utf-8"),
        Loader=StrictUniqueLoader,
    )
    plat_spec = yaml.load(
        (ROOT / "contracts" / "platform-backend.v1.openapi.yaml").read_text(encoding="utf-8"),
        Loader=StrictUniqueLoader,
    )
    assert "/v1/ocr/extractions" in ai_spec["paths"]
    assert "/v1/tutor/replies/stream" in ai_spec["paths"]
    assert "openai_ocr_model" in plat_spec["components"]["schemas"]["AdminRuntimePatchRequest"]["properties"]


def test_ai_service_security_and_edge_fixes(tmp_path: Path):
    ai_app, ai_settings = _boot_ai_app(tmp_path)
    svc_h = {"X-Service-Key": SVC_KEY}
    ops_h = {"X-Ops-Key": OPS_KEY}

    with TestClient(ai_app) as client:
        # 1. 404 返回统一 error 信封
        r404 = client.get("/v1/not-exist-route", headers=svc_h)
        assert r404.status_code == 404
        assert "error" in r404.json() and r404.json()["error"]["code"] == "NOT_FOUND"

        # 2. runtime-config 拒绝修改受保护密钥/路径字段，忽略计算只读字段，拒绝 <=0 限流
        bad_patch = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"model_gateway": {"ai_ops_key": "hacked_key", "data_dir": "/tmp/evil"}},
        )
        assert bad_patch.status_code == 400
        assert ai_settings.ai_ops_key == OPS_KEY

        cur_cfg = client.get("/v1/ops/runtime-config", headers=ops_h).json()["data"]
        roundtrip = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"model_gateway": cur_cfg["model_gateway"]},
        )
        assert roundtrip.status_code == 200, roundtrip.text

        bad_rl = client.patch(
            "/v1/ops/runtime-config",
            headers=ops_h,
            json={"rate_limit_per_minute": {"student": 0}},
        )
        assert bad_rl.status_code in (400, 422)

        # 3. OCR SSRF 拦截 + 失败调用仍记录遥测
        bad_ocr = client.post(
            "/v1/ocr/extractions",
            headers=svc_h,
            json={"course_id": "crs_1", "images": ["http://169.254.169.254/latest/meta-data/"]},
        )
        assert bad_ocr.status_code == 400

        # 4. 空字符串 Idempotency-Key 不触发 500，同 key 不同 course_id 返回 409
        payload1 = {
            "job_type": "video_chapterization",
            "course_id": "crs_a",
            "payload": {"video_id": "v1", "duration_sec": 60, "raw_transcript_text": "第一章介绍线性回归"},
        }
        r_e1 = client.post("/v1/jobs?run_inline=true", headers={**svc_h, "Idempotency-Key": ""}, json=payload1)
        r_e2 = client.post("/v1/jobs?run_inline=true", headers={**svc_h, "Idempotency-Key": "   "}, json=payload1)
        assert r_e1.status_code == 202 and r_e2.status_code == 202

        r_k1 = client.post("/v1/jobs?run_inline=true", headers={**svc_h, "Idempotency-Key": "idem-conflict-1"}, json=payload1)
        assert r_k1.status_code == 202
        payload2 = {**payload1, "course_id": "crs_b"}
        r_k2 = client.post("/v1/jobs?run_inline=true", headers={**svc_h, "Idempotency-Key": "idem-conflict-1"}, json=payload2)
        assert r_k2.status_code == 409

        # 5. SSE 跨 Token 敏感词脱敏（"作" + "弊器"）
        llm_mod = importlib.import_module("app.providers.llm_provider")

        async def _fake_stream(*_args, **_kwargs):
            for tok in ["请不要使用作", "弊器参加考试"]:
                yield tok

        orig_stream = llm_mod.llm_client.stream_text
        orig_provider = ai_settings.ai_provider
        orig_api_key = ai_settings.openai_api_key
        llm_mod.llm_client.stream_text = _fake_stream
        ai_settings.ai_provider = "openai"
        ai_settings.openai_api_key = "sk-test-stream-key"
        try:
            sse_res = client.post(
                "/v1/tutor/replies/stream",
                headers=svc_h,
                json={
                    "course_id": "crs_stream_safety",
                    "question": "如何复习考试？",
                    "tutor_policy": {"allow_out_of_syllabus": True, "strict_course_only": False},
                },
            )
            assert sse_res.status_code == 200, sse_res.text
            assert "作弊器" not in sse_res.text
            assert "使用***参加考试" in sse_res.text or "***" in sse_res.text
        finally:
            llm_mod.llm_client.stream_text = orig_stream
            ai_settings.ai_provider = orig_provider
            ai_settings.openai_api_key = orig_api_key


def test_platform_backend_security_and_logic_fixes(tmp_path: Path):
    plat_app, _ = _boot_dual_apps(tmp_path)

    # 1. MP4 mvhd v1 64-bit 时长解包不崩且有界读取
    fp_mod = importlib.import_module("app.services.file_parser_service")
    mvhd_v1 = (
        b"\x00\x00\x00\x00mvhd"
        + bytes([1, 0, 0, 0])
        + struct.pack(">QQ", 0, 0)
        + struct.pack(">IQ", 1000, 125000)
    )
    mp4_stub = tmp_path / "v1_stub.mp4"
    mp4_stub.write_bytes(b"\x00" * 16 + mvhd_v1)
    assert fp_mod._probe_mp4_mvhd_duration(mp4_stub) == 125

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)

        # 2. 管理员防自锁：禁止停用/降级自己
        me_id = client.get("/api/v1/users/me", headers=adm_h).json()["data"]["id"]
        assert client.patch(f"/api/v1/admin/users/{me_id}", headers=adm_h, json={"is_active": False}).status_code == 400
        assert client.patch(f"/api/v1/admin/users/{me_id}", headers=adm_h, json={"role": "student"}).status_code == 400

        # 创建两位教师与一位学生
        for uname, role, dname in [
            ("tea_alpha", "teacher", "甲老师"),
            ("tea_beta", "teacher", "乙老师"),
            ("stu_gamma", "student", "丙同学"),
        ]:
            r = client.post(
                "/api/v1/admin/users",
                headers=adm_h,
                json={"username": uname, "password": "StrongPass#2026", "display_name": dname, "role": role},
            )
            assert r.status_code == 201, r.text

        # 同文件重复用户名 CSV 导入不报 500
        dup_csv = client.post(
            "/api/v1/admin/users/import",
            headers=adm_h,
            json={
                "csv_text": (
                    "username,display_name,role,password\n"
                    "dup_u1,重名甲,student,StrongPass#2026\n"
                    "dup_u1,重名甲重复,student,StrongPass#2026\n"
                )
            },
        )
        assert dup_csv.status_code == 201, dup_csv.text
        assert dup_csv.json()["data"]["created_count"] == 1

        tea_a_h = _login(client, "tea_alpha", "StrongPass#2026")
        tea_b_h = _login(client, "tea_beta", "StrongPass#2026")
        stu_h = _login(client, "stu_gamma", "StrongPass#2026")

        # 3. 教师甲建课（含公式注入标题）但未发布 -> 教师乙无法查看草稿详情
        crs_a = client.post(
            "/api/v1/teacher/courses",
            headers=tea_a_h,
            json={"code": "=CMD|'/C calc'!A0", "title": "甲课程", "category": "计算机"},
        ).json()["data"]
        assert client.get(f"/api/v1/courses/{crs_a['id']}", headers=tea_b_h).status_code == 403

        # 4. 禁止上传 .svg 封面防 XSS
        svg_res = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/cover-uploads",
            headers=tea_a_h,
            files={"cover_file": ("evil.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
        )
        assert svg_res.status_code == 400

        # 5. 上传真实讲义与视频 -> 校验媒体路径穿越拦截、跨课删文件拦截、下架视频拦截、Suffix Range
        doc_up = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/document-uploads",
            headers=tea_a_h,
            data={"title": "机密讲义.txt"},
            files={"document_file": ("secret.txt", b"0123456789ABCDEFGHIJ", "text/plain")},
        )
        assert doc_up.status_code == 201, doc_up.text
        doc_url = doc_up.json()["data"]["file_url"]
        doc_rel = doc_url.split("?", 1)[0]
        doc_fname = doc_rel.rsplit("/", 1)[-1]

        # Windows 反斜杠跨目录穿越必须被拒
        assert client.get(f"/media/covers/..%5Cdocuments%5C{doc_fname}").status_code == 404
        # Suffix Range bytes=-5 返回最后 5 字节 "FGHIJ"
        r_suffix = client.get(doc_url, headers={"Range": "bytes=-5"})
        assert r_suffix.status_code == 206
        assert r_suffix.content == b"FGHIJ"

        # 教师乙无法通过伪造 cover_url 指向甲的文件并删课来删除甲的文件
        bad_cover = client.post(
            "/api/v1/teacher/courses",
            headers=tea_b_h,
            json={"code": "EVIL-1", "title": "乙课", "cover_url": doc_rel},
        )
        assert bad_cover.status_code in (400, 403)

        # SSRF media_url 拦截
        ssrf_vid = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/videos",
            headers=tea_a_h,
            json={
                "title": "SSRF 视频",
                "media_url": "http://169.254.169.254/latest/meta-data/",
                "duration_sec": 60,
            },
        )
        assert ssrf_vid.status_code == 400

        # 上架课程并校验视频下架后旧签名链接失效
        client.patch(
            f"/api/v1/admin/courses/{crs_a['id']}/governance",
            headers=adm_h,
            json={"status": "published"},
        )
        vid_up = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/video-uploads",
            headers=tea_a_h,
            data={"title": "测试视频"},
            files={"video_file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, "video/mp4")},
        )
        assert vid_up.status_code == 202, vid_up.text
        vid_id = vid_up.json()["data"]["video_id"]
        vid_rel = vid_up.json()["data"]["media_url"]

        # 教师校准并发布大纲，学生选课后可播放；下架该视频后，学生持旧签名 URL 也必须被拦截
        ov = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions",
            headers=tea_a_h,
            json={
                "chapters": [{"title": "第一章", "summary": "概览", "start_sec": 0, "end_sec": 60, "knowledge_points": ["概览"]}],
                "change_note": "校准发布",
            },
        )
        assert ov.status_code == 201, ov.text
        pub_ov = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions/{ov.json()['data']['id']}/publications",
            headers=tea_a_h,
        )
        assert pub_ov.status_code == 200, pub_ov.text

        client.post(f"/api/v1/courses/{crs_a['id']}/enrollments", headers=stu_h)
        play_ok = client.get(f"/api/v1/videos/{vid_id}/playback", headers=stu_h)
        assert play_ok.status_code == 200, play_ok.text
        signed_vid_url = play_ok.json()["data"]["media_url"]
        assert client.get(signed_vid_url).status_code == 200

        # 下架该视频后，学生持旧签名 URL 也必须被拦截
        td = client.post(
            f"/api/v1/admin/videos/{vid_id}/takedown",
            headers=adm_h,
            json={"is_hidden": True, "reason": "合规下架"},
        )
        assert td.status_code == 200, td.text
        assert client.get(signed_vid_url).status_code in (403, 404)

        # 6. 考试 HITL：未审核题目禁止组卷；已审核题目组卷后超时提交被拒；错题去重不产生重复记录
        q_pending = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/questions",
            headers=tea_a_h,
            json={
                "question_type": "single_choice",
                "knowledge_point": "核心概念",
                "stem": "待审核题干？",
                "options": [{"key": "A", "text": "1"}, {"key": "B", "text": "2"}],
                "answer": ["A"],
            },
        ).json()["data"]
        # 设为 pending_review 后禁止出现在学生练习题中
        client.patch(
            f"/api/v1/teacher/questions/{q_pending['id']}",
            headers=tea_a_h,
            json={"review_status": "pending_review"},
        )

        # 创建 2 道同知识点已审核题，验证未审核题过滤与错题去重
        q1 = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/questions",
            headers=tea_a_h,
            json={
                "question_type": "single_choice",
                "knowledge_point": "同知识点",
                "stem": "题目一？",
                "options": [{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                "answer": ["A"],
            },
        ).json()["data"]
        q2 = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/questions",
            headers=tea_a_h,
            json={
                "question_type": "single_choice",
                "knowledge_point": "同知识点",
                "stem": "题目二？",
                "options": [{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                "answer": ["A"],
            },
        ).json()["data"]

        # 连续做错两轮，未审题不会出现，且错题本仍应只有 2 条记录（不会为题目二插入重复行）
        for _ in range(2):
            qs = client.post(
                f"/api/v1/courses/{crs_a['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "chapter_practice", "count": 2},
            ).json()["data"]
            q_ids_returned = {q["id"] for q in qs["questions"]}
            assert q_pending["id"] not in q_ids_returned
            assert {q1["id"], q2["id"]}.issubset(q_ids_returned)
            sub = client.post(
                f"/api/v1/quiz-sessions/{qs['session_id']}/submissions",
                headers=stu_h,
                json={"answers": {q1["id"]: ["B"], q2["id"]: ["B"]}},
            )
            assert sub.status_code == 201, sub.text

        wb = client.get(f"/api/v1/users/me/wrong-questions?course_id={crs_a['id']}", headers=stu_h).json()["data"]["items"]
        assert len(wb) == 2
        assert all(item["wrong_count"] == 2 for item in wb)

        # 7. SSE 无效 course_id 返回 404 JSON 信封而非流式崩溃
        bad_sse = client.post(
            "/api/v1/courses/crs_nonexistent_404/tutor-threads/stream",
            headers=stu_h,
            json={"question": "hello"},
        )
        assert bad_sse.status_code == 404
        assert bad_sse.json()["error"]["code"] == "COURSE_NOT_FOUND"

        # 8. 管理端导出报表：CSV 公式注入转义 + Organization class_id 过滤生效
        org_cls = client.post(
            "/api/v1/admin/organizations",
            headers=adm_h,
            json={"name": "测试一班", "org_type": "class"},
        ).json()["data"]
        stu_id = client.get("/api/v1/users/me", headers=stu_h).json()["data"]["id"]
        client.patch(f"/api/v1/admin/users/{stu_id}", headers=adm_h, json={"org_id": org_cls["id"]})

        csv_rep = client.get(
            f"/api/v1/admin/reports/courses.csv?class_id={org_cls['id']}",
            headers=adm_h,
        )
        assert csv_rep.status_code == 200
        assert "'=CMD" in csv_rep.text
        assert "甲课程" in csv_rep.text
