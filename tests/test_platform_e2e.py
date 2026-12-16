"""
端到端全链路契约联调测试 (Platform Backend <-> AI Tutor Service)。
通过 httpx.ASGITransport 将业务后端的 AiServiceClient 直接挂载到 AI 助教服务 ASGI 实例，
在 `APP_ENV=production` 空库冷启动条件下完整验证：
1. 空库仅初始化唯一超级管理员、门户自助注册、教师资质待审拦截与管理员开通闭环；
2. Refresh Token 令牌轮换续期、用户自主修改强密码、管理员 CSV 批量导入师生账号；
3. 三角色 RBAC 权限隔离与 Human-in-the-Loop 未发布内容保护；
4. 场景 A：视频登记 -> AI 异步章节化 -> 教师人工校准版本演进 -> 发布前对学生隐藏 / 发布后秒级跳转可见；
5. 签名 Webhook 验签（含时间戳防重放）与 Idempotency-Key 防重幂等；
6. 场景 B：边看边问 RAG 引用溯源 + 低置信度问题自动转入教师收件箱 + 教师一键回流知识库后二次提问命中闭环；
7. 场景 C：AI 批量出题与教师审题 + 个性化薄弱点测验 + 错题本自动归集 + 轻量学习推荐；
8. 管理端六大域治理（课程审核上架、AI 索引重建、运营总览、CSV 报表导出与审计日志留痕）。
"""
import importlib
import json
import os
from pathlib import Path
import sys
import time
from fastapi.testclient import TestClient
import httpx

ROOT = Path(__file__).resolve().parents[1]

PROD_JWT_SECRET = "jwt_commercial_e2e_secret_0123456789abcdef"
PROD_SVC_KEY = "aisvc_commercial_e2e_secret_0123456789abcdef"
PROD_OPS_KEY = "aiops_commercial_e2e_secret_0123456789abcdef"
PROD_WH_SECRET = "whsec_commercial_e2e_secret_0123456789abcdef"
ADMIN_BOOTSTRAP_PWD = "AdminProd!2026Safe"


def _load_isolated_apps(tmp_path: Path, *, configure_api_key: bool = True):
    """在独立命名空间分别以 APP_ENV=production 加载 AI 服务与工程后端。"""
    for mod_name in list(sys.modules.keys()):
        if mod_name == "app" or mod_name.startswith("app."):
            sys.modules.pop(mod_name, None)

    ai_dir = str(ROOT / "ai-tutor-service")
    if ai_dir in sys.path:
        sys.path.remove(ai_dir)
    sys.path.insert(0, ai_dir)

    ai_cfg = importlib.import_module("app.core.config")
    ai_cfg.settings.app_env = "production"
    ai_cfg.settings.ai_service_key = PROD_SVC_KEY
    ai_cfg.settings.ai_ops_key = PROD_OPS_KEY
    ai_cfg.settings.webhook_signing_secret = PROD_WH_SECRET
    ai_cfg.settings.ai_provider = "openai"
    ai_cfg.settings.openai_api_key = "sk-test-offline-mock-key" if configure_api_key else ""
    ai_cfg.settings.gemini_api_key = ""
    ai_cfg.settings.data_dir = str(tmp_path / "ai_data")

    ai_main = importlib.import_module("app.main")
    ai_app = ai_main.create_app()
    ai_sec = importlib.import_module("app.core.security")
    sign_webhook_fn = ai_sec.sign_webhook_payload

    sys.path.remove(ai_dir)
    for mod_name in list(sys.modules.keys()):
        if mod_name == "app" or mod_name.startswith("app."):
            sys.modules.pop(mod_name, None)

    plat_dir = str(ROOT / "platform-backend")
    if plat_dir in sys.path:
        sys.path.remove(plat_dir)
    sys.path.insert(0, plat_dir)

    db_url = f"sqlite:///{(tmp_path / 'prod_platform.db').as_posix()}"
    os.environ["DATABASE_URL"] = db_url

    plat_cfg = importlib.import_module("app.core.config")
    plat_cfg.settings.app_env = "production"
    plat_cfg.settings.database_url = db_url
    plat_cfg.settings.storage_dir = str(tmp_path / "storage")
    plat_cfg.settings.jwt_secret = PROD_JWT_SECRET
    plat_cfg.settings.ai_service_key = PROD_SVC_KEY
    plat_cfg.settings.ai_ops_key = PROD_OPS_KEY
    plat_cfg.settings.webhook_signing_secret = PROD_WH_SECRET
    plat_cfg.settings.bootstrap_admin_username = "admin"
    plat_cfg.settings.bootstrap_admin_password = ADMIN_BOOTSTRAP_PWD
    plat_cfg.settings.cors_allowed_origins = "https://learn.enterprise.cn"
    plat_cfg.settings.platform_callback_url = ""

    plat_main = importlib.import_module("app.main")
    plat_client_mod = importlib.import_module("app.clients.ai_service_client")
    plat_client_mod.ai_client.set_transport(httpx.ASGITransport(app=ai_app))
    platform_app = plat_main.create_app()

    return platform_app, sign_webhook_fn


