from datetime import datetime, timezone

import httpx

from pipeline.adapters.base import RunContext
from pipeline.config import EnrichmentConfig, PipelineConfig
from pipeline.enrich import enrich_clusters, enrich_item, extract_article_text
from pipeline.models import RawItem

ARTICLE_HTML = """<html><head><title>Big News</title></head><body>
<nav>Home About Contact</nav>
<article><h1>Big Model Released</h1>
<p>Today the company released its newest model with 128k context window and improved reasoning capabilities across benchmarks.</p>
<p>The model is available via API starting today, with pricing reduced by 40 percent compared to the previous generation and open weights on Hugging Face.</p>
<p>Developers can use it for agentic workflows, long document analysis and coding tasks. The release follows three months after the last version.</p>
</article><footer>Copyright</footer></body></html>"""


def make_ctx(handler) -> RunContext:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return RunContext(client=client, config=PipelineConfig())


def make_item(**kw) -> RawItem:
    base = dict(
        source_id="example_blog",
        source_type="rss",
        external_id="1",
        url="https://example.com/news/model",
        title="Big Model Released",
        content_text="Big Model Released",
        published_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
    )
    base.update(kw)
    return RawItem(**base)


def test_extract_article_text_prefers_article_container():
    text = extract_article_text(ARTICLE_HTML, max_chars=5000)
    assert "128k context window" in text
    assert "Home About Contact" not in text
    assert "Copyright" not in text


def test_enrich_generic_article_replaces_short_content():
    def handler(request):
        return httpx.Response(200, text=ARTICLE_HTML, headers={"content-type": "text/html; charset=utf-8"})

    item = make_item()
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.extra.get("fulltext_source") == "article"
    assert len(out.content_text) > len(item.content_text)
    assert "128k context window" in out.content_text


def test_enrich_skips_when_content_already_long():
    def handler(request):
        raise AssertionError("should not fetch")

    long_content = "x" * 800
    item = make_item(content_text=long_content)
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.content_text == long_content
    assert "fulltext_attempted" not in out.extra


def test_enrich_failure_is_graceful():
    def handler(request):
        return httpx.Response(500)

    item = make_item()
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.content_text == item.content_text
    assert out.extra.get("fulltext_attempted") is True
    assert out.extra.get("fulltext_fetched") is False


def test_enrich_github_readme():
    def handler(request):
        assert "api.github.com" in str(request.url)
        assert request.url.path == "/repos/acme/awesome-llm/readme"
        return httpx.Response(
            200,
            text="# Awesome LLM\n\nAn open-source toolkit for building LLM agents with tools, memory and evaluation support.",
            headers={"content-type": "text/plain"},
        )

    item = make_item(
        source_id="gh_trending",
        source_type="github_trending",
        external_id="acme/awesome-llm",
        url="https://github.com/acme/awesome-llm",
        title="acme/awesome-llm",
        content_text="acme/awesome-llm: An LLM toolkit.",
    )
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.extra.get("fulltext_source") == "github_readme"
    assert "An open-source toolkit for building LLM agents" in out.content_text


def test_enrich_github_readme_strips_embedded_html():
    readme = (
        '<p align="center">\n  <a href="https://t3.codes">'
        '<img src="./logo.png" width="80" alt="T3 Code logo" /></a>\n</p>\n'
        '<h1 align="center">T3 Code</h1>\n'
        '<p align="center">The open-source control plane for coding agents. '
        '<a href="https://t3.codes/download"><strong>Download</strong></a></p>\n'
        "Use `Map<string, number>` and `vector<int>` in code."
    )

    def handler(request):
        return httpx.Response(200, text=readme, headers={"content-type": "text/plain"})

    item = make_item(
        source_id="gh_trending",
        source_type="github_trending",
        external_id="pingdotgg/t3code",
        url="https://github.com/pingdotgg/t3code",
        title="pingdotgg/t3code",
        content_text="pingdotgg/t3code: coding agent control plane.",
    )
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert "<p" not in out.content_text
    assert "<img" not in out.content_text
    assert "The open-source control plane for coding agents." in out.content_text
    assert "Download" in out.content_text
    assert "Map<string, number>" in out.content_text
    assert "vector<int>" in out.content_text
    def handler(request):
        assert "api.github.com" in str(request.url)
        assert request.url.path == "/repos/acme/awesome-llm/readme"
        return httpx.Response(
            200,
            text="# Awesome LLM\n\nAn open-source toolkit for building LLM agents with tools, memory and evaluation support.",
            headers={"content-type": "text/plain"},
        )

    item = make_item(
        source_id="gh_trending",
        source_type="github_trending",
        external_id="acme/awesome-llm",
        url="https://github.com/acme/awesome-llm",
        title="acme/awesome-llm",
        content_text="acme/awesome-llm: An LLM toolkit.",
    )
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.extra.get("fulltext_source") == "github_readme"
    assert "An open-source toolkit for building LLM agents" in out.content_text


