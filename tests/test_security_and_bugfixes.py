"""
安全加固与核心缺陷回归测试集：
覆盖媒体路径穿越/下架拦截/SVG XSS/Range 后缀、跨课文件删改与 SSRF、
AI 运行时配置白名单/404 统一信封/SSE 跨 Token 脱敏/幂等键冲突、
考试 HITL/限时提交/错题去重/批量重复导入/公式注入/管理员防自锁、
以及 MP4 mvhd v1 解包与 OpenAPI 重复键校验。
"""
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
    ai_cfg.settings.ai_provider = "openai"
    ai_cfg.settings.openai_api_key = "sk-test-offline-mock-key"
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
    plat_cfg.settings.platform_callback_url = ""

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

        # 语音识别已统一锁定为阿里云百炼 DashScope，移除非百炼 OpenAI Whisper / auto 回退
        asr_mod = importlib.import_module("app.providers.asr_provider")
        assert not hasattr(asr_mod.CascadingAsrClient, "_resolve_openai_asr_base_url")
        assert not hasattr(asr_mod.CascadingAsrClient, "_transcribe_via_openai")
        orig_asr_model = ai_settings.openai_asr_model
        try:
            ai_settings.openai_asr_model = "whisper-1"
            assert asr_mod.CascadingAsrClient._resolve_dashscope_asr_model() == "paraformer-v2"

            ai_settings.openai_asr_model = "paraformer-8k-v2"
            assert asr_mod.CascadingAsrClient._resolve_dashscope_asr_model() == "paraformer-8k-v2"
        finally:
            ai_settings.openai_asr_model = orig_asr_model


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

        # 未选课学生禁止直接访问视频播放、AI 助教与测验（防跨课 IDOR）
        pb_unenrolled = client.get(f"/api/v1/videos/{vid_id}/playback", headers=stu_h)
        assert pb_unenrolled.status_code == 403
        assert pb_unenrolled.json()["error"]["code"] == "COURSE_NOT_ENROLLED"
        tutor_unenrolled = client.post(
            f"/api/v1/courses/{crs_a['id']}/tutor-threads",
            headers=stu_h,
            json={"question": "未选课越权提问"},
        )
        assert tutor_unenrolled.status_code == 403
        assert tutor_unenrolled.json()["error"]["code"] == "COURSE_NOT_ENROLLED"
        quiz_unenrolled = client.post(
            f"/api/v1/courses/{crs_a['id']}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "chapter_practice", "count": 1},
        )
        assert quiz_unenrolled.status_code == 403
        assert quiz_unenrolled.json()["error"]["code"] == "COURSE_NOT_ENROLLED"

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

        # 6. 考试 HITL：未审核题目禁止组卷下发；已审核题目限时测验与错题去重；随堂测验不从题库抽题而直接即时命题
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
        # 设为 pending_review 后禁止组卷发布给学生
        client.patch(
            f"/api/v1/teacher/questions/{q_pending['id']}",
            headers=tea_a_h,
            json={"review_status": "pending_review"},
        )
        bad_exam = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/exams",
            headers=tea_a_h,
            json={"title": "含未审题试卷", "question_ids": [q_pending["id"]]},
        )
        assert bad_exam.status_code == 400

        # 创建 2 道同知识点已审核题组卷，验证多次做错后的错题去重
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

        dedup_exam = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/exams",
            headers=tea_a_h,
            json={
                "title": "错题去重校验测验",
                "question_ids": [q1["id"], q2["id"]],
                "max_attempts": 5,
                "publish_immediately": True,
            },
        )
        assert dedup_exam.status_code == 201, dedup_exam.text
        dedup_exam_id = dedup_exam.json()["data"]["id"]

        # 连续做错两轮，错题本仍应只有 2 条记录（不会为题目二插入重复行）
        for _ in range(2):
            qs = client.post(
                f"/api/v1/courses/{crs_a['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "teacher_exam", "exam_id": dedup_exam_id, "count": 2},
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

        # 验证 chapter_practice 随堂测验直接由 AI 即时出题，不会抽取题库里的 q_pending/q1/q2
        instant_qs = client.post(
            f"/api/v1/courses/{crs_a['id']}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "chapter_practice", "count": 2},
        )
        assert instant_qs.status_code == 201, instant_qs.text
        instant_ids = {q["id"] for q in instant_qs.json()["data"]["questions"]}
        assert instant_ids.isdisjoint({q_pending["id"], q1["id"], q2["id"]})

        wb = client.get(f"/api/v1/users/me/wrong-questions?course_id={crs_a['id']}", headers=stu_h).json()["data"]["items"]
        assert len(wb) == 2
        assert all(item["wrong_count"] == 2 for item in wb)

        # 错题重练答对后自动标记 is_mastered=True，答错仍维持 False
        retry_sess = client.post(
            f"/api/v1/courses/{crs_a['id']}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "wrong_retry", "wrong_record_ids": [w["id"] for w in wb], "count": 2},
        ).json()["data"]
        retry_answers = {}
        for rq in retry_sess["questions"]:
            retry_answers[rq["id"]] = ["A"] if rq["stem"] == "题目一？" else ["B"]
        retry_sub = client.post(
            f"/api/v1/quiz-sessions/{retry_sess['session_id']}/submissions",
            headers=stu_h,
            json={"answers": retry_answers},
        )
        assert retry_sub.status_code == 201, retry_sub.text
        wb_after_retry = client.get(
            f"/api/v1/users/me/wrong-questions?course_id={crs_a['id']}", headers=stu_h
        ).json()["data"]["items"]
        by_stem = {item["question"]["stem"]: item for item in wb_after_retry}
        assert by_stem["题目一？"]["is_mastered"] is True
        assert by_stem["题目二？"]["is_mastered"] is False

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

        # 9. 单行 CSV 学生导入应解析为单个含姓名/邮箱学员；纯用户名逗号列表应解析为多名学员
        single_csv = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/students/import",
            headers=tea_a_h,
            json={"usernames_or_csv": "stu_csv_1,张三,zs@example.com"},
        )
        assert single_csv.status_code == 201, single_csv.text
        assert single_csv.json()["data"]["enrolled_count"] == 1
        multi_u = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/students/import",
            headers=tea_a_h,
            json={"usernames_or_csv": "stu_csv_2, stu_csv_3"},
        )
        assert multi_u.status_code == 201, multi_u.text
        assert multi_u.json()["data"]["enrolled_count"] == 2
        roster_items = client.get(
            f"/api/v1/teacher/courses/{crs_a['id']}/students", headers=tea_a_h
        ).json()["data"]["items"]
        roster_map = {r["username"]: r for r in roster_items}
        assert roster_map["stu_csv_1"]["display_name"] == "张三"
        assert "stu_csv_2" in roster_map and "stu_csv_3" in roster_map
        assert "张三" not in roster_map and "zs@example.com" not in roster_map

        # 10. 视频处于 draft_review 时，迟到失败的 Webhook 不得将状态覆盖回 failed
        vid_draft = client.post(
            f"/api/v1/teacher/courses/{crs_a['id']}/video-uploads",
            headers=tea_a_h,
            data={"title": "草稿防覆盖视频"},
            files={"video_file": ("draft.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, "video/mp4")},
        ).json()["data"]
        client.post(
            f"/api/v1/teacher/videos/{vid_draft['video_id']}/outline-versions",
            headers=tea_a_h,
            json={"chapters": [{"title": "草稿章", "summary": "摘要", "start_sec": 0, "end_sec": 30}]},
        )
        import hashlib as _hl
        import hmac as _hm
        import json as _json
        import time as _tm

        cfg_sec = importlib.import_module("app.core.config").settings
        ts_wh = str(int(_tm.time()))
        wh_payload = _json.dumps(
            {
                "job_id": vid_draft.get("ai_job_id") or "job_late_fail",
                "job_type": "video_chapterization",
                "status": "failed",
                "payload": {"video_id": vid_draft["video_id"]},
            }
        ).encode("utf-8")
        sig_wh = "sha256=" + _hm.new(
            cfg_sec.webhook_signing_secret.encode("utf-8"),
            ts_wh.encode("utf-8") + b"." + wh_payload,
            _hl.sha256,
        ).hexdigest()
        wh_late = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=wh_payload,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Timestamp": ts_wh,
                "X-Webhook-Signature": sig_wh,
                "Idempotency-Key": "late_fail_draft_review_1",
            },
        )
        assert wh_late.status_code == 200
        pb_draft = client.get(f"/api/v1/videos/{vid_draft['video_id']}/playback", headers=tea_a_h)
        assert pb_draft.status_code == 200
        assert pb_draft.json()["data"]["outline_status"] == "draft_review"