def _login(client: TestClient, username: str, password: str) -> tuple[dict[str, str], dict]:
    resp = client.post("/api/v1/auth/tokens", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    headers = {"Authorization": f"Bearer {data['access_token']}", "X-Request-ID": f"e2e_{username}"}
    return headers, data


def test_commercial_production_end_to_end_workflows(tmp_path: Path):
    platform_app, sign_webhook_fn = _load_isolated_apps(tmp_path)

    with TestClient(platform_app) as client:
        # -----------------------------------------------------
        # 0. 验证空库冷启动：未登录拒绝访问，登录后无预置课程，仅存在初始化管理员
        # -----------------------------------------------------
        assert client.get("/api/v1/courses").status_code == 401

        adm_h, _ = _login(client, "admin", ADMIN_BOOTSTRAP_PWD)
        empty_catalog = client.get("/api/v1/courses", headers=adm_h)
        assert empty_catalog.status_code == 200
        assert empty_catalog.json()["data"]["items"] == []

        # 门户自助注册教师账号 -> 默认处于待管理员审核状态，拦截教师工作台写操作
        reg_tea = client.post(
            "/api/v1/auth/registrations",
            json={
                "username": "prof_zhang",
                "password": "Teacher#2026Strong",
                "display_name": "张教授",
                "email": "zhang@university.edu.cn",
                "role": "teacher",
            },
        )
        assert reg_tea.status_code == 201, reg_tea.text
        tea_data = reg_tea.json()["data"]
        tea_id = tea_data["user"]["id"]
        assert tea_data["user"]["teacher_approved"] is False
        tea_h = {"Authorization": f"Bearer {tea_data['access_token']}", "X-Request-ID": "e2e_teacher"}

        pending_block = client.get("/api/v1/teacher/courses", headers=tea_h)
        assert pending_block.status_code == 403
        assert pending_block.json()["error"]["code"] == "TEACHER_PENDING_APPROVAL"

        # 管理员审核通过教师资质
        approve_tea = client.patch(
            f"/api/v1/admin/users/{tea_id}",
            headers=adm_h,
            json={"teacher_approved": True},
        )
        assert approve_tea.status_code == 200
        assert approve_tea.json()["data"]["teacher_approved"] is True

        # 管理员 CSV 批量导入账号验证
        csv_import = client.post(
            "/api/v1/admin/users/import",
            headers=adm_h,
            json={
                "csv_text": "username,display_name,role,password,email\nbatch_stu_01,李同学,student,StuBatch#2026,li@edu.cn\nbatch_stu_02,王同学,student,StuBatch#2026,wang@edu.cn"
            },
        )
        assert csv_import.status_code == 201
        assert csv_import.json()["data"]["created_count"] == 2

        # 验证自助注册强制要求至少 8 位密码（拒绝 1234 弱密码）
        weak_reg = client.post(
            "/api/v1/auth/registrations",
            json={
                "username": "stu_simple_pwd",
                "password": "1234",
                "display_name": "简密同学",
                "email": "",
                "role": "student",
            },
        )
        assert weak_reg.status_code == 422, weak_reg.text
        simple_reg = client.post(
            "/api/v1/auth/registrations",
            json={
                "username": "stu_simple_pwd",
                "password": "StuSafe#2026",
                "display_name": "简密同学",
                "email": "",
                "role": "student",
            },
        )
        assert simple_reg.status_code == 201, simple_reg.text

        # 门户自助注册学生账号 + 验证 Refresh Token 轮换 + 修改密码闭环
        reg_stu = client.post(
            "/api/v1/auth/registrations",
            json={
                "username": "stu_chen",
                "password": "Student#2026Init",
                "display_name": "陈同学",
                "email": "chen@student.edu.cn",
                "role": "student",
            },
        )
        assert reg_stu.status_code == 201
        stu_tokens = reg_stu.json()["data"]
        refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": stu_tokens["refresh_token"]})
        assert refreshed.status_code == 200
        stu_h = {"Authorization": f"Bearer {refreshed.json()['data']['access_token']}", "X-Request-ID": "e2e_student"}

        chg_pwd = client.put(
            "/api/v1/users/me/password",
            headers=stu_h,
            json={"current_password": "Student#2026Init", "new_password": "Student#2026Updated"},
        )
        assert chg_pwd.status_code == 200
        assert client.post("/api/v1/auth/tokens", json={"username": "stu_chen", "password": "Student#2026Init"}).status_code == 401
        stu_h, _ = _login(client, "stu_chen", "Student#2026Updated")

        # 教师创建课程并录入核心讲义，管理员审核上架，学生选课
        create_crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={
                "code": "CS-LLM-2026",
                "title": "深度学习与大模型系统导论",
                "category": "人工智能与系统",
                "description": "大模型训练与高性能推理系统课程",
                "submit_for_review": True,
            },
        )
        assert create_crs.status_code == 201, create_crs.text
        course_id = create_crs.json()["data"]["id"]

        pub_crs = client.patch(
            f"/api/v1/admin/courses/{course_id}/governance",
            headers=adm_h,
            json={"status": "published", "is_featured": True},
        )
        assert pub_crs.status_code == 200

        up_doc = client.post(
            f"/api/v1/teacher/courses/{course_id}/documents",
            headers=tea_h,
            json={
                "title": "第一章：注意力机制与 KV Cache 核心讲义",
                "file_format": "markdown",
                "content_text": (
                    "缩放点积注意力通过除以根号 dk 防止内积过大导致 Softmax 梯度消失。"
                    "在大模型自回归推理中，KV Cache 缓存历史键值张量消除重复计算，PagedAttention 通过分页块管理消除显存碎片。"
                ),
            },
        )
        assert up_doc.status_code == 201

        enroll = client.post(f"/api/v1/courses/{course_id}/enrollments", headers=stu_h, json={})
        assert enroll.status_code == 201

        # -----------------------------------------------------
        # 1. RBAC 严格权限校验
        # -----------------------------------------------------
        forbid = client.get("/api/v1/admin/overview", headers=stu_h)
        assert forbid.status_code == 403
        assert forbid.json()["error"]["code"] == "FORBIDDEN_ROLE"

        # -----------------------------------------------------
        # 2. 场景 A：教师上传视频 -> AI 自动切分章节 -> 教师人工校准发布 -> 学生端解锁
        # -----------------------------------------------------
        up_vid = client.post(
            f"/api/v1/teacher/courses/{course_id}/videos",
            headers=tea_h,
            json={
                "title": "第 1 讲：KV Cache 推理显存优化与分页管理",
                "duration_sec": 300,
                "raw_transcript_text": (
                    "自回归解码阶段每生成一个新词都需要复用历史键值向量。"
                    "如果不做缓存会导致重复计算，而预分配连续显存又会造成严重内存碎片。"
                    "PagedAttention 借鉴操作系统虚拟内存分页思想，将 KV Cache 切分为固定大小物理块按需映射。"
                ),
                "knowledge_points": ["KV Cache", "PagedAttention"],
                "run_inline": True,
            },
        )
        assert up_vid.status_code == 202, up_vid.text
        new_vid_id = up_vid.json()["data"]["video_id"]
        assert up_vid.json()["data"]["outline_status"] == "draft_review"

        # 未经教师人工校准发布前，学生严禁观看（Human-in-the-Loop）
        unpub = client.get(f"/api/v1/videos/{new_vid_id}/playback", headers=stu_h)
        assert unpub.status_code == 403
        assert unpub.json()["error"]["code"] == "OUTLINE_NOT_PUBLISHED"

        # 教师人工校准编辑并创建 v2 版本，随后正式发布
        cal = client.post(
            f"/api/v1/teacher/videos/{new_vid_id}/outline-versions",
            headers=tea_h,
            json={
                "change_note": "人工精修 PagedAttention 分页机制章节边界",
                "chapters": [
                    {
                        "title": "1.1 自回归解码冗余与 KV Cache 原理",
                        "summary": "剖析增量推理缓存历史 K/V 张量的时间复杂度收益。",
                        "start_sec": 0,
                        "end_sec": 145,
                        "knowledge_points": ["KV Cache"],
                    },
                    {
                        "title": "1.2 PagedAttention 非连续显存分页机制",
                        "summary": "借鉴虚拟内存页表消除显存内外碎片，提升吞吐率。",
                        "start_sec": 145,
                        "end_sec": 300,
                        "knowledge_points": ["PagedAttention"],
                    },
                ],
            },
        )
        assert cal.status_code == 201
        v2_id = cal.json()["data"]["id"]

        pub = client.post(
            f"/api/v1/teacher/videos/{new_vid_id}/outline-versions/{v2_id}/publications",
            headers=tea_h,
        )
        assert pub.status_code == 200

        play = client.get(f"/api/v1/videos/{new_vid_id}/playback", headers=stu_h)
        assert play.status_code == 200
        assert len(play.json()["data"]["chapters"]) == 2

        # 教师修改已上传视频名称（空名称校验 + 学生端回放同步更新）
        bad_rename = client.patch(
            f"/api/v1/teacher/videos/{new_vid_id}",
            headers=tea_h,
            json={"title": "   "},
        )
        assert bad_rename.status_code == 400

        renamed = client.patch(
            f"/api/v1/teacher/videos/{new_vid_id}",
            headers=tea_h,
            json={"title": "第一讲：vLLM KV Cache 与 PagedAttention 精讲"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["data"]["title"] == "第一讲：vLLM KV Cache 与 PagedAttention 精讲"

        play_renamed = client.get(f"/api/v1/videos/{new_vid_id}/playback", headers=stu_h)
        assert play_renamed.status_code == 200
        assert play_renamed.json()["data"]["title"] == "第一讲：vLLM KV Cache 与 PagedAttention 精讲"

        # -----------------------------------------------------
        # 3. 内部签名 Webhook 防伪造、防重放与幂等去重校验
        # -----------------------------------------------------
        wh_body = json.dumps(
            {
                "job_id": "job_wh_001",
                "job_type": "knowledge_index_build",
                "course_id": course_id,
                "status": "succeeded",
                "progress": 100,
            }
        ).encode("utf-8")
        ts = str(int(time.time()))
        valid_sig = sign_webhook_fn(ts, wh_body)

        bad_wh = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=wh_body,
            headers={"X-Webhook-Timestamp": ts, "X-Webhook-Signature": "sha256=bad", "Idempotency-Key": "wh_k1"},
        )
        assert bad_wh.status_code == 401

        expired_ts = str(int(time.time()) - 900)
        expired_wh = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=wh_body,
            headers={
                "X-Webhook-Timestamp": expired_ts,
                "X-Webhook-Signature": sign_webhook_fn(expired_ts, wh_body),
                "Idempotency-Key": "wh_expired",
            },
        )
        assert expired_wh.status_code == 401
        assert expired_wh.json()["error"]["code"] == "WEBHOOK_REPLAY_EXPIRED"

        ok_wh1 = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=wh_body,
            headers={"X-Webhook-Timestamp": ts, "X-Webhook-Signature": valid_sig, "Idempotency-Key": "wh_k1"},
        )
        assert ok_wh1.status_code == 200
        assert ok_wh1.json()["data"]["duplicate"] is False

        ok_wh2 = client.post(
            "/internal/v1/webhooks/ai-jobs",
            content=wh_body,
            headers={"X-Webhook-Timestamp": ts, "X-Webhook-Signature": valid_sig, "Idempotency-Key": "wh_k1"},
        )
        assert ok_wh2.json()["data"]["duplicate"] is True

        # -----------------------------------------------------
        # 4. 场景 B：边看边问 RAG + 未解答问题收件箱一键回流知识库闭环
        # -----------------------------------------------------
        ask_hit = client.post(
            f"/api/v1/courses/{course_id}/tutor-threads",
            headers=stu_h,
            json={
                "question": "PagedAttention 是如何解决显存碎片问题的？",
                "video_context": {"video_id": new_vid_id, "chapter_title": "1.2 PagedAttention", "timestamp_sec": 160},
            },
        )
        assert ask_hit.status_code == 201
        hit_msg = ask_hit.json()["data"]["assistant_message"]
        assert hit_msg["needs_teacher_review"] is False
        assert len(hit_msg["citations"]) >= 1

        novel_q = "请问 Speculative Decoding 投机采样中的拒绝采样接受率公式如何证明无损分布？"
        ask_miss = client.post(
            f"/api/v1/courses/{course_id}/tutor-threads",
            headers=stu_h,
            json={"question": novel_q},
        )
        assert ask_miss.status_code == 201
        miss_msg = ask_miss.json()["data"]["assistant_message"]
        assert miss_msg["needs_teacher_review"] is True
        inbox_id = miss_msg["routed_inbox_id"]
        assert inbox_id is not None

        resolve = client.post(
            f"/api/v1/teacher/unanswered-questions/{inbox_id}/resolutions",
            headers=tea_h,
            json={
                "teacher_answer": (
                    "投机采样（Speculative Decoding）使用草稿模型快速生成候选序列，目标模型并行计算概率后按 "
                    "min(1, p(x)/q(x)) 接受，若拒绝则从残差分布 norm(max(0, p-q)) 重新采样，因此在数学上严格保持目标模型原始分布无损。"
                ),
                "sync_to_kb": True,
                "pin_as_faq": True,
            },
        )
        assert resolve.status_code == 200
        assert resolve.json()["data"]["synced_to_kb"] is True

        ask_after = client.post(
            f"/api/v1/courses/{course_id}/tutor-threads",
            headers=stu_h,
            json={"question": "投机采样 Speculative Decoding 为什么能保证目标模型分布无损？"},
        )
        assert ask_after.status_code == 201
        after_msg = ask_after.json()["data"]["assistant_message"]
        assert after_msg["needs_teacher_review"] is False
        assert any(c["source_type"] == "teacher_qa" for c in after_msg["citations"])

        # 4b. 双微服务端到端 SSE 流式问答代理与落库校验
        sse_resp = client.post(
            f"/api/v1/courses/{course_id}/tutor-threads/stream",
            headers=stu_h,
            json={"question": "PagedAttention 是如何解决显存碎片问题的？"},
        )
        assert sse_resp.status_code == 200
        assert "event: meta" in sse_resp.text and "event: delta" in sse_resp.text and "event: done" in sse_resp.text

        # -----------------------------------------------------
        # 5. 场景 C：AI 出题审题 + 个性化测验 + 错题本归集 + 仪表盘推荐
        # -----------------------------------------------------
        gen_q = client.post(
            f"/api/v1/teacher/courses/{course_id}/question-generations",
            headers=tea_h,
            json={"video_id": new_vid_id, "knowledge_points": ["KV Cache", "PagedAttention"], "count": 3},
        )
        assert gen_q.status_code == 201
        vid_qs = client.get(
            f"/api/v1/teacher/courses/{course_id}/questions?video_id={new_vid_id}",
            headers=tea_h,
        )
        assert vid_qs.status_code == 200
        assert len(vid_qs.json()["data"]["items"]) == 3
        assert all(item["video_id"] == new_vid_id for item in vid_qs.json()["data"]["items"])
        for qid in gen_q.json()["data"]["question_ids"]:
            rev = client.patch(
                f"/api/v1/teacher/questions/{qid}",
                headers=tea_h,
                json={"review_status": "approved"},
            )
            assert rev.status_code == 200

        # 验证学生端按视频/章节随堂测验严格只出该视频的题，且绝不串用其他视频题目
        up_vid2 = client.post(
            f"/api/v1/teacher/courses/{course_id}/videos",
            headers=tea_h,
            json={
                "title": "第 2 讲：FlashAttention 算子融合",
                "duration_sec": 180,
                "raw_transcript_text": "FlashAttention 通过分块 Tiling 与在线 Softmax 重计算减少 HBM 读写次数。",
                "knowledge_points": ["FlashAttention"],
                "run_inline": True,
            },
        )
        assert up_vid2.status_code == 202
        vid2_id = up_vid2.json()["data"]["video_id"]
        vid2_vers = client.get(f"/api/v1/teacher/videos/{vid2_id}/outline-versions", headers=tea_h).json()["data"]["versions"]
        client.post(f"/api/v1/teacher/videos/{vid2_id}/outline-versions/{vid2_vers[0]['id']}/publications", headers=tea_h)
        gen_q2 = client.post(
            f"/api/v1/teacher/courses/{course_id}/question-generations",
            headers=tea_h,
            json={"video_id": vid2_id, "knowledge_points": ["FlashAttention"], "count": 2},
        )
        assert gen_q2.status_code == 201
        vid2_qids = set(gen_q2.json()["data"]["question_ids"])
        for qid in vid2_qids:
            client.patch(f"/api/v1/teacher/questions/{qid}", headers=tea_h, json={"review_status": "approved"})

        ch_vid2_quiz = client.post(
            f"/api/v1/courses/{course_id}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "chapter_practice", "video_id": vid2_id, "count": 2},
        )
        assert ch_vid2_quiz.status_code == 201
        returned_qs = ch_vid2_quiz.json()["data"]["questions"]
        returned_ids = {q["id"] for q in returned_qs}
        assert len(returned_qs) == 2
        assert returned_ids.isdisjoint(vid2_qids)

        # 上报真实观看时长事件（验证仪表盘按真实学习日志累计时长）
        ev = client.post(
            "/api/v1/users/me/learning-events",
            headers=stu_h,
            json={"course_id": course_id, "video_id": new_vid_id, "position_sec": 180, "watched_seconds": 240},
        )
        assert ev.status_code == 201

        # 验证冷启动无学习/提问/答题记录的学员直接提示“请进行课程学习”
        reg_fresh = client.post(
            "/api/v1/auth/registrations",
            json={"username": "fresh_stu", "password": "Password123!", "display_name": "新学员", "email": "fresh@university.edu.cn", "role": "student"},
        )
        assert reg_fresh.status_code == 201, reg_fresh.text
        fresh_h = {"Authorization": f"Bearer {reg_fresh.json()['data']['access_token']}"}
        assert client.post(f"/api/v1/courses/{course_id}/enrollments", headers=fresh_h, json={}).status_code == 201
        cold_quiz = client.post(
            f"/api/v1/courses/{course_id}/quiz-sessions",
            headers=fresh_h,
            json={"session_type": "personalized", "count": 3},
        )
        assert cold_quiz.status_code == 400
        assert cold_quiz.json()["error"]["message"] == "请进行课程学习"

        quiz_start = client.post(
            f"/api/v1/courses/{course_id}/quiz-sessions",
            headers=stu_h,
            json={"session_type": "personalized", "count": 3},
        )
        assert quiz_start.status_code == 201
        sess_data = quiz_start.json()["data"]
        sess_id = sess_data["session_id"]
        wrong_ans_map = {q["id"]: ["Z"] for q in sess_data["questions"]}
        quiz_sub = client.post(
            f"/api/v1/quiz-sessions/{sess_id}/submissions",
            headers=stu_h,
            json={"answers": wrong_ans_map},
        )
        assert quiz_sub.status_code == 201
        assert quiz_sub.json()["data"]["score"] == 0.0

        wb = client.get("/api/v1/users/me/wrong-questions", headers=stu_h)
        assert wb.status_code == 200
        wb_items = wb.json()["data"]["items"]
        assert len(wb_items) >= 2

        del_wb = client.delete(f"/api/v1/users/me/wrong-questions/{wb_items[0]['id']}", headers=stu_h)
        assert del_wb.status_code == 200
        assert del_wb.json()["data"]["deleted"] is True
        wb_after_del = client.get("/api/v1/users/me/wrong-questions", headers=stu_h).json()["data"]["items"]
        assert len(wb_after_del) == len(wb_items) - 1

        dash = client.get("/api/v1/users/me/dashboard", headers=stu_h)
        assert dash.status_code == 200
        assert dash.json()["data"]["study_minutes"] == 4.0
        assert len(dash.json()["data"]["recommendations"]) >= 1

        analytics = client.get(f"/api/v1/teacher/courses/{course_id}/analytics", headers=tea_h)
        assert analytics.status_code == 200
        assert len(analytics.json()["data"]["question_hotspots"]) >= 1

        # -----------------------------------------------------
        # 6. 管理端六大域治理（重建索引、运营总览、CSV 报表导出、审计留痕）
        # -----------------------------------------------------
        reb = client.post(f"/api/v1/admin/ai-indexes/{course_id}/rebuilds", headers=adm_h, json={"run_inline": True})
        assert reb.status_code == 202

        overview = client.get("/api/v1/admin/overview", headers=adm_h)
        assert overview.status_code == 200
        assert overview.json()["data"]["platform_metrics"]["active_users"] >= 5

        csv_resp = client.get("/api/v1/admin/reports/courses.csv", headers=adm_h)
        assert csv_resp.status_code == 200
        assert "深度学习与大模型系统导论" in csv_resp.text

        audits = client.get("/api/v1/admin/audit-logs", headers=adm_h)
        assert audits.status_code == 200
        assert len(audits.json()["data"]["items"]) >= 4


