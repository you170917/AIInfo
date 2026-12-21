from __future__ import annotations

from pathlib import Path

from pipeline.dedup.cluster import Cluster
from pipeline.llm_client import LLMClient, LLMError

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def _load(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


def judge_same_event(client: LLMClient, a: Cluster, b: Cluster, source_names: dict[str, str]) -> tuple[bool, float, str]:
    """LLM 判断两个 cluster 是否同一事件，返回 (same_event, confidence, reason/error)。"""
    system = _load("dedup_system_v1.txt")
    user = (
        _load("dedup_user_v1.txt")
        .replace("{title_a}", a.primary.title)
        .replace("{source_a}", source_names.get(a.primary.source_id, a.primary.source_id))
        .replace("{time_a}", a.primary.published_at.isoformat() if a.primary.published_at else "unknown")
        .replace("{content_a}", a.primary.content_text[:300] or a.primary.title)
        .replace("{title_b}", b.primary.title)
        .replace("{source_b}", source_names.get(b.primary.source_id, b.primary.source_id))
        .replace("{time_b}", b.primary.published_at.isoformat() if b.primary.published_at else "unknown")
        .replace("{content_b}", b.primary.content_text[:300] or b.primary.title)
    )
    # 标题里可能包含 {xxx}，replace 顺序放在最后替换 content 防止二次替换
    try:
        data = client.chat_json(system, user, temperature=0.0, max_tokens=200)
    except LLMError as exc:
        return False, 0.0, str(exc)
    same = data.get("same_event")
    if isinstance(same, str):
        same = same.strip().lower() in ("true", "yes", "1")
    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return bool(same), max(0.0, min(1.0, confidence)), ""