def test_code_defect_fixes_end_to_end(tmp_path: Path):
    plat_app, _ai_app = _boot_dual_apps(tmp_path)
    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)
        tea_r = client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "tea_fix", "password": "StrongPass#2026", "display_name": "修师", "role": "teacher"},
        )
        assert tea_r.status_code == 201
        stu_r = client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "stu_fix", "password": "StrongPass#2026", "display_name": "修生", "role": "student"},
        )
        assert stu_r.status_code == 201
        tea_h = _login(client, "tea_fix", "StrongPass#2026")
        stu_h = _login(client, "stu_fix", "StrongPass#2026")

        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"title": "缺陷回归课", "category": "软件工程", "submit_for_review": True},
        ).json()["data"]
        cid = crs["id"]
        assert client.patch(f"/api/v1/admin/courses/{cid}/governance", headers=adm_h, json={"status": "published"}).status_code == 200

        # 1. 未选修学生仪表盘不推荐未选修课程，且课程详情返回 can_learn=False；选修后变为 True
        dash_before = client.get("/api/v1/users/me/dashboard", headers=stu_h).json()["data"]
        assert dash_before["recommendations"] == []
        detail_before = client.get(f"/api/v1/courses/{cid}", headers=stu_h).json()["data"]
        assert detail_before["is_enrolled"] is False
        assert detail_before["can_learn"] is False

        # 2. 文档上传在向量建库失败时保持原子性（不残留 stale 记录和重复占用存储），恢复后可正常上传与重建索引
        adm_cfg_before = client.get("/api/v1/admin/ai-runtime-config", headers=adm_h).json()["data"]
        client.patch(
            "/api/v1/admin/ai-runtime-config",
            headers=adm_h,
            json={"model_gateway": {"openai_api_key": "CLEAR"}},
        )
        try:
            fail_doc = client.post(
                f"/api/v1/teacher/courses/{cid}/documents",
                headers=tea_h,
                json={"title": "失败讲义", "file_format": "markdown", "content_text": "一段测试讲义内容"},
            )
            assert fail_doc.status_code == 400
            fail_file_doc = client.post(
                f"/api/v1/teacher/courses/{cid}/document-uploads",
                headers=tea_h,
                data={"title": "失败文件讲义"},
                files={"document_file": ("fail.txt", "一段文件讲义".encode("utf-8"), "text/plain")},
            )
            assert fail_file_doc.status_code == 400
            tea_crs_after_fail = client.get(f"/api/v1/teacher/courses/{cid}", headers=tea_h).json()["data"]
            assert tea_crs_after_fail["documents"] == []
            assert tea_crs_after_fail["storage_used_mb"] == 0.0

            # 教师上传视频在无 Key 时失败，随后恢复 Key 后教师可直接在工作台重试任务
            fail_vid = client.post(
                f"/api/v1/teacher/courses/{cid}/videos",
                headers=tea_h,
                json={"title": "可重试视频", "duration_sec": 300, "raw_transcript_text": "介绍面向对象设计原则。", "run_inline": True},
            )
            assert fail_vid.status_code == 202
            vid_id = fail_vid.json()["data"]["video_id"]
            assert fail_vid.json()["data"]["outline_status"] == "failed"
        finally:
            client.patch(
                "/api/v1/admin/ai-runtime-config",
                headers=adm_h,
                json={
                    "active_provider": adm_cfg_before.get("active_provider", "openai"),
                    "model_gateway": {"openai_api_key": "sk-test-offline-mock-key"},
                },
            )

        retry_res = client.post(f"/api/v1/teacher/videos/{vid_id}/job-retries", headers=tea_h)
        assert retry_res.status_code == 202
        assert retry_res.headers.get("Location") == f"/api/v1/teacher/videos/{vid_id}/job-sync"
        import time as _t
        for _ in range(20):
            sync_r = client.post(f"/api/v1/teacher/videos/{vid_id}/job-sync", headers=tea_h).json()["data"]
            if sync_r["outline_status"] != "processing":
                break
            _t.sleep(0.05)
        assert sync_r["outline_status"] == "draft_review"

        vers = client.get(f"/api/v1/teacher/videos/{vid_id}/outline-versions", headers=tea_h).json()["data"]["versions"]
        assert client.post(f"/api/v1/teacher/videos/{vid_id}/outline-versions/{vers[0]['id']}/publications", headers=tea_h).status_code == 200

        # 3. 正常上传讲义与重建索引
        ok_doc = client.post(
            f"/api/v1/teacher/courses/{cid}/documents",
            headers=tea_h,
            json={"title": "成功讲义", "file_format": "markdown", "content_text": "开闭原则强调对扩展开放，对修改关闭。"},
        )
        assert ok_doc.status_code == 201
        reidx = client.post(f"/api/v1/teacher/documents/{ok_doc.json()['data']['id']}/reindexes", headers=tea_h)
        assert reidx.status_code == 200
        assert reidx.json()["data"]["index_status"] == "ready"

        # 4. 管理端总览返回课程班级列表 class_groups
        ov = client.get("/api/v1/admin/overview", headers=adm_h).json()["data"]
        assert any(cg["course_id"] == cid for cg in ov.get("class_groups", []))

        # 5. 选修后观看时长按真实视频时长比例计算，不因重复小段心跳虚高到 100%
        assert client.post(f"/api/v1/courses/{cid}/enrollments", headers=stu_h, json={}).status_code == 201
        detail_after = client.get(f"/api/v1/courses/{cid}", headers=stu_h).json()["data"]
        assert detail_after["can_learn"] is True
        for _ in range(3):
            client.post(
                "/api/v1/users/me/learning-events",
                headers=stu_h,
                json={"course_id": cid, "video_id": vid_id, "event_type": "watch_progress", "position_sec": 30, "watched_seconds": 30},
            )
        detail_watched = client.get(f"/api/v1/courses/{cid}", headers=stu_h).json()["data"]
        assert detail_watched["progress_pct"] == 30.0

        # 6. 非数字章节时间戳返回 400 而非 500；学生请求 count=25 的个性化测验不会因 AI 上限 20 报错 422
        bad_cal = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions",
            headers=tea_h,
            json={
                "chapters": [{"title": "异常章节", "start_sec": "abc", "end_sec": 60}],
                "change_note": "测试非法时间",
            },
        )
        assert bad_cal.status_code == 400
        assert bad_cal.json()["error"]["code"] == "INVALID_CHAPTER_TIME"

        quiz_25 = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "personalized", "count": 25},
        )
        assert quiz_25.status_code == 201, quiz_25.text
        assert len(quiz_25.json()["data"]["questions"]) >= 1

        # 7. 视频任务重试前清空旧 ai_job_id，确保新任务 Webhook 不会被误丢弃
        plat_db_mod = importlib.import_module("app.core.database")
        plat_ent_mod = importlib.import_module("app.models.entities")
        with plat_db_mod.SessionLocal() as db:
            v_row = db.get(plat_ent_mod.VideoResource, vid_id)
            v_row.ai_job_id = "job_old_failed_123"
            v_row.outline_status = "failed"
            db.commit()

        from app.services.teacher import media_and_outlines as mo_mod
        orig_submit = mo_mod.ai_client.submit_video_chapterization_job

        async def _fake_submit_with_early_webhook(*, course_id: str, payload: dict, **kwargs):
            with plat_db_mod.SessionLocal() as inner_db:
                v_inner = inner_db.get(plat_ent_mod.VideoResource, payload["video_id"])
                assert v_inner.ai_job_id is None
            return {
                "job_id": "job_new_retry_456",
                "status": "succeeded",
                "result": {
                    "duration_sec": 300,
                    "chapters": [{"title": "重试生成章节", "start_sec": 0, "end_sec": 300, "summary": "ok", "knowledge_points": ["设计原则"]}],
                    "transcript_segments": [],
                },
            }

        mo_mod.ai_client.submit_video_chapterization_job = _fake_submit_with_early_webhook
        try:
            retry_clean = client.post(f"/api/v1/teacher/videos/{vid_id}/job-retries", headers=tea_h)
            assert retry_clean.status_code == 202
            assert retry_clean.json()["data"]["ai_job_id"] == "job_new_retry_456"
            assert retry_clean.json()["data"]["outline_status"] == "draft_review"
        finally:
            mo_mod.ai_client.submit_video_chapterization_job = orig_submit