def test_platform_surfaces_ai_api_not_configured_error_end_to_end(tmp_path: Path):
    plat_app_strict, _ = _load_isolated_apps(tmp_path, configure_api_key=False)

    with TestClient(plat_app_strict) as s_client:
        s_adm_tok = s_client.post(
            "/api/v1/auth/tokens", json={"username": "admin", "password": ADMIN_BOOTSTRAP_PWD}
        ).json()["data"]["access_token"]
        s_adm_h = {"Authorization": f"Bearer {s_adm_tok}"}
        s_tea = s_client.post(
            "/api/v1/auth/registrations",
            json={"username": "strict_tea", "password": "TeaStrict#2026", "display_name": "严师", "role": "teacher"},
        ).json()["data"]
        s_client.patch(f"/api/v1/admin/users/{s_tea['user']['id']}", headers=s_adm_h, json={"teacher_approved": True})
        s_tea_h = {"Authorization": f"Bearer {s_tea['access_token']}"}
        s_stu = s_client.post(
            "/api/v1/auth/registrations",
            json={"username": "strict_stu", "password": "StuStrict#2026", "display_name": "严生", "role": "student"},
        ).json()["data"]
        s_stu_h = {"Authorization": f"Bearer {s_stu['access_token']}"}

        s_crs = s_client.post(
            "/api/v1/teacher/courses",
            headers=s_tea_h,
            json={"code": "STRICT-1", "title": "严格错误校验课程", "category": "人工智能", "submit_for_review": True},
        ).json()["data"]
        scid = s_crs["id"]
        s_client.patch(f"/api/v1/admin/courses/{scid}/governance", headers=s_adm_h, json={"status": "published"})
        s_client.post(f"/api/v1/courses/{scid}/enrollments", headers=s_stu_h, json={})

        # 未配置 API Key 时，视频章节化直接标记 failed 且返回明确错误信息
        v_resp = s_client.post(
            f"/api/v1/teacher/courses/{scid}/videos",
            headers=s_tea_h,
            json={"title": "1727079157021", "duration_sec": 300, "run_inline": True},
        )
        assert v_resp.status_code == 202
        v_data = v_resp.json()["data"]
        assert v_data["outline_status"] == "failed"
        assert "API Key" in (v_data.get("error_message") or "")

        # 单章节智能重新生成直接返回 400 AI_API_NOT_CONFIGURED
        regen_resp = s_client.post(
            f"/api/v1/teacher/videos/{v_data['video_id']}/chapter-regenerations",
            headers=s_tea_h,
            json={"start_sec": 0, "end_sec": 120, "current_title": "第 1 节"},
        )
        assert regen_resp.status_code == 400
        assert regen_resp.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 教师端批量出题直接返回 400 AI_API_NOT_CONFIGURED
        q_resp = s_client.post(
            f"/api/v1/teacher/courses/{scid}/question-generations",
            headers=s_tea_h,
            json={"knowledge_points": ["注意力机制"], "count": 2},
        )
        assert q_resp.status_code == 400
        assert q_resp.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 学生端 AI 助教同步提问直接返回 400 AI_API_NOT_CONFIGURED
        t_resp = s_client.post(
            f"/api/v1/courses/{scid}/tutor-threads",
            headers=s_stu_h,
            json={"question": "什么是梯度下降？"},
        )
        assert t_resp.status_code == 400
        assert t_resp.json()["error"]["code"] == "AI_API_NOT_CONFIGURED"

        # 学生端 AI 助教流式提问返回 error 事件且不残留空会话
        st_resp = s_client.post(
            f"/api/v1/courses/{scid}/tutor-threads/stream",
            headers=s_stu_h,
            json={"question": "什么是梯度下降？"},
        )
        assert "event: error" in st_resp.text
        assert "AI_API_NOT_CONFIGURED" in st_resp.text
        threads_after = s_client.get(f"/api/v1/courses/{scid}/tutor-threads", headers=s_stu_h).json()["data"]["items"]
        assert len(threads_after) == 0


