from datetime import datetime, timedelta, timezone

from pipeline.config import SourceConfig
from pipeline.dedup import local_cluster
from pipeline.dedup.crossrun import filter_existing_clusters
from pipeline.models import RawItem

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
SOURCES = {
    "vendor": SourceConfig(id="vendor", name="Vendor", type="rss", url="https://example.com/rss", tier=0),
    "media": SourceConfig(id="media", name="Media", type="rss", url="https://example.com/rss", tier=2),
}


def make_item(sid, title, url, hours_ago=1.0, content=""):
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
    )


def _existing_from_cluster(c):
    return {
        "event_key": "existing-1",
        "source_url": c.primary.canonical_url,
        "link_urls": [r.source_url for r in c.related],
        "raw_title": c.primary.title,
        "title_zh": c.primary.title,
        "simhash": c.simhash,
        "published_at": NOW.isoformat(),
    }


def test_crossrun_drops_existing_url_even_with_different_title():
    old = make_item("vendor", "OpenAI launches GPT-6 security model", "https://example.com/a", hours_ago=2)
    new = make_item("media", "A totally rewritten headline", "https://example.com/a", hours_ago=1)
    old_cluster = local_cluster([old], SOURCES)[0]
    new_cluster = local_cluster([new], SOURCES)[0]
    kept, dropped = filter_existing_clusters([new_cluster], [_existing_from_cluster(old_cluster)])
    assert kept == []
    assert dropped["existing_url"] == 1


def test_crossrun_drops_simhash_duplicate_from_other_source():
    old = make_item("vendor", "OpenAI launches GPT-6 security model", "https://example.com/a", hours_ago=2)
    dup = make_item("media", "OpenAI launches GPT-6 security model", "https://example.com/b", hours_ago=1)
    unrelated = make_item("media", "Nvidia earnings beat estimates", "https://example.com/c", hours_ago=1)
    old_cluster = local_cluster([old], SOURCES)[0]
    clusters = local_cluster([dup, unrelated], SOURCES)
    kept, dropped = filter_existing_clusters(clusters, [_existing_from_cluster(old_cluster)])
    assert [c.primary.url for c in kept] == ["https://example.com/c"]
    assert dropped["existing_simhash"] == 1


def test_crossrun_keeps_new_events_and_skips_cross_language_simhash():
    old = make_item("vendor", "OpenAI launches GPT-6 security model", "https://example.com/a", hours_ago=2)
    cn = make_item("media", "OpenAI 发布 GPT-6 安全模型", "https://example.com/cn", hours_ago=1)
    old_cluster = local_cluster([old], SOURCES)[0]
    cn_cluster = local_cluster([cn], SOURCES)[0]
    kept, dropped = filter_existing_clusters([cn_cluster], [_existing_from_cluster(old_cluster)])
    assert len(kept) == 1
    assert dropped == {"existing_url": 0, "existing_simhash": 0}


def test_crossrun_matches_related_link_url():
    old = make_item("vendor", "OpenAI launches GPT-6 security model", "https://example.com/a", hours_ago=2)
    dup = make_item("media", "Different headline", "https://example.com/b", hours_ago=1)
    old_cluster = local_cluster([old], SOURCES)[0]
    existing = _existing_from_cluster(old_cluster)
    existing["link_urls"] = ["https://example.com/b"]
    new_cluster = local_cluster([dup], SOURCES)[0]
    kept, dropped = filter_existing_clusters([new_cluster], [existing])
    assert kept == []
    assert dropped["existing_url"] == 1