def test_demo_readiness_db_path_default_pwd_and_quiz_bank_fallback(tmp_path: Path):
    plat_app, ai_app = _boot_dual_apps(tmp_path)

    # 1. 相对 SQLite 路径统一解析到 platform-backend/platform_data.db，避免因工作目录不同产生双库
    plat_cfg_mod = importlib.import_module("app.core.config")
    normalized = plat_cfg_mod.PlatformSettings(_env_file=None, database_url="sqlite:///./platform_data.db")
    expected_db = (ROOT / "platform-backend" / "platform_data.db").resolve().as_posix()
    assert normalized.database_url == f"sqlite:///{expected_db}"

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)

        # 开通教师并建课上架
        client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "demo_tea", "password": "TeaDemo#2026", "display_name": "陈老师", "role": "teacher"},
        )
        tea_h = _login(client, "demo_tea", "TeaDemo#2026")
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "DM-101", "title": "演示工程课", "category": "计算机"},
        ).json()["data"]
        client.patch(f"/api/v1/admin/courses/{crs['id']}/governance", headers=adm_h, json={"status": "published"})

        # 2. 花名册导入不填密码的新学生账号，默认密码为 12345678 且可直接登录
        imp = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/students/import",
            headers=tea_h,
            json={"usernames_or_csv": "stu_default_1"},
        )
        assert imp.status_code == 201, imp.text
        assert imp.json()["data"]["default_password"] == "12345678"
        stu_h = _login(client, "stu_default_1", "12345678")

        # 3. 本节随堂测验不从题库抽题，像教师端一样直接调用 AI 即时出题；AI 不可用时显式报错不回退题库
        q1 = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/questions",
            headers=tea_h,
            json={
                "question_type": "single_choice",
                "knowledge_point": "算法复杂度",
                "stem": "二分查找的时间复杂度是？",
                "options": [{"key": "A", "text": "O(log n)"}, {"key": "B", "text": "O(n)"}],
                "answer": ["A"],
            },
        )
        assert q1.status_code == 201, q1.text
        bank_qid = q1.json()["data"]["id"]

        vid_demo = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/videos",
            headers=tea_h,
            json={"title": "查找算法导论", "duration_sec": 120, "run_inline": False},
        ).json()["data"]["video_id"]
        ov_demo = client.post(
            f"/api/v1/teacher/videos/{vid_demo}/outline-versions",
            headers=tea_h,
            json={
                "chapters": [
                    {
                        "title": "1.1 二分查找边界条件",
                        "summary": "剖析闭区间与半开区间的循环不变量。",
                        "start_sec": 0,
                        "end_sec": 120,
                        "knowledge_points": ["二分查找", "循环不变量"],
                    }
                ],
                "change_note": "发布章节",
            },
        ).json()["data"]
        client.post(f"/api/v1/teacher/videos/{vid_demo}/outline-versions/{ov_demo['id']}/publications", headers=tea_h)
        pb_demo = client.get(f"/api/v1/videos/{vid_demo}/playback", headers=stu_h).json()["data"]
        target_ch_id = pb_demo["chapters"][0]["chapter_id"]

        from app.clients.ai_service_client import ai_client as plat_ai_client
        from app.core.errors import PlatformError

        orig_gen = plat_ai_client.generate_assessments
        seen_ai_payloads: list[dict] = []

        async def _fail_ai_gen(*args, **kwargs):
            raise PlatformError("AI_API_NOT_CONFIGURED", "未配置大模型 API Key", status_code=400)

        plat_ai_client.generate_assessments = _fail_ai_gen
        try:
            quiz_err = client.post(
                f"/api/v1/courses/{crs['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "chapter_practice", "video_id": vid_demo, "chapter_id": target_ch_id, "count": 3},
            )
            assert quiz_err.status_code == 400
            assert quiz_err.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

            async def _capture_ai_gen(payload, **kwargs):
                seen_ai_payloads.append(payload)
                return {
                    "questions": [
                        {
                            "question_type": "single_choice",
                            "stem": "即时生成题：二分查找保持循环不变量的关键是什么？",
                            "options": [{"key": "A", "text": "区间边界同步更新"}, {"key": "B", "text": "随机跳过中点"}],
                            "answer": ["A"],
                            "explanation": "每轮需严格缩小区间并保持不变量。",
                            "difficulty": "medium",
                            "knowledge_point": "循环不变量",
                            "chapter_id": target_ch_id,
                        }
                    ]
                }

            plat_ai_client.generate_assessments = _capture_ai_gen
            quiz_ok = client.post(
                f"/api/v1/courses/{crs['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "chapter_practice", "video_id": vid_demo, "chapter_id": target_ch_id, "count": 3},
            )
            assert quiz_ok.status_code == 201, quiz_ok.text
            qs = quiz_ok.json()["data"]["questions"]
            assert len(qs) == 1
            assert qs[0]["id"] != bank_qid
            assert qs[0]["stem"].startswith("即时生成题：")
            assert len(seen_ai_payloads) == 1
            scope_sent = seen_ai_payloads[0]["scope"]
            assert scope_sent["video_id"] == vid_demo
            assert scope_sent["chapter_ids"] == [target_ch_id]
            assert "循环不变量" in scope_sent["knowledge_points"]
            assert scope_sent["question_types"] == ["single_choice", "multiple_choice", "true_false"]

            # 同一章节再次请求应直接复用已保存场次，不再重复调用 AI 出题
            quiz_again = client.post(
                f"/api/v1/courses/{crs['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "chapter_practice", "video_id": vid_demo, "chapter_id": target_ch_id, "count": 3},
            )
            assert quiz_again.status_code == 201
            assert quiz_again.json()["data"]["session_id"] == quiz_ok.json()["data"]["session_id"]
            assert len(seen_ai_payloads) == 1

            # 交卷后可从已保存列表与详情接口重复查看得分、作答与解析
            saved_sid = quiz_ok.json()["data"]["session_id"]
            sub_res = client.post(
                f"/api/v1/quiz-sessions/{saved_sid}/submissions",
                headers=stu_h,
                json={"answers": {qs[0]["id"]: ["A"]}},
            )
            assert sub_res.status_code == 201
            assert sub_res.json()["data"]["score"] == 100.0

            sess_list = client.get(f"/api/v1/courses/{crs['id']}/quiz-sessions", headers=stu_h)
            assert sess_list.status_code == 200
            assert len(sess_list.json()["data"]["items"]) == 1
            assert sess_list.json()["data"]["items"][0]["status"] == "submitted"

            sess_detail = client.get(f"/api/v1/quiz-sessions/{saved_sid}", headers=stu_h)
            assert sess_detail.status_code == 200
            detail_data = sess_detail.json()["data"]
            assert detail_data["status"] == "submitted"
            assert detail_data["score"] == 100.0
            assert detail_data["user_answers"] == {qs[0]["id"]: ["A"]}
            assert len(detail_data["details"]) == 1
        finally:
            plat_ai_client.generate_assessments = orig_gen