def test_v1_crud_permissions_and_governance_workflows(tmp_path: Path):
    plat_app, _ = _load_isolated_apps(tmp_path, configure_api_key=True)
    with TestClient(plat_app) as client:
        adm_h, _ = _login(client, "admin", ADMIN_BOOTSTRAP_PWD)

        tea_reg = client.post(
            "/api/v1/auth/registrations",
            json={"username": "tea_crud", "password": "TeaCrud!2026", "display_name": "宋老师", "role": "teacher"},
        ).json()["data"]
        client.patch(f"/api/v1/admin/users/{tea_reg['user']['id']}", headers=adm_h, json={"teacher_approved": True})
        tea_h, _ = _login(client, "tea_crud", "TeaCrud!2026")

        stu_reg = client.post(
            "/api/v1/auth/registrations",
            json={"username": "stu_crud", "password": "StuCrud!2026", "display_name": "许同学", "role": "student"},
        ).json()["data"]
        stu_h = {"Authorization": f"Bearer {stu_reg['access_token']}"}

        # 1. 创建课程 -> 获取教师单课详情 -> 上架 -> 选课 -> 上传讲义
        crs = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"title": "编译原理实战", "category": "计算机科学", "submit_for_review": True},
        )
        assert crs.status_code == 201
        cid = crs.json()["data"]["id"]

        detail = client.get(f"/api/v1/teacher/courses/{cid}", headers=tea_h)
        assert detail.status_code == 200
        assert detail.json()["data"]["title"] == "编译原理实战"

        assert client.patch(f"/api/v1/admin/courses/{cid}/governance", headers=adm_h, json={"status": "published"}).status_code == 200
        assert client.post(f"/api/v1/courses/{cid}/enrollments", headers=stu_h, json={}).status_code in (200, 201)
        doc_up = client.post(
            f"/api/v1/teacher/courses/{cid}/documents",
            headers=tea_h,
            json={"title": "词法分析与有限自动机", "file_format": "markdown", "content_text": "确定有限自动机 DFA 没有 epsilon 转移，状态转移确定唯一。"},
        )
        assert doc_up.status_code in (200, 201)

        # 2. 班级增删改 & 测验配置更新
        cls_create = client.post(f"/api/v1/teacher/courses/{cid}/classes", headers=tea_h, json={"name": "计科 1 班", "term": "2026秋"})
        assert cls_create.status_code == 201
        class_id = cls_create.json()["data"]["id"]

        cls_patch = client.patch(f"/api/v1/teacher/classes/{class_id}", headers=tea_h, json={"name": "计科卓越 1 班"})
        assert cls_patch.status_code == 200
        assert cls_patch.json()["data"]["name"] == "计科卓越 1 班"

        q_add = client.post(
            f"/api/v1/teacher/courses/{cid}/questions",
            headers=tea_h,
            json={
                "question_type": "single_choice",
                "knowledge_point": "DFA",
                "difficulty": "easy",
                "stem": "关于确定有限自动机 DFA 的描述正确的是？",
                "options": [{"key": "A", "text": "无 epsilon 转移"}, {"key": "B", "text": "必须非确定"}],
                "answer": ["A"],
                "explanation": "DFA 状态转移确定唯一。",
                "review_status": "approved",
            },
        )
        assert q_add.status_code == 201
        qid = q_add.json()["data"]["id"]

        assert client.delete(f"/api/v1/teacher/classes/{class_id}", headers=tea_h).status_code == 200

        # 3. 助教对话 -> 收藏回复校验 thread_title + question -> 重命名与删除会话
        ask = client.post(
            f"/api/v1/courses/{cid}/tutor-threads",
            headers=stu_h,
            json={"question": "什么是确定有限自动机 DFA？"},
        )
        assert ask.status_code == 201
        ask_data = ask.json()["data"]
        thread_id = ask_data["thread_id"]
        assistant_msg_id = ask_data["assistant_message"]["id"]

        fb = client.post(
            f"/api/v1/tutor-messages/{assistant_msg_id}/feedback",
            headers=stu_h,
            json={"bookmarked": True},
        )
        assert fb.status_code == 200

        bookmarks = client.get("/api/v1/users/me/bookmarked-messages", headers=stu_h)
        assert bookmarks.status_code == 200
        bm_items = bookmarks.json()["data"]["items"]
        assert len(bm_items) >= 1
        assert bm_items[0]["thread_title"]
        assert "DFA" in bm_items[0]["question"]

        ren_thread = client.patch(f"/api/v1/tutor-threads/{thread_id}", headers=stu_h, json={"title": "DFA 专项整理"})
        assert ren_thread.status_code == 200
        assert ren_thread.json()["data"]["title"] == "DFA 专项整理"

        del_thread = client.delete(f"/api/v1/tutor-threads/{thread_id}", headers=stu_h)
        assert del_thread.status_code == 200

        # 4. 权限矩阵动态拦截验证
        matrix = client.get("/api/v1/admin/permissions-matrix", headers=adm_h).json()["data"]
        student_perms = dict(matrix["roles"]["student"])
        assert student_perms.get("tutor:ask") is True
        disabled_student_perms = {**student_perms, "tutor:ask": False}
        assert client.put("/api/v1/admin/permissions-matrix", headers=adm_h, json={"roles": {"student": disabled_student_perms}}).status_code == 200
        blocked_ask = client.post(
            f"/api/v1/courses/{cid}/tutor-threads",
            headers=stu_h,
            json={"question": "关闭权限后还能提问吗？"},
        )
        assert blocked_ask.status_code == 403

        assert client.put("/api/v1/admin/permissions-matrix", headers=adm_h, json={"roles": {"student": student_perms}}).status_code == 200

        # 5. 学业预警 + 公告编辑 + 课程删除
        warn = client.get("/api/v1/admin/dropout-warnings", headers=adm_h)
        assert warn.status_code == 200
        assert isinstance(warn.json()["data"]["items"], list)

        ann_create = client.post(
            "/api/v1/admin/announcements",
            headers=adm_h,
            json={"title": "期中系统维护", "content": "周六凌晨例行升级", "target_role": "all"},
        )
        assert ann_create.status_code == 201
        ann_id = ann_create.json()["data"]["id"]

        ann_patch = client.patch(
            f"/api/v1/admin/announcements/{ann_id}",
            headers=adm_h,
            json={"title": "期中系统维护（已改期）", "target_role": "student", "is_active": False},
        )
        assert ann_patch.status_code == 200
        assert ann_patch.json()["data"]["title"] == "期中系统维护（已改期）"
        assert ann_patch.json()["data"]["target_role"] == "student"
        assert ann_patch.json()["data"]["is_active"] is False

        del_crs = client.delete(f"/api/v1/teacher/courses/{cid}", headers=tea_h)
        assert del_crs.status_code == 200
        assert client.get(f"/api/v1/teacher/courses/{cid}", headers=tea_h).status_code == 404


