from datetime import datetime, timedelta, timezone

from pipeline.config import AiFilterConfig, PipelineConfig, ScoringConfig, SourceConfig
from pipeline.models import Event, RawItem
from pipeline.score import (
    engagement_signal,
    freshness_signal,
    hard_filter,
    is_ai_related,
    keyword_signal,
    score_event,
    vendor_signal,
)

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def make_cfg() -> PipelineConfig:
    return PipelineConfig(
        scoring=ScoringConfig(),
        engagement={"hn_points": 500, "hf_likes": 500, "gh_stars_today": 500},
        watched_vendors=["OpenAI", "DeepSeek", "Anthropic"],
        ai_filter=AiFilterConfig(
            skip_filter_tier_max=1,
            max_age_days=7,
            keywords=["ai", "llm", "openai", "deepseek", "model", "大模型"],
        ),
        high_signal_keywords=["发布", "开源", "release", "benchmark"],
    )


def make_src(sid="vendor", tier=0, vendor="OpenAI") -> SourceConfig:
    return SourceConfig(id=sid, name=sid, type="rss", url="https://example.com/rss", tier=tier, vendor=vendor)


def make_event(item: RawItem, tier=0, name="Vendor") -> Event:
    return Event(primary=item, source_name=name, tier=tier)


def make_item(**kw) -> RawItem:
    base = dict(
        source_id="vendor",
        source_type="rss",
        external_id="x",
        url="https://example.com/x",
        title="OpenAI 发布新模型",
        content_text="OpenAI 发布新模型，开源并公布 benchmark。",
        published_at=NOW - timedelta(hours=1),
    )
    base.update(kw)
    return RawItem(**base)


def test_engagement_signal_normalized_and_capped():
    assert engagement_signal({"points": 250}, {"hn_points": 500}) == 0.5
    assert engagement_signal({"points": 5000}, {"hn_points": 500}) == 1.0
    assert engagement_signal({}, {"hn_points": 500}) == 0.0


def test_keyword_signal():
    assert keyword_signal("OpenAI 发布新模型，开源", ["发布", "开源"]) == 2 / 3
    assert keyword_signal("nothing here", ["发布"]) == 0.0


def test_vendor_signal():
    cfg = make_cfg()
    assert vendor_signal(make_src(vendor="OpenAI"), "anything", cfg) == 1.0
    assert vendor_signal(make_src(vendor="Other", tier=2), "DeepSeek released a new model", cfg) == 1.0
    assert vendor_signal(make_src(vendor="Other", tier=2), "Some random repo", cfg) == 0.0


def test_freshness_signal():
    cfg = make_cfg()
    assert freshness_signal(NOW - timedelta(hours=1), NOW, cfg) == 1.0
    assert freshness_signal(NOW - timedelta(hours=48), NOW, cfg) == 0.0
    mid = freshness_signal(NOW - timedelta(hours=25), NOW, cfg)
    assert 0.0 < mid < 1.0


def test_is_ai_related_and_tier_bypass():
    cfg = make_cfg()
    plain = make_item(source_id="hn", title="Local bakery opens new shop", content_text="bread")
    assert is_ai_related(plain, make_src(tier=2, vendor="HackerNews"), cfg) is False
    assert is_ai_related(plain, make_src(tier=0, vendor="OpenAI"), cfg) is True
    ai_item = make_item(source_id="hn", title="New LLM benchmark results", content_text="benchmark")
    assert is_ai_related(ai_item, make_src(tier=2, vendor="HackerNews"), cfg) is True


def test_hard_filter_old_and_non_ai():
    cfg = make_cfg()
    p = make_item(source_id="hn", title="Cooking recipes", content_text="food")
    assert hard_filter(make_event(p, tier=2), make_src(tier=2, vendor="HackerNews"), cfg, NOW) == "not_ai_related"
    old = make_item(source_id="hn", title="New LLM model", content_text="llm", published_at=NOW - timedelta(days=10))
    assert hard_filter(make_event(old, tier=2), make_src(tier=2, vendor="HackerNews"), cfg, NOW) == "too_old"


def test_score_event_ranks_official_above_community():
    cfg = make_cfg()
    item = make_item(metrics={"points": 100})
    official = score_event(make_event(item, tier=0), make_src(tier=0, vendor="OpenAI"), cfg, NOW)[0]
    community = score_event(make_event(item, tier=2), make_src(tier=2, vendor="HackerNews"), cfg, NOW)[0]
    assert official > community
    assert 0 <= official <= 100


def test_score_event_maximum():
    cfg = make_cfg()
    item = make_item(metrics={"points": 1000}, title="OpenAI 发布开源模型 release benchmark")
    score, comp = score_event(make_event(item, tier=0), make_src(tier=0, vendor="OpenAI"), cfg, NOW)
    assert score == 100.0
    assert all(0 <= v <= 1 for v in comp.values())


def test_score_boost_applied_and_capped():
    cfg = make_cfg()
    item = make_item(metrics={"points": 100})
    base_src = make_src(tier=1, vendor="Product Hunt")
    boosted_src = base_src.model_copy(update={"options": {"score_boost": 8}})
    base = score_event(make_event(item, tier=1), base_src, cfg, NOW)[0]
    boosted = score_event(make_event(item, tier=1), boosted_src, cfg, NOW)[0]
    assert round(boosted - base, 1) == 8.0
    max_item = make_item(metrics={"points": 1000}, title="OpenAI 发布开源模型 release benchmark")
    max_src = make_src(tier=0, vendor="OpenAI").model_copy(update={"options": {"score_boost": 10}})
    assert score_event(make_event(max_item, tier=0), max_src, cfg, NOW)[0] == 100.0