def test_outline_publish_atomicity_and_published_video_rename_when_ai_unavailable(tmp_path: Path):
    plat_app, _ = _boot_dual_apps(tmp_path)

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)
        client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "pub_tea", "password": "TeaPub#2026", "display_name": "周老师", "role": "teacher"},
        )
        tea_h = _login(client, "pub_tea", "TeaPub#2026")
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "PUB-101", "title": "发布一致性测试课", "category": "计算机"},
        ).json()["data"]
        client.patch(f"/api/v1/admin/courses/{crs['id']}/governance", headers=adm_h, json={"status": "published"})

        vid_res = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/videos",
            headers=tea_h,
            json={
                "title": "第一讲：原始标题",
                "duration_sec": 180,
                "raw_transcript_text": "00:00 介绍状态机与词法分析基础。\n01:30 讲解正则表达式到 NFA 的转换。",
                "run_inline": True,
            },
        )
        assert vid_res.status_code == 202, vid_res.text
        vid_id = vid_res.json()["data"]["video_id"]

        vers = client.get(f"/api/v1/teacher/videos/{vid_id}/outline-versions", headers=tea_h).json()["data"]
        assert vers["video"]["outline_status"] == "draft_review"
        ver_id = vers["versions"][0]["id"]

        from app.clients.ai_service_client import ai_client as plat_ai_client
        from app.core.errors import PlatformError

        orig_upsert = plat_ai_client.upsert_document

        async def _fail_upsert(*args, **kwargs):
            raise PlatformError("AI_API_NOT_CONFIGURED", "未配置向量嵌入 API Key", status_code=400)

        # 1. 发布提纲时若向量切片同步抛出 PlatformError，数据库必须保持未发布，不能发生状态分裂
        plat_ai_client.upsert_document = _fail_upsert
        try:
            fail_pub = client.post(
                f"/api/v1/teacher/videos/{vid_id}/outline-versions/{ver_id}/publications",
                headers=tea_h,
            )
            assert fail_pub.status_code == 400
            assert fail_pub.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

            after_fail = client.get(f"/api/v1/teacher/videos/{vid_id}/outline-versions", headers=tea_h).json()["data"]
            assert after_fail["video"]["outline_status"] == "draft_review"
            assert after_fail["video"]["published_version_id"] is None
            assert after_fail["versions"][0]["is_published"] is False
        finally:
            plat_ai_client.upsert_document = orig_upsert

        # 2. 向量通道恢复后再次发布成功；随后即使向量通道临时不可用，重命名已发布视频仍可完成
        ok_pub = client.post(
            f"/api/v1/teacher/videos/{vid_id}/outline-versions/{ver_id}/publications",
            headers=tea_h,
        )
        assert ok_pub.status_code == 200, ok_pub.text
        after_ok = client.get(f"/api/v1/teacher/videos/{vid_id}/outline-versions", headers=tea_h).json()["data"]
        assert after_ok["video"]["outline_status"] == "published"
        assert after_ok["video"]["published_version_id"] == ver_id

        plat_ai_client.upsert_document = _fail_upsert
        try:
            rename_res = client.patch(
                f"/api/v1/teacher/videos/{vid_id}",
                headers=tea_h,
                json={"title": "第一讲：更新后标题"},
            )
            assert rename_res.status_code == 200, rename_res.text
            assert rename_res.json()["data"]["title"] == "第一讲：更新后标题"
        finally:
            plat_ai_client.upsert_document = orig_upsert