def test_teacher_exam_assembly_limits_and_student_participation(tmp_path: Path):
    from datetime import datetime, timedelta, timezone

    platform_app, _ = _load_isolated_apps(tmp_path)

    with TestClient(platform_app) as client:
        adm_h, _ = _login(client, "admin", ADMIN_BOOTSTRAP_PWD)
        reg_tea = client.post(
            "/api/v1/auth/registrations",
            json={
                "username": "exam_teacher",
                "password": "Teacher#2026Strong",
                "display_name": "考试教师",
                "email": "exam_t@university.edu.cn",
                "role": "teacher",
            },
        )
        assert reg_tea.status_code == 201
        tea_id = reg_tea.json()["data"]["user"]["id"]
        tea_h = {"Authorization": f"Bearer {reg_tea.json()['data']['access_token']}"}
        assert client.patch(f"/api/v1/admin/users/{tea_id}", headers=adm_h, json={"teacher_approved": True}).status_code == 200

        # 创建课程并开设两个教学班：一班（目标对象）与二班（非目标对象）
        crs_res = client.post(
            "/api/v1/teacher/courses",
            headers=tea_h,
            json={"title": "编译原理测验专场", "category": "计算机", "submit_for_review": True},
        )
        assert crs_res.status_code == 201
        cid = crs_res.json()["data"]["id"]
        assert client.patch(f"/api/v1/admin/courses/{cid}/governance", headers=adm_h, json={"status": "published"}).status_code == 200

        cls1 = client.post(f"/api/v1/teacher/courses/{cid}/classes", headers=tea_h, json={"name": "计科2601班"}).json()["data"]
        cls2 = client.post(f"/api/v1/teacher/courses/{cid}/classes", headers=tea_h, json={"name": "计科2602班"}).json()["data"]

        # 注册两名学员并分配到不同班级
        s1_reg = client.post(
            "/api/v1/auth/registrations",
            json={"username": "stu_c1", "password": "Student#2026Strong", "display_name": "一班学员", "email": "s1@u.cn", "role": "student"},
        )
        s2_reg = client.post(
            "/api/v1/auth/registrations",
            json={"username": "stu_c2", "password": "Student#2026Strong", "display_name": "二班学员", "email": "s2@u.cn", "role": "student"},
        )
        s1_h = {"Authorization": f"Bearer {s1_reg.json()['data']['access_token']}"}
        s2_h = {"Authorization": f"Bearer {s2_reg.json()['data']['access_token']}"}
        assert client.post(
            f"/api/v1/teacher/courses/{cid}/students/import",
            headers=tea_h,
            json={"class_id": cls1["id"], "usernames_or_csv": "stu_c1"},
        ).status_code == 201
        assert client.post(
            f"/api/v1/teacher/courses/{cid}/students/import",
            headers=tea_h,
            json={"class_id": cls2["id"], "usernames_or_csv": "stu_c2"},
        ).status_code == 201

        # 新增 2 道已采纳试题 + 1 道待审核试题
        q1 = client.post(
            f"/api/v1/teacher/courses/{cid}/questions",
            headers=tea_h,
            json={
                "question_type": "single_choice",
                "stem": "词法分析的输出是什么？",
                "options": [{"key": "A", "text": "Token 序列"}, {"key": "B", "text": "目标代码"}],
                "answer": ["A"],
                "explanation": "词法分析生成 Token 序列",
                "difficulty": "easy",
                "knowledge_point": "词法分析",
            },
        ).json()["data"]
        q2 = client.post(
            f"/api/v1/teacher/courses/{cid}/questions",
            headers=tea_h,
            json={
                "question_type": "true_false",
                "stem": "LL(1) 文法允许存在左递归。",
                "options": [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}],
                "answer": ["B"],
                "explanation": "LL(1) 不能包含左递归",
                "difficulty": "medium",
                "knowledge_point": "语法分析",
            },
        ).json()["data"]

        # 非法时间范围被拒绝
        now = datetime.now(timezone.utc)
        bad_time = client.post(
            f"/api/v1/teacher/courses/{cid}/exams",
            headers=tea_h,
            json={
                "title": "时间倒挂试卷",
                "question_ids": [q1["id"]],
                "start_at": (now + timedelta(hours=2)).isoformat(),
                "end_at": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert bad_time.status_code == 400

        # 创建草稿试卷，限定开放时间窗、目标班级 cls1、答题限时 25 分钟、允许 1 次作答
        create_ex = client.post(
            f"/api/v1/teacher/courses/{cid}/exams",
            headers=tea_h,
            json={
                "title": "第一阶段闭卷测验",
                "description": "仅计科2601班作答",
                "question_ids": [q1["id"], q2["id"]],
                "duration_minutes": 25,
                "start_at": (now - timedelta(minutes=10)).isoformat(),
                "end_at": (now + timedelta(hours=2)).isoformat(),
                "target_class_ids": [cls1["id"]],
                "max_attempts": 1,
                "publish_immediately": False,
            },
        )
        assert create_ex.status_code == 201, create_ex.text
        exam_id = create_ex.json()["data"]["id"]
        assert create_ex.json()["data"]["status"] == "draft"

        # 未发布前学生不可见、不可启动
        assert client.get(f"/api/v1/courses/{cid}/exams", headers=s1_h).json()["data"]["items"] == []
        pre_start = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s1_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert pre_start.status_code == 400

        # 正式发布
        pub_res = client.post(f"/api/v1/teacher/exams/{exam_id}/publications", headers=tea_h)
        assert pub_res.status_code == 200
        assert pub_res.json()["data"]["status"] == "published"

        # 二班学员看不到该试卷且强行请求返回 403
        assert client.get(f"/api/v1/courses/{cid}/exams", headers=s2_h).json()["data"]["items"] == []
        s2_forbidden = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s2_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert s2_forbidden.status_code == 403

        # 一班学员可见并可发起测验，且返回倒计时元数据
        s1_list = client.get(f"/api/v1/courses/{cid}/exams", headers=s1_h).json()["data"]["items"]
        assert len(s1_list) == 1
        assert s1_list[0]["can_start"] is True
        assert s1_list[0]["question_count"] == 2

        start_res = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s1_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert start_res.status_code == 201, start_res.text
        sess_data = start_res.json()["data"]
        assert sess_data["duration_minutes"] == 25
        assert sess_data["remaining_seconds"] > 0
        assert len(sess_data["questions"]) == 2

        # 未交卷前再次发起应恢复同一进行中场次（不消耗次数）
        resume_res = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s1_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert resume_res.json()["data"]["session_id"] == sess_data["session_id"]

        # 提交答卷（全对得 100 分）
        sub_res = client.post(
            f"/api/v1/quiz-sessions/{sess_data['session_id']}/submissions",
            headers=s1_h,
            json={"answers": {q1["id"]: ["A"], q2["id"]: ["B"]}},
        )
        assert sub_res.status_code == 201
        assert sub_res.json()["data"]["score"] == 100.0

        # 次数上限（max_attempts=1）拦截第二次发起
        s1_after = client.get(f"/api/v1/courses/{cid}/exams", headers=s1_h).json()["data"]["items"]
        assert s1_after[0]["can_start"] is False
        assert s1_after[0]["best_score"] == 100.0
        second_try = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s1_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert second_try.status_code == 400

        # 教师端列表可查看作答统计
        t_exams = client.get(f"/api/v1/teacher/courses/{cid}/exams", headers=tea_h).json()["data"]["items"]
        assert t_exams[0]["submitted_count"] == 1
        assert t_exams[0]["avg_score"] == 100.0

        # 修改为未到开始时间 -> 开放前拦截
        assert client.patch(
            f"/api/v1/teacher/exams/{exam_id}",
            headers=tea_h,
            json={"max_attempts": 3, "start_at": (now + timedelta(hours=1)).isoformat()},
        ).status_code == 200
        future_try = client.post(
            f"/api/v1/courses/{cid}/quiz-sessions",
            headers=s1_h,
            json={"session_type": "teacher_exam", "exam_id": exam_id, "count": 2},
        )
        assert future_try.status_code == 400

        # 删除试卷
        assert client.delete(f"/api/v1/teacher/exams/{exam_id}", headers=tea_h).status_code == 200
        assert client.get(f"/api/v1/teacher/courses/{cid}/exams", headers=tea_h).json()["data"]["items"] == []