def test_enrich_hf_readme_strips_frontmatter(monkeypatch):
    monkeypatch.delenv("HF_ENDPOINT", raising=False)

    def handler(request):
        assert request.url.path == "/Qwen/Qwen4-35B-A3B/raw/main/README.md"
        return httpx.Response(
            200,
            text="---\nlicense: apache-2.0\nlanguage: en\n---\n# Qwen4-35B-A3B\n\nQwen4 is a multimodal MoE model with 35B total and 3B active parameters, supporting image-text understanding and agentic use.",
        )

    item = make_item(
        source_id="hf_models",
        source_type="huggingface",
        external_id="Qwen/Qwen4-35B-A3B",
        url="https://huggingface.co/Qwen/Qwen4-35B-A3B",
        title="Qwen/Qwen4-35B-A3B",
        content_text="Model: Qwen/Qwen4-35B-A3B.",
    )
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.extra.get("fulltext_source") == "hf_readme"
    assert "license: apache-2.0" not in out.content_text
    assert "Qwen4 is a multimodal MoE model" in out.content_text


def test_enrich_clusters_respects_max_fetches():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=ARTICLE_HTML, headers={"content-type": "text/html"})

    from pipeline.config import SourceConfig
    from pipeline.dedup.cluster import local_cluster

    sources = {"hn_front": SourceConfig(id="hn_front", name="HN", type="hn", tier=2)}
    items = [
        make_item(
            external_id=str(i),
            url=f"https://example.com/news/{i}",
            title=f"Topic{i}xyz unique headline",
            content_text=f"Topic{i}xyz",
            raw_id=f"r{i}",
            canonical_url=f"https://example.com/news/{i}",
        )
        for i in range(4)
    ]
    clusters = local_cluster(items, sources)
    cfg = PipelineConfig(enrichment=EnrichmentConfig(max_fetches_per_run=2))
    count = enrich_clusters(clusters, make_ctx(handler), cfg)
    assert count == 2
    assert len(calls) == 2


HN_ITEM_JSON = {
    "id": 12345,
    "title": "Ask HN: What is your experience with DeepSeek harness?",
    "text": None,
    "children": [
        {
            "author": "alice",
            "text": "<p>I used it for a week on a refactor. Setup was quick and it handled multi-file edits well.</p>",
            "children": [
                {
                    "author": "bob",
                    "text": "<p>Same here, but token costs grew fast once the context filled up.</p>",
                    "children": [],
                }
            ],
        },
        {
            "author": "carol",
            "text": "<p>It struggles with ambiguous requirements; I had to write a detailed plan first.</p>",
            "children": [],
        },
    ],
}


def test_enrich_hn_fetches_discussion_comments():
    def handler(request):
        assert "/items/12345" in str(request.url)
        return httpx.Response(200, json=HN_ITEM_JSON)

    item = make_item(
        source_id="hn_front",
        source_type="hn",
        external_id="12345",
        url="https://news.ycombinator.com/item?id=12345",
        title="Ask HN: What is your experience with DeepSeek harness?",
        extra={"hn_url": "https://news.ycombinator.com/item?id=12345", "hn_id": "12345"},
    )
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.extra.get("fulltext_source") == "hn_discussion"
    assert "alice" in out.content_text
    assert "multi-file edits" in out.content_text
    assert "token costs grew fast" in out.content_text
    assert "ambiguous requirements" in out.content_text
    assert "{" not in out.content_text


def test_enrich_generic_article_attaches_images():
    html = """<html><head><meta property="og:image" content="https://cdn.example.com/cover.png"></head>
    <body><article><h1>Benchmark</h1>
    <p>Today the company released its newest model with 128k context window and improved reasoning capabilities across benchmarks.</p>
    <p>The model is available via API starting today, with pricing reduced by 40 percent compared to the previous generation and open weights on Hugging Face.</p>
    <img src="https://cdn.example.com/benchmark-chart.png">
    </article></body></html>"""

    def handler(request):
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    item = make_item(images=["https://cdn.example.com/feed-cover.jpg"])
    out = enrich_item(item, make_ctx(handler), PipelineConfig(enrichment=EnrichmentConfig()))
    assert out.extra.get("fulltext_fetched") is True
    assert out.images == [
        "https://cdn.example.com/feed-cover.jpg",
        "https://cdn.example.com/cover.png",
        "https://cdn.example.com/benchmark-chart.png",
    ]