def test_batch_assign_role_filter_org_validation_migration_conn_and_upload_lock_gc(tmp_path: Path):
    import gc
    from sqlalchemy import create_engine, inspect, text

    plat_app, _ = _boot_dual_apps(tmp_path)

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)

        tea = client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "assign_tea", "password": "TeaAssign#2026", "display_name": "分班教师", "role": "teacher"},
        ).json()["data"]
        stu = client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "assign_stu", "password": "StuAssign#2026", "display_name": "分班学生", "role": "student"},
        ).json()["data"]

        tea_h = _login(client, "assign_tea", "TeaAssign#2026")
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "SEC-202", "title": "分班与导入校验课", "category": "计算机"},
        ).json()["data"]
        crs_detail = client.get(f"/api/v1/teacher/courses/{crs['id']}", headers=tea_h).json()["data"]
        class_id = crs_detail["classes"][0]["id"]

        # 1. 批量分班必须忽略非学生账号，不能把教师/管理员写入选课记录
        assign_res = client.post(
            "/api/v1/admin/classes/batch-assign",
            headers=adm_h,
            json={
                "course_id": crs["id"],
                "class_id": class_id,
                "student_ids": [stu["id"], tea["id"]],
                "group_name": "第1组",
            },
        )
        assert assign_res.status_code == 200, assign_res.text
        assert assign_res.json()["data"]["assigned_count"] == 1
        roster = client.get(f"/api/v1/teacher/courses/{crs['id']}/students", headers=tea_h).json()["data"]["items"]
        assert [r["student_id"] for r in roster] == [stu["id"]]

        # 2. 批量导入用户传入不存在的 org_id 应明确返回 404 ORG_NOT_FOUND，而非误报 USERNAME_CONFLICT
        csv_bad_org = client.post(
            "/api/v1/admin/users/import",
            headers=adm_h,
            json={"csv_text": "bad_org_stu,张三,student,,StuImport#2026", "org_id": "org_nonexistent"},
        )
        assert csv_bad_org.status_code == 404
        assert csv_bad_org.json()["error"]["code"] == "ORG_NOT_FOUND"

        xlsx_bad_org = client.post(
            "/api/v1/admin/users/xlsx-import",
            headers=adm_h,
            data={"org_id": "org_nonexistent"},
            files={"file": ("users.csv", "username,display_name,role\nbad_org_csv,李四,student\n".encode("utf-8"), "text/csv")},
        )
        assert xlsx_bad_org.status_code == 404
        assert xlsx_bad_org.json()["error"]["code"] == "ORG_NOT_FOUND"

        # 3. 分片上传合并失败（缺少分片）后，弱引用锁应可被垃圾回收释放
        init_res = client.post(
            f"/api/v1/teacher/courses/{crs['id']}/video-uploads/init",
            headers=tea_h,
            json={"filename": "broken.mp4", "title": "残缺分片视频", "total_size": 128, "total_chunks": 2},
        )
        assert init_res.status_code == 201, init_res.text
        upload_id = init_res.json()["data"]["upload_id"]
        fail_complete = client.post(f"/api/v1/teacher/video-uploads/{upload_id}/complete", headers=tea_h)
        assert fail_complete.status_code == 400
        assert fail_complete.json()["error"]["code"] == "CHUNKS_INCOMPLETE"

        from app.services.teacher.media_and_outlines import _UPLOAD_LOCKS

        gc.collect()
        assert upload_id not in _UPLOAD_LOCKS

    # 4. run_incremental_migrations 支持直接复用 Alembic 活动 Connection（不另开写连接避免 SQLite 锁冲突）
    from app.core.migrations import run_incremental_migrations

    mig_db = tmp_path / "mig_conn_test.db"
    mig_engine = create_engine(f"sqlite:///{mig_db.as_posix()}", future=True)
    with mig_engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(40) PRIMARY KEY, username VARCHAR(80))"))
        applied = run_incremental_migrations(conn)
        assert "users.teacher_status" in applied
        cols = {c["name"] for c in inspect(conn).get_columns("users")}
        assert "teacher_status" in cols
        assert run_incremental_migrations(conn) == []
    mig_engine.dispose()


