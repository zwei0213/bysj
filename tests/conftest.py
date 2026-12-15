"""全局离线 pytest 测试套件的 `litellm` 确定性桩实现（仅用于测试环境，不进入生产代码）。"""
import ast
import hashlib
import json
import math
import re
import sys
from types import ModuleType, SimpleNamespace
import pytest


def _test_hash_embedding(text: str, dim: int = 64) -> list[float]:
    vec = [0.0] * dim
    tokens = re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]{1,2}", (text or "").lower()) or ["empty"]
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def _build_mock_chapters(user_msg: str) -> str:
    dur_m = re.search(r"总时长秒：(\d+)", user_msg)
    dur = max(1, int(dur_m.group(1))) if dur_m else 300
    segs_m = re.search(r"代表性字幕）：\n(\[.*\])\s*$", user_msg, re.DOTALL)
    segs: list[dict] = []
    if segs_m:
        try:
            segs = ast.literal_eval(segs_m.group(1))
        except Exception:
            segs = []

    if len(segs) >= 2:
        n_groups = min(4, max(2, len(segs) // 2 or 2), dur)
        step = max(1, len(segs) // n_groups)
        chapters = []
        cursor = 0
        for i in range(n_groups):
            chunk = segs[i * step :] if i == n_groups - 1 else segs[i * step : (i + 1) * step]
            start = 0 if i == 0 else max(cursor, min(int(chunk[0].get("start_sec", cursor)), dur - (n_groups - i)))
            end = dur if i == n_groups - 1 else max(start + 1, min(int(chunk[-1].get("end_sec", start + 1)), dur - (n_groups - 1 - i)))
            cursor = end
            text = " ".join(str(s.get("text", "")).strip() for s in chunk).strip()
            chapters.append({
                "order_index": i + 1,
                "title": f"第 {i + 1} 节：{(text[:14] or '核心知识讲解')}",
                "summary": (text[:100] or "本节讲解课程核心理论与工程实现要点。"),
                "start_sec": start,
                "end_sec": end,
                "knowledge_points": [text[:10] or f"知识点{i + 1}"],
            })
        return json.dumps(chapters, ensure_ascii=False)

    mid = max(1, dur // 2)
    return json.dumps(
        [
            {"order_index": 1, "title": "第 1 节：核心概念导入", "summary": "梳理核心定义与研究问题。", "start_sec": 0, "end_sec": mid, "knowledge_points": ["核心概念"]},
            {"order_index": 2, "title": "第 2 节：机制分析与实践", "summary": "详解关键推导与边界权衡。", "start_sec": mid, "end_sec": max(mid + 1, dur), "knowledge_points": ["边界分析"]},
        ],
        ensure_ascii=False,
    )


def _build_mock_single_chapter(user_msg: str) -> str:
    instr_m = re.search(r"教师重生成指令：(.+)", user_msg)
    old_m = re.search(r"原章节标题：(.+)", user_msg)
    txt_m = re.search(r"区间转写字幕：(.+)", user_msg, re.DOTALL)
    instr = instr_m.group(1).strip() if instr_m else ""
    old_t = old_m.group(1).strip() if old_m else "核心章节"
    txt = (txt_m.group(1).strip()[:100] if txt_m else "") or old_t
    title = f"{old_t}（{instr[:12]}）" if instr and instr != "提炼更准确的学术标题与核心摘要" else f"精修：{old_t}"
    return json.dumps(
        {
            "title": title,
            "summary": f"结合课程内容精修总结：{txt}",
            "knowledge_points": [instr[:10] if instr else old_t[:10]],
        },
        ensure_ascii=False,
    )


def _build_mock_questions(user_msg: str) -> str:
    topics_m = re.search(r"目标知识点:\s*(\[.*?\])", user_msg)
    types_m = re.search(r"允许题型:\s*(\[.*?\])", user_msg)
    count_m = re.search(r"题量:\s*(\d+)", user_msg)
    diff_m = re.search(r"难度偏好:\s*(\S+)", user_msg)
    ch_m = re.search(r"可选关联章节 ID（[^）]*）：([^\n]+)", user_msg)

    topics = ast.literal_eval(topics_m.group(1)) if topics_m else ["核心概念"]
    q_types = ast.literal_eval(types_m.group(1)) if types_m else ["single_choice"]
    count = int(count_m.group(1)) if count_m else 2
    diff_pref = diff_m.group(1).strip() if diff_m else "mixed"
    diffs = ["easy", "medium", "hard"]

    ch_id = None
    if ch_m:
        first_pair = ch_m.group(1).split("|")[0].strip()
        if ":" in first_pair:
            ch_id = first_pair.split(":", 1)[0].strip()

    snippets = re.findall(r"\[参考片段[^\]]+\]\n(.+)", user_msg)
    questions = []
    for idx in range(count):
        topic = str(topics[idx % len(topics)])
        qt = str(q_types[idx % len(q_types)])
        diff = diffs[idx % len(diffs)] if diff_pref == "mixed" else diff_pref
        snip = (snippets[idx % len(snippets)][:70] if snippets else f"{topic}的核心原理与约束条件")
        if qt == "true_false":
            questions.append({
                "question_type": "true_false",
                "stem": f"判断正误：围绕「{topic}」，{snip}。",
                "options": [{"key": "A", "text": "正确"}, {"key": "B", "text": "错误"}],
                "answer": ["A" if idx % 2 == 0 else "B"],
                "explanation": f"依据参考资料：{snip}",
                "difficulty": diff,
                "knowledge_point": topic,
                "chapter_id": ch_id,
            })
        elif qt == "multiple_choice":
            questions.append({
                "question_type": "multiple_choice",
                "stem": f"关于「{topic}」，下列哪些描述符合课程讲义？（多选）",
                "options": [
                    {"key": "A", "text": f"核心原理包含：{snip}"},
                    {"key": "B", "text": f"应用「{topic}」需综合评估边界约束"},
                    {"key": "C", "text": f"需关注「{topic}」的复杂度权衡"},
                    {"key": "D", "text": "可完全忽略输入规模与前置假设"},
                ],
                "answer": ["A", "B", "C"],
                "explanation": f"选项 A/B/C 符合课程参考资料：{snip}",
                "difficulty": diff,
                "knowledge_point": topic,
                "chapter_id": ch_id,
            })
        else:
            questions.append({
                "question_type": "single_choice",
                "stem": f"关于「{topic}」，下列哪一项描述最准确？",
                "options": [
                    {"key": "A", "text": f"核心依据为：{snip}"},
                    {"key": "B", "text": "无需任何前置约束或理论推导"},
                    {"key": "C", "text": "与当前课程知识体系毫无关联"},
                    {"key": "D", "text": "在所有边界条件下结果恒定"},
                ],
                "answer": ["A"],
                "explanation": f"根据课程讲义与参考资料：{snip}",
                "difficulty": diff,
                "knowledge_point": topic,
                "chapter_id": ch_id,
            })
    return json.dumps(questions, ensure_ascii=False)


def _build_mock_tutor_reply(sys_msg: str, user_msg: str) -> str:
    corr_m = re.search(r"教师/管理员核准标准答案[:：]\s*(.+)", user_msg)
    snips = re.findall(r"\[资料\d+:\s*([^\]]+)\]\n([^\n]+)", user_msg)
    q_m = re.search(r"学生提问：(.+)$", user_msg, re.DOTALL)
    question = q_m.group(1).strip() if q_m else user_msg[:40]
    parts = [f"针对问题「{question[:30]}」："]
    if corr_m:
        parts.append(f"依据课程人工核准纠偏标准结论：{corr_m.group(1).strip()}")
    if snips:
        for title, body in snips[:2]:
            parts.append(f"根据《{title.strip()}》：{body.strip()}")
    elif "课程讲义外的拓展补充" in sys_msg:
        parts.append("（注：该部分属于课程讲义外的拓展补充，基于通用学科原理为您解析核心假设与边界条件。）")
    else:
        parts.append("请结合课程讲义中的核心定义与边界条件进行系统理解。")
    return "\n".join(parts)


@pytest.fixture(autouse=True)
def _mock_litellm_for_tests(monkeypatch):
    fake_mod = ModuleType("litellm")

    def _fake_embedding(input, **kwargs):
        items = list(input)
        return SimpleNamespace(data=[{"index": i, "embedding": _test_hash_embedding(t)} for i, t in enumerate(items)])

    async def _fake_aembedding(input, **kwargs):
        items = list(input)
        return SimpleNamespace(data=[{"index": i, "embedding": _test_hash_embedding(t)} for i, t in enumerate(items)])

    async def _fake_acompletion(messages, stream=False, **kwargs):
        sys_msg = ""
        usr_msg = ""
        for m in messages:
            if m.get("role") == "system":
                sys_msg = str(m.get("content") or "")
            elif m.get("role") == "user":
                content = m.get("content")
                if isinstance(content, list):
                    usr_msg = "__VISION_OCR__"
                else:
                    usr_msg = str(content or "")

        if usr_msg == "__VISION_OCR__":
            text = "# OCR Extracted Text"
        elif "JSON 数组（2~8 个章节）" in sys_msg:
            text = _build_mock_chapters(usr_msg)
        elif "单章节的 JSON 对象" in sys_msg:
            text = _build_mock_single_chapter(usr_msg)
        elif "JSON 试题数组" in sys_msg:
            text = _build_mock_questions(usr_msg)
        else:
            text = _build_mock_tutor_reply(sys_msg, usr_msg)

        if stream:
            async def _gen():
                for i in range(0, len(text), 16):
                    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text[i : i + 16]))])
            return _gen()

        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
            usage=SimpleNamespace(prompt_tokens=max(16, (len(sys_msg) + len(usr_msg)) // 4), completion_tokens=max(12, len(text) // 3)),
        )

    fake_mod.embedding = _fake_embedding  # type: ignore[attr-defined]
    fake_mod.aembedding = _fake_aembedding  # type: ignore[attr-defined]
    fake_mod.acompletion = _fake_acompletion  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "litellm", fake_mod)
