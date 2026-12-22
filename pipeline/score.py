from __future__ import annotations

from datetime import datetime, timezone

from pipeline.adapters.base import build_keyword_matcher
from pipeline.config import PipelineConfig, SourceConfig
from pipeline.models import Event, RawItem

TIER_AUTHORITY = {0: 1.0, 1: 0.85, 2: 0.7, 3: 0.5}


def engagement_signal(metrics: dict, eng_cfg: dict[str, float]) -> float:
    if not metrics:
        return 0.0
    values: list[float] = []
    hn_norm = float(eng_cfg.get("hn_points", 500) or 500)
    hf_norm = float(eng_cfg.get("hf_likes", 500) or 500)
    gh_norm = float(eng_cfg.get("gh_stars_today", 500) or 500)
    if metrics.get("points") is not None:
        values.append(float(metrics["points"]) / hn_norm)
    if metrics.get("likes") is not None:
        values.append(float(metrics["likes"]) / hf_norm)
    if metrics.get("stars_today"):
        values.append(float(metrics["stars_today"]) / gh_norm)
    if metrics.get("stars_total"):
        # 兜底 Search API 只有总 star，给一个较低的等效信号
        values.append(float(metrics["stars_total"]) / (gh_norm * 100))
    if metrics.get("upvotes"):
        values.append(float(metrics["upvotes"]) / hf_norm)
    if metrics.get("downloads"):
        values.append(float(metrics["downloads"]) / 1_000_000)
    if not values:
        return 0.0
    return max(0.0, min(1.0, max(values)))


def keyword_signal(text: str, high_signal_keywords: list[str]) -> float:
    if not text or not high_signal_keywords:
        return 0.0
    lower = text.lower()
    hits = sum(1 for kw in high_signal_keywords if kw and kw.lower() in lower)
    return min(1.0, hits / 3.0)


def vendor_signal(source: SourceConfig, text: str, cfg: PipelineConfig) -> float:
    watched = cfg.watched_vendors
    if not watched:
        return 0.0
    vendor = (source.vendor or "").strip().lower()
    for w in watched:
        wl = w.lower()
        if vendor and (vendor == wl or wl in vendor or vendor in wl):
            return 1.0
    matcher = build_keyword_matcher(watched)
    return 1.0 if matcher(text) else 0.0


def freshness_signal(published_at: datetime | None, now: datetime, cfg: PipelineConfig) -> float:
    if published_at is None:
        return 0.0
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    hours = (now - published_at).total_seconds() / 3600.0
    full = cfg.scoring.freshness_full_hours
    zero = cfg.scoring.freshness_zero_hours
    if hours <= full:
        return 1.0
    if hours >= zero:
        return 0.0
    return max(0.0, min(1.0, 1.0 - (hours - full) / max(0.001, zero - full)))


def is_ai_related(item: RawItem, source: SourceConfig | None, cfg: PipelineConfig) -> bool:
    if source is not None and source.tier <= cfg.ai_filter.skip_filter_tier_max:
        return True
    matcher = build_keyword_matcher(cfg.ai_filter.keywords)
    return matcher(f"{item.title}\n{item.content_text[:1000]}")


def score_event(event: Event, source: SourceConfig | None, cfg: PipelineConfig, now: datetime) -> tuple[float, dict]:
    p = event.primary
    text = f"{p.title}\n{p.content_text[:1500]}"
    w = cfg.scoring.weights
    comp = {
        "tier": TIER_AUTHORITY.get(event.tier, 0.5),
        "engagement": engagement_signal(p.metrics or {}, cfg.engagement),
        "keyword": keyword_signal(text, cfg.high_signal_keywords),
        "vendor": vendor_signal(source, text, cfg) if source else 0.0,
        "freshness": freshness_signal(p.published_at, now, cfg),
    }
    total = sum(float(w.get(k, 0.0)) * v for k, v in comp.items())
    # 单源加权（0-100 分制下的额外加分，例如新产品榜单/精选列表源）
    if source is not None:
        try:
            total += float((source.options or {}).get("score_boost", 0) or 0) / 100.0
        except (TypeError, ValueError):
            pass
    return round(max(0.0, min(100.0, 100.0 * total)), 1), comp


def hard_filter(event: Event, source: SourceConfig | None, cfg: PipelineConfig, now: datetime) -> str | None:
    """返回丢弃原因（None 表示通过）。"""
    p = event.primary
    if not is_ai_related(p, source, cfg):
        return "not_ai_related"
    max_age_days = getattr(cfg.ai_filter, "max_age_days", 7)
    if p.published_at:
        published = p.published_at if p.published_at.tzinfo else p.published_at.replace(tzinfo=timezone.utc)
        if (now - published).total_seconds() / 86400.0 > max_age_days:
            return "too_old"
    return None