def test_course_exam_fk_delete_hitl_publish_guard_and_unpublished_outline_isolation(tmp_path: Path):
    plat_app, _ = _boot_dual_apps(tmp_path)

    with TestClient(plat_app) as client:
        adm_h = _login(client, "admin", ADMIN_PWD)
        tea_u = client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "exam_tea", "password": "TeaExam#2026", "display_name": "测验教师", "role": "teacher"},
        ).json()["data"]
        client.post(
            "/api/v1/admin/users",
            headers=adm_h,
            json={"username": "exam_stu", "password": "StuExam#2026", "display_name": "测验学生", "role": "student"},
        )
        tea_h = _login(client, "exam_tea", "TeaExam#2026")
        stu_h = _login(client, "exam_stu", "StuExam#2026")

        crs1 = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "EX-101", "title": "测验级联删除测试课", "category": "计算机"},
        ).json()["data"]
        crs2 = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"code": "EX-102", "title": "教师注销继承测试课", "category": "计算机"},
        ).json()["data"]
        client.patch(f"/api/v1/admin/courses/{crs1['id']}/governance", headers=adm_h, json={"status": "published"})
        client.patch(f"/api/v1/admin/courses/{crs2['id']}/governance", headers=adm_h, json={"status": "published"})
        client.post(f"/api/v1/courses/{crs2['id']}/enrollments", headers=stu_h)

        q_res = client.post(
            f"/api/v1/teacher/courses/{crs1['id']}/questions",
            headers=tea_h,
            json={
                "question_type": "single_choice",
                "stem": "关于事务隔离级别的说法正确的是？",
                "options": [{"key": "A", "text": "可串行化最高"}, {"key": "B", "text": "读未提交最高"}],
                "answer": ["A"],
            },
        )
        assert q_res.status_code == 201, q_res.text
        qid1 = q_res.json()["data"]["id"]

        ex1 = client.post(
            f"/api/v1/teacher/courses/{crs1['id']}/exams",
            headers=tea_h,
            json={"title": "期中测验", "question_ids": [qid1], "publish_immediately": False},
        )
        assert ex1.status_code == 201, ex1.text
        ex1_id = ex1.json()["data"]["id"]

        # 1. 试题改为 rejected 后，仅传 status=published 更新测验不得绕过 HITL 审核
        rej = client.patch(
            f"/api/v1/teacher/questions/{qid1}",
            headers=tea_h,
            json={"review_status": "rejected"},
        )
        assert rej.status_code == 200
        bypass_pub = client.patch(
            f"/api/v1/teacher/exams/{ex1_id}",
            headers=tea_h,
            json={"status": "published"},
        )
        assert bypass_pub.status_code == 400
        assert bypass_pub.json()["error"]["code"] == "UNAPPROVED_EXAM_QUESTIONS"

        # 2. 存在 CourseExam 时删除课程不能触发 SQLite FK 报错
        del_crs1 = client.delete(f"/api/v1/teacher/courses/{crs1['id']}", headers=tea_h)
        assert del_crs1.status_code == 200, del_crs1.text

        # 3. 另一门课建立测验后删除教师账号，CourseExam.teacher_id 应随课程一并转交管理员而不报 FK 错
        q2 = client.post(
            f"/api/v1/teacher/courses/{crs2['id']}/questions",
            headers=tea_h,
            json={
                "question_type": "true_false",
                "stem": "外键约束可以保证引用完整性。",
                "options": [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}],
                "answer": ["A"],
            },
        ).json()["data"]
        ex2 = client.post(
            f"/api/v1/teacher/courses/{crs2['id']}/exams",
            headers=tea_h,
            json={"title": "期末测验", "question_ids": [q2["id"]], "publish_immediately": True},
        )
        assert ex2.status_code == 201, ex2.text

        # 4. 未发布大纲 (draft_review) 的视频章节不得泄露给学生 chapter_practice 自测
        vid_draft = client.post(
            f"/api/v1/teacher/courses/{crs2['id']}/videos",
            headers=tea_h,
            json={
                "title": "未发布保密章节视频",
                "duration_sec": 120,
                "raw_transcript_text": "00:00 未公开内部讲稿内容。",
                "run_inline": True,
            },
        )
        assert vid_draft.status_code == 202
        draft_vid_id = vid_draft.json()["data"]["video_id"]
        draft_vers = client.get(f"/api/v1/teacher/videos/{draft_vid_id}/outline-versions", headers=tea_h).json()["data"]
        draft_ch_id = draft_vers["versions"][0]["chapters"][0]["chapter_id"]

        from app.clients.ai_service_client import ai_client as plat_ai_client

        orig_gen = plat_ai_client.generate_assessments
        seen_scopes: list[dict] = []

        async def _capture_gen(payload, **kwargs):
            seen_scopes.append(payload.get("scope") or {})
            return {
                "questions": [
                    {
                        "question_type": "true_false",
                        "stem": "测试通用题干。",
                        "options": [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}],
                        "answer": ["A"],
                        "explanation": "解析",
                        "difficulty": "easy",
                        "knowledge_point": "核心概念",
                    }
                ]
            }

        plat_ai_client.generate_assessments = _capture_gen
        try:
            q_res_stu = client.post(
                f"/api/v1/courses/{crs2['id']}/quiz-sessions",
                headers=stu_h,
                json={"session_type": "chapter_practice", "video_id": draft_vid_id, "chapter_id": draft_ch_id, "count": 1},
            )
            assert q_res_stu.status_code == 201, q_res_stu.text
            assert len(seen_scopes) == 1
            assert seen_scopes[0].get("video_id") is None
            assert seen_scopes[0].get("video_title") != "未发布保密章节视频"
        finally:
            plat_ai_client.generate_assessments = orig_gen

        del_tea = client.delete(f"/api/v1/admin/users/{tea_u['id']}", headers=adm_h)
        assert del_tea.status_code == 200, del_tea.text
        adm_exams = client.get(f"/api/v1/teacher/courses/{crs2['id']}/exams", headers=adm_h)
        assert adm_exams.status_code == 200
        assert len(adm_exams.json()["data"]["items"]) == 1



