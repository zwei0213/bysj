"""中英文混合词元切分、停用词表与轻量词法相似度共享工具。"""
from collections import Counter
import math
import re

CJK_STOP_CHARS = set("的了在是我有和就不人都一上也很到说要去你会着没看好这那吗呢吧啊请问么什如何怎样为能可中与及或把被让给对从向")


def tokenize_mixed(text: str) -> list[str]:
    """提取英文/数字词元、中文二元组 (Bigram) 与非停用单字特征。"""
    lowered = (text or "").lower()
    ascii_words = re.findall(r"[a-z0-9_+#.-]{2,}", lowered)
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", lowered)
    cjk_bigrams = [cjk_chars[i] + cjk_chars[i + 1] for i in range(len(cjk_chars) - 1)]
    meaningful_unigrams = [ch for ch in cjk_chars if ch not in CJK_STOP_CHARS]
    return ascii_words + cjk_bigrams + meaningful_unigrams


def extract_weighted_features(text: str) -> list[tuple[str, float]]:
    """生成带权重的特征列表供有符号特征哈希使用。"""
    lowered = (text or "").lower()
    features: list[tuple[str, float]] = []

    ascii_tokens = re.findall(r"[a-z0-9_+#.-]{2,}", lowered)
    for idx, tok in enumerate(ascii_tokens):
        features.append((f"w:{tok}", 2.8))
        if idx + 1 < len(ascii_tokens):
            features.append((f"wb:{tok}_{ascii_tokens[idx + 1]}", 1.8))

    cjk_chars = re.findall(r"[\u4e00-\u9fff]", lowered)
    for idx in range(len(cjk_chars) - 1):
        bg = cjk_chars[idx] + cjk_chars[idx + 1]
        if bg[0] in CJK_STOP_CHARS or bg[1] in CJK_STOP_CHARS:
            continue
        features.append((f"bg:{bg}", 1.8))

    if not features:
        for ch in cjk_chars:
            if ch not in CJK_STOP_CHARS:
                features.append((f"ch:{ch}", 1.0))
    return features


def lexical_cosine_similarity(query: str, candidate: str, *, boost_substring: bool = False) -> float:
    """计算两段中英文文本的词法余弦相似度。"""
    if boost_substring:
        nq = re.sub(r"\s+", "", (query or "").lower())
        nc = re.sub(r"\s+", "", (candidate or "").lower())
        if not nq or not nc:
            return 0.0
        if nq == nc:
            return 1.0

    q_cnt = Counter(tokenize_mixed(query))
    c_cnt = Counter(tokenize_mixed(candidate))
    if not q_cnt or not c_cnt:
        return 0.0

    dot = sum(q_cnt[k] * c_cnt[k] for k in set(q_cnt) & set(c_cnt))
    q_norm = math.sqrt(sum(v * v for v in q_cnt.values())) or 1.0
    c_norm = math.sqrt(sum(v * v for v in c_cnt.values())) or 1.0
    cos = max(0.0, dot / (q_norm * c_norm))

    if boost_substring:
        nq = re.sub(r"\s+", "", (query or "").lower())
        nc = re.sub(r"\s+", "", (candidate or "").lower())
        if len(nq) >= 4 and (nq in nc or nc in nq):
            cos = max(cos, 0.72)
        return round(min(1.0, cos), 4)
    return cos
