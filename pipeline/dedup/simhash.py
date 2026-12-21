from __future__ import annotations

import hashlib
import re

CJK_RUN_RE = re.compile(r"[一-鿿]+")
LATIN_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9.\-+]*")
STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "your", "you", "are", "was",
    "were", "will", "has", "have", "had", "not", "but", "its", "it's", "our", "out", "new", "how",
    "why", "what", "when", "who", "can", "could", "should", "would", "about", "after", "before",
    "more", "most", "than", "then", "them", "they", "their", "there", "here", "also", "just",
    "https", "http", "www", "com", "html", "index", "news", "blog", "post", "article",
    "的", "了", "和", "与", "在", "是", "为", "及", "等", "将", "对", "中", "上", "下", "发布", "推出",
}


def tokenize(text: str) -> list[str]:
    """英文按词、中文按 2-gram 分词（去停用词）。"""
    if not text:
        return []
    lower = text.lower()
    tokens: list[str] = []
    for tok in LATIN_TOKEN_RE.findall(lower):
        tok = tok.strip(".-+")
        if len(tok) >= 2 and tok not in STOPWORDS:
            tokens.append(tok)
        # 复合词拆分子词：deepseek-v4.1-flash-1214 -> deepseek / v4.1 / flash / 1214
        if any(sep in tok for sep in "-/+."):
            for part in re.split(r"[-/+]", tok):
                part = part.strip(".-+")
                if len(part) >= 2 and part not in STOPWORDS and part != tok:
                    tokens.append(part)
    for run in CJK_RUN_RE.findall(lower):
        if len(run) == 1:
            if run not in STOPWORDS:
                tokens.append(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in STOPWORDS:
                tokens.append(bg)
    return tokens


def _hash64(token: str) -> int:
    return int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big")


def simhash64(text: str) -> int:
    tokens = tokenize(text)
    if not tokens:
        return 0
    vector = [0] * 64
    for tok in tokens:
        h = _hash64(tok)
        for bit in range(64):
            vector[bit] += 1 if (h >> bit) & 1 else -1
    fingerprint = 0
    for bit in range(64):
        if vector[bit] > 0:
            fingerprint |= 1 << bit
    return fingerprint


def simhash_hex(text: str) -> str:
    return f"{simhash64(text):016x}"


def hamming_hex(a_hex: str | None, b_hex: str | None) -> int:
    if not a_hex or not b_hex:
        return 64
    try:
        return (int(a_hex, 16) ^ int(b_hex, 16)).bit_count()
    except ValueError:
        return 64


def title_tokens(text: str) -> set[str]:
    """标题 token 集合（用于 Jaccard 相似度与跨事件候选）。"""
    return {t for t in tokenize(text) if len(t) >= 2}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def normalize_title_for_key(title: str) -> str:
    return re.sub(r"[\s\W_]+", "", (title or "").lower())
