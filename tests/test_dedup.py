from datetime import datetime, timedelta, timezone

from pipeline.config import SourceConfig
from pipeline.dedup import (
    apply_merges,
    candidate_pairs,
    cluster_to_event,
    hamming_hex,
    local_cluster,
    simhash_hex,
    tokenize,
)
from pipeline.models import RawItem

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def make_source(sid: str, tier: int, name: str | None = None) -> SourceConfig:
    return SourceConfig(id=sid, name=name or sid, type="rss", url="https://example.com/rss", tier=tier)


SOURCES = {
    "vendor": make_source("vendor", 0, "Vendor Blog"),
    "hn": make_source("hn", 2, "Hacker News"),
    "hf": make_source("hf", 2, "HuggingFace"),
}


def make_item(sid: str, title: str, url: str, hours_ago: float = 1, content: str = "", **kw) -> RawItem:
    return RawItem(
        raw_id=f"{sid}:{url}",
        source_id=sid,
        source_type="rss",
        external_id=url,
        url=url,
        canonical_url=url,
        title=title,
        content_text=content or title,
        published_at=NOW - timedelta(hours=hours_ago),
        fetched_at=NOW,
        **kw,
    )


def test_simhash_similar_vs_different():
    a = simhash_hex("OpenAI releases GPT-5 model with improved reasoning and coding benchmark results")
    b = simhash_hex("OpenAI releases GPT-5 model with better reasoning and coding benchmark results")
    c = simhash_hex("本地生活服务平台发布冬季外卖补贴活动，覆盖全国多个城市")
    assert hamming_hex(a, b) <= 10
    assert hamming_hex(a, b) < hamming_hex(a, c)


def test_tokenize_splits_compound_model_names():
    toks = tokenize("DeepSeek-v4.1-Flash-1214")
    assert "deepseek" in toks
    assert "v4.1" in toks
    assert "flash" in toks
    assert "1214" in toks


def test_exact_url_dedup_and_primary_prefers_higher_tier():
    hn = make_item("hn", "DeepSeek v4.1 Flash", "https://example.com/deepseek", hours_ago=1)
    vendor = make_item("vendor", "DeepSeek v4.1 Flash 发布", "https://example.com/deepseek", hours_ago=5)
    clusters = local_cluster([hn, vendor], SOURCES)
    assert len(clusters) == 1
    assert clusters[0].primary.source_id == "vendor"
    assert len(clusters[0].related) == 1
    assert clusters[0].related[0].source_name == "Hacker News"


def test_same_source_earlier_published_wins():
    a = make_item("vendor", "DeepSeek V4.1 Flash released", "https://example.com/a", hours_ago=5)
    b = make_item("vendor", "DeepSeek V4.1 Flash released", "https://example.com/b", hours_ago=1)
    clusters = local_cluster([b, a], SOURCES)
    assert clusters[0].primary.url == "https://example.com/a"


def test_near_duplicate_titles_merge():
    a = make_item("hn", "OpenAI launches GPT-6.3 Astra for video creation", "https://a.example/1")
    b = make_item("hf", "OpenAI launches GPT-6.3 Astra for video creation and 3D", "https://b.example/2")
    clusters = local_cluster([a, b], SOURCES)
    assert len(clusters) == 1


def test_llm_candidate_pairs_cross_language_model_name():
    cn = make_item(
        "vendor",
        "DeepSeek V4.1 Flash 进阶更新：自主执行，一步到位",
        "https://example.com/cn",
        hours_ago=3,
        content="DeepSeek V4.1 Flash 通过英伟达 GPU 和昇腾 950DT 联合训练。",
    )
    hn = make_item("hn", "DeepSeek-v4.1-Flash-1214", "https://example.com/hn", hours_ago=4)
    unrelated = make_item("hn", "Ask HN: Best local-first note taking app?", "https://example.com/other", hours_ago=2)
    clusters = local_cluster([cn, hn, unrelated], SOURCES)
    assert len(clusters) == 3
    pairs = candidate_pairs(clusters, max_pairs=10)
    idx_map = {c.primary.url: i for i, c in enumerate(clusters)}
    pair_set = {frozenset(p) for p in pairs}
    assert frozenset((idx_map["https://example.com/cn"], idx_map["https://example.com/hn"])) in pair_set
    assert all(idx_map["https://example.com/other"] not in p for p in pairs)


def test_apply_merges_keeps_priority_and_links():
    a = make_item("hn", "A community thread about model releases", "https://example.com/hn", hours_ago=4)
    b = make_item("vendor", "DeepSeek V4.1 Flash 发布", "https://example.com/vendor", hours_ago=3)
    c = make_item("hf", "Qwen4-35B-A3B open sourced", "https://example.com/hf", hours_ago=2)
    clusters = local_cluster([a, b, c], SOURCES)
    assert len(clusters) == 3
    merged = apply_merges(clusters, [(0, 1), (1, 2)], SOURCES)
    assert len(merged) == 1
    assert merged[0].primary.source_id == "vendor"
    assert len(merged[0].related) == 2
    ev = cluster_to_event(merged[0], SOURCES)
    assert ev.tier == 0
    assert ev.source_name == "Vendor Blog"
