from datetime import datetime, timezone

import httpx
import pytest

from pipeline.adapters import ADAPTERS, RunContext
from pipeline.adapters.github_trending import GithubTrendingAdapter
from pipeline.adapters.hn import HnAdapter
from pipeline.adapters.html import HtmlAdapter
from pipeline.adapters.huggingface import HuggingfaceAdapter
from pipeline.adapters.rss import RssAdapter
from pipeline.adapters.x_account import XAccountAdapter
from pipeline.config import HtmlParserConfig, PipelineConfig, SourceConfig
from pipeline.models import SourceState

GH_HTML = """
<html><body>
<article class="Box-row">
  <h2><a href="/acme/awesome-llm">acme / awesome-llm</a></h2>
  <p>An open-source LLM agent toolkit.</p>
  <span itemprop="programmingLanguage">Python</span>
  <a href="/acme/awesome-llm/stargazers">1,234</a>
  <span class="d-inline-block float-sm-right">56 stars today</span>
</article>
<article class="Box-row">
  <h2><a href="/cook/recipes">cook / recipes</a></h2>
  <p>Recipe collection for home cooking.</p>
  <span class="d-inline-block float-sm-right">12 stars today</span>
</article>
</body></html>
"""

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Example Feed</title>
  <item>
    <title>OpenAI releases new model</title>
    <link>https://example.com/news/new-model</link>
    <guid>https://example.com/news/new-model</guid>
    <pubDate>Mon, 14 Dec 2026 18:00:00 GMT</pubDate>
    <description>&lt;p&gt;A &lt;b&gt;new&lt;/b&gt; model.&lt;/p&gt;</description>
  </item>
  <item>
    <title>Older post</title>
    <link>https://example.com/news/older</link>
    <guid>https://example.com/news/older</guid>
    <pubDate>Mon, 01 Dec 2026 18:00:00 GMT</pubDate>
    <description>old</description>
  </item>
</channel></rss>
"""

LIST_HTML = """
<html><body>
  <a href="/news/item-a">Item A</a>
  <a href="/news/item-b">Item B</a>
  <a href="/news/announcements">Announcements</a>
  <a href="/other/page">Other</a>
  <a href="/news/item-a">dup</a>
</body></html>
"""

DETAIL_HTML = """
<html><head>
<meta property="og:title" content="Big Model Release">
<meta property="og:site_name" content="Example">
</head><body>
<h1>Big Model Release</h1>
<time datetime="2026-12-14T10:00:00Z">Dec 14</time>
<article>This is the article body with enough text to be extracted properly by the parser for testing. <p>More details here.</p></article>
</body></html>
"""

HN_JSON = {
    "hits": [
        {
            "objectID": "1",
            "title": "New LLM benchmark released",
            "url": "https://example.com/bench",
            "points": 120,
            "num_comments": 30,
            "created_at_i": 1797240000,
            "author": "alice",
        },
        {
            "objectID": "2",
            "title": "Cooking recipes for winter",
            "url": "https://example.com/food",
            "points": 200,
            "num_comments": 10,
            "created_at_i": 1797240001,
            "author": "bob",
        },
        {"objectID": "3", "title": "Low score LLM post", "url": None, "points": 5, "num_comments": 1, "created_at_i": 1797240002},
    ]
}

HF_JSON = [
    {"id": "deepseek-ai/DeepSeek-V4.1-Flash", "likes": 800, "downloads": 10000, "trendingScore": 500, "pipeline_tag": "text-generation", "tags": ["transformers"]},
    {"id": "tiny/unpopular", "likes": 2, "downloads": 1, "trendingScore": 1, "pipeline_tag": "text-generation", "tags": []},
]


def make_ctx(handler, **kw) -> RunContext:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return RunContext(client=client, config=PipelineConfig(**kw))


def test_github_trending_parses_and_filters():
    def handler(request):
        return httpx.Response(200, text=GH_HTML)

    src = SourceConfig(
        id="gh_trending",
        name="GitHub Trending",
        type="github_trending",
        url="https://github.com/trending?since=daily",
        tier=2,
        options={"ai_keywords": ["llm", "agent", "ai"]},
    )
    result = GithubTrendingAdapter().fetch(src, SourceState(source_id=src.id), make_ctx(handler))
    assert result.errors == []
    assert len(result.items) == 1
    it = result.items[0]
    assert it.external_id == "acme/awesome-llm"
    assert it.metrics == {"stars_total": 1234, "stars_today": 56}
    assert it.url == "https://github.com/acme/awesome-llm"


def test_github_trending_skips_recent_seen():
    def handler(request):
        return httpx.Response(200, text=GH_HTML)

    src = SourceConfig(
        id="gh_trending",
        name="GitHub Trending",
        type="github_trending",
        url="https://github.com/trending?since=daily",
        options={"ai_keywords": ["llm"]},
    )
    ctx = make_ctx(handler)
    first = GithubTrendingAdapter().fetch(src, SourceState(source_id=src.id), ctx)
    assert len(first.items) == 1
    second = GithubTrendingAdapter().fetch(src, first.state, ctx)
    assert second.items == []


def test_rss_adapter_basic():
    def handler(request):
        return httpx.Response(200, content=RSS_XML.encode("utf-8"), headers={"etag": '"abc"'})

    src = SourceConfig(id="feed", name="Feed", type="rss", url="https://example.com/rss", tier=0, max_items_per_run=10)
    result = RssAdapter().fetch(src, SourceState(source_id="feed"), make_ctx(handler))
    assert result.errors == []
    assert len(result.items) == 2
    newest = result.items[0]
    assert newest.title == "OpenAI releases new model"
    assert newest.is_backfill is True
    assert result.state.etag == '"abc"'
    assert result.state.last_published_at.year == 2026


def test_rss_adapter_skips_already_seen_entries_without_etag():
    def handler(request):
        # 模拟不返回 ETag、每次 200 返回同一份 feed 的站点
        return httpx.Response(200, content=RSS_XML.encode("utf-8"))

    src = SourceConfig(id="feed", name="Feed", type="rss", url="https://example.com/rss", tier=0, max_items_per_run=10)
    first = RssAdapter().fetch(src, SourceState(source_id="feed"), make_ctx(handler))
    assert len(first.items) == 2
    assert first.state.extra.get("seen_ids")

    second = RssAdapter().fetch(src, first.state, make_ctx(handler))
    assert second.items == []


def test_rss_adapter_returns_new_entry_after_seen_ids():
    feed_v2 = RSS_XML.replace(
        "</channel></rss>",
        """  <item>
    <title>Another new model</title>
    <link>https://example.com/news/another</link>
    <guid>https://example.com/news/another</guid>
    <pubDate>Tue, 15 Dec 2026 18:00:00 GMT</pubDate>
    <description>newer</description>
  </item>
</channel></rss>""",
    )

    def handler(request):
        return httpx.Response(200, content=feed_v2.encode("utf-8"))

    src = SourceConfig(id="feed", name="Feed", type="rss", url="https://example.com/rss", tier=0, max_items_per_run=10)
    state = SourceState(
        source_id="feed",
        last_published_at=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc),
        extra={"seen_ids": ["https://example.com/news/new-model", "https://example.com/news/older"]},
    )
    result = RssAdapter().fetch(src, state, make_ctx(handler))
    assert [it.title for it in result.items] == ["Another new model"]


def test_rss_not_modified():
    def handler(request):
        return httpx.Response(304)

    src = SourceConfig(id="feed", name="Feed", type="rss", url="https://example.com/rss")
    state = SourceState(source_id="feed", etag='"abc"')
    result = RssAdapter().fetch(src, state, make_ctx(handler))
    assert result.items == []
    assert result.errors == []


def test_html_adapter_list_and_detail():
    def handler(request):
        if request.url.path == "/news":
            return httpx.Response(200, text=LIST_HTML)
        if request.url.path == "/news/item-a":
            return httpx.Response(200, text=DETAIL_HTML)
        return httpx.Response(404)

    src = SourceConfig(
        id="blog",
        name="Blog",
        type="html",
        url="https://example.com/news",
        tier=0,
        parser=HtmlParserConfig(
            base_url="https://example.com",
            list_selector="a[href^='/news/']",
            link_regex="^/news/(?!announcements/?$)[^/?#]+/?$",
            date_selector="time",
            max_detail_fetches=5,
        ),
    )
    ctx = make_ctx(handler)
    result = HtmlAdapter().fetch(src, SourceState(source_id="blog"), ctx)
    # item-a 成功；item-b 404 被记录；announcements 与 /other 被过滤
    assert len(result.items) == 1
    it = result.items[0]
    assert it.title == "Big Model Release"
    assert it.url == "https://example.com/news/item-a"
    assert it.published_at.isoformat() == "2026-12-14T10:00:00+00:00"
    assert "article body" in it.content_text
    assert any("404" in e for e in result.errors)


def test_html_adapter_extracts_date_from_text():
    detail = """<html><body><h1>DeepSeek 更新</h1><article>DeepSeek-V4.1-Flash-1214 发布 2026/12/14 本页目录</article></body></html>"""

    def handler(request):
        if request.url.path == "/news":
            return httpx.Response(200, text='<a href="/news/item-a">Item A</a>')
        return httpx.Response(200, text=detail)

    src = SourceConfig(
        id="blog",
        name="Blog",
        type="html",
        url="https://example.com/news",
        parser=HtmlParserConfig(base_url="https://example.com", list_selector="a[href^='/news/']"),
    )
    result = HtmlAdapter().fetch(src, SourceState(source_id="blog"), make_ctx(handler))
    assert result.items[0].published_at.date().isoformat() == "2026-12-14"


def test_html_adapter_strips_style_and_parses_english_date():
    detail = (
        "<html><body><h1>Open models on Ollama</h1>"
        "<article><style>.fig{margin:64px}</style>November 16, 2026. "
        "Open models now work for long-horizon agentic workloads with enough text.</article></body></html>"
    )

    def handler(request):
        if request.url.path == "/blog":
            return httpx.Response(200, text='<a href="/blog/item-a">Item A</a>')
        return httpx.Response(200, text=detail)

    src = SourceConfig(
        id="blog",
        name="Blog",
        type="html",
        url="https://example.com/blog",
        parser=HtmlParserConfig(base_url="https://example.com", list_selector="a[href^='/blog/']", content_selector="article"),
    )
    result = HtmlAdapter().fetch(src, SourceState(source_id="blog"), make_ctx(handler))
    assert result.errors == []
    it = result.items[0]
    assert it.published_at is not None and it.published_at.date().isoformat() == "2026-11-16"
    assert "margin" not in it.content_text
    assert "Open models" in it.content_text


def test_parse_datetime_english_months():
    from pipeline.adapters.base import parse_datetime

    assert parse_datetime("November 16, 2026").date().isoformat() == "2026-11-16"
    assert parse_datetime("Dec 7, 2026").date().isoformat() == "2026-12-07"
    assert parse_datetime("Sept 3rd, 2026").date().isoformat() == "2026-09-03"


def test_rss_adapter_filter_min_content_and_title_regex():
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Releases</title>
  <item><title>v2.0.0</title><link>https://example.com/v2</link><guid>v2</guid>
    <pubDate>Mon, 14 Dec 2026 18:00:00 GMT</pubDate>
    <description>A major release with a long list of new features and breaking changes documented in detail.</description></item>
  <item><title>v2.0.1</title><link>https://example.com/v2-1</link><guid>v2-1</guid>
    <pubDate>Tue, 15 Dec 2026 18:00:00 GMT</pubDate>
    <description>Bug fixes and reliability improvements</description></item>
  <item><title>v2.0.2-alpha.1</title><link>https://example.com/v2-alpha</link><guid>v2a</guid>
    <pubDate>Wed, 16 Dec 2026 18:00:00 GMT</pubDate>
    <description>A long enough prerelease description that should be excluded by the title regex filter.</description></item>
</channel></rss>"""

    src = SourceConfig(
        id="releases",
        name="Releases",
        type="rss",
        url="https://example.com/feed.xml",
        max_items_per_run=10,
        filter={"min_content_chars": 50, "exclude_title_regex": "alpha|beta"},
    )
    result = RssAdapter().fetch(
        src, SourceState(source_id="releases"), make_ctx(lambda r: httpx.Response(200, content=feed.encode("utf-8")))
    )
    assert result.errors == []
    assert [it.title for it in result.items] == ["v2.0.0"]


def test_rss_adapter_exclude_link_regex_filters_github_prerelease_tags():
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Releases</title>
  <item><title>v2.0.0</title><link>https://github.com/acme/app/releases/tag/v2.0.0</link><guid>a</guid>
    <pubDate>Mon, 14 Dec 2026 18:00:00 GMT</pubDate><description>Stable release notes.</description></item>
  <item><title>v2.0.1</title><link>https://github.com/acme/app/releases/tag/v2.0.1-rc1</link><guid>b</guid>
    <pubDate>Tue, 15 Dec 2026 18:00:00 GMT</pubDate><description>Release candidate notes.</description></item>
</channel></rss>"""
    src = SourceConfig(
        id="releases",
        name="Releases",
        type="rss",
        url="https://example.com/feed.xml",
        filter={"exclude_link_regex": "(rc|alpha|beta)\\d*$"},
    )
    result = RssAdapter().fetch(
        src, SourceState(source_id="releases"), make_ctx(lambda r: httpx.Response(200, content=feed.encode("utf-8")))
    )
    assert [it.title for it in result.items] == ["v2.0.0"]


def test_html_adapter_item_mode_with_inline_entries():
    page = """<html><body>
      <div class="update" id="2026-08-26">
        <div data-component-part="update-description">GLM-5.3-Flash</div>
        <div data-component-part="update-content">Native visual capabilities and efficient hybrid architecture.</div>
      </div>
      <div class="update" id="2026-08-18">
        <div data-component-part="update-description">GLM-5.3</div>
        <div data-component-part="update-content">Stronger coding capabilities and benchmark results.</div>
      </div>
    </body></html>"""

    src = SourceConfig(
        id="zai_docs",
        name="Z.ai Release Notes",
        type="html",
        url="https://docs.z.ai/release-notes/new-released",
        max_items_per_run=5,
        parser=HtmlParserConfig(
            base_url="https://docs.z.ai",
            item_selector="div.update",
            item_title_selector='[data-component-part="update-description"]',
            item_content_selector='[data-component-part="update-content"]',
            max_detail_fetches=5,
        ),
    )
    ctx = make_ctx(lambda r: httpx.Response(200, text=page))
    first = HtmlAdapter().fetch(src, SourceState(source_id="zai_docs"), ctx)
    assert first.errors == []
    assert [it.title for it in first.items] == ["GLM-5.3-Flash", "GLM-5.3"]
    assert first.items[0].published_at.date().isoformat() == "2026-08-26"
    assert "Native visual" in first.items[0].content_text
    assert first.items[0].url != first.items[1].url
    assert "update=2026-08-26-glm-5-3-flash" in first.items[0].url
    second = HtmlAdapter().fetch(src, first.state, ctx)
    assert second.items == []


def test_html_adapter_item_mode_with_links_and_date_text():
    page = """<html><body>
      <div class="menu-card"><a href="/en/blog/kimi-k3-2-flash"></a><h2>Kimi K3.2 Flash</h2><time datetime="2026-12-22">Dec 22, 2026</time></div>
      <div class="menu-card"><a href="/en/blog/kimi-k3-2-flash"></a><h2>Kimi K3.2 Flash (dup)</h2><p>2026-12-22</p></div>
      <div class="menu-card"><a href="/en/blog/kimi-k3-1-pro"></a><h2>Kimi K3.1 Pro</h2><p>2026-10-24</p></div>
    </body></html>"""

    src = SourceConfig(
        id="kimi_blog",
        name="Kimi Research Blog",
        type="html",
        url="https://www.kimi.com/blog/",
        max_items_per_run=5,
        parser=HtmlParserConfig(
            base_url="https://www.kimi.com",
            item_selector="div.menu-card",
            item_title_selector="h2",
            item_link_selector="a[href]",
            max_detail_fetches=5,
        ),
    )
    result = HtmlAdapter().fetch(src, SourceState(source_id="kimi_blog"), make_ctx(lambda r: httpx.Response(200, text=page)))
    assert result.errors == []
    assert [it.title for it in result.items] == ["Kimi K3.2 Flash", "Kimi K3.1 Pro"]
    assert result.items[0].url == "https://www.kimi.com/en/blog/kimi-k3-2-flash"
    assert result.items[0].published_at.date().isoformat() == "2026-12-22"
    assert result.items[1].published_at.date().isoformat() == "2026-10-24"


def test_hn_front_page_filters():
    def handler(request):
        assert request.url.path.endswith("/search")
        return httpx.Response(200, json=HN_JSON)

    src = SourceConfig(
        id="hn_front",
        name="HN",
        type="hn",
        vendor="HackerNews",
        tier=2,
        options={"mode": "front_page", "min_points": 30, "require_ai_keywords": True, "ai_keywords": ["LLM", "AI"]},
    )
    result = HnAdapter().fetch(src, SourceState(source_id="hn_front"), make_ctx(handler))
    assert result.errors == []
    assert len(result.items) == 1
    it = result.items[0]
    assert it.external_id == "1"
    assert it.metrics == {"points": 120, "comments": 30}
    assert it.extra["hn_url"] == "https://news.ycombinator.com/item?id=1"


def test_hf_models_filters_and_seen():
    def handler(request):
        return httpx.Response(200, json=HF_JSON)

    src = SourceConfig(
        id="hf_models",
        name="HF",
        type="huggingface",
        tier=2,
        options={"endpoint": "models", "min_trending_score": 10, "min_likes": 50},
    )
    ctx = make_ctx(handler)
    first = HuggingfaceAdapter().fetch(src, SourceState(source_id="hf_models"), ctx)
    assert len(first.items) == 1
    assert first.items[0].external_id == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert first.items[0].metrics["likes"] == 800
    second = HuggingfaceAdapter().fetch(src, first.state, ctx)
    assert second.items == []


def test_x_account_without_provider_is_graceful():
    src = SourceConfig(id="x_openai", name="OpenAI", type="x_account", handle="OpenAI", tier=0)
    result = XAccountAdapter().fetch(src, SourceState(source_id="x_openai"), make_ctx(lambda r: httpx.Response(200)))
    assert result.items == []
    assert any("未配置" in e for e in result.errors)


def test_all_adapters_registered():
    assert set(ADAPTERS) == {
        "rss",
        "html",
        "hn",
        "github_trending",
        "github_releases",
        "huggingface",
        "x_account",
        "json_api",
        "stepfun",
    }


def test_github_releases_adapter_latest_and_dedupe():
    payload = {
        "tag_name": "v1.2.0",
        "name": "v1.2.0",
        "html_url": "https://github.com/ggml-org/llama.cpp/releases/tag/v1.2.0",
        "published_at": "2026-12-16T10:52:54Z",
        "body": "Stable release notes with enough detail for the summary pipeline." * 20,
        "author": {"login": "ggerganov"},
    }

    def handler(request):
        assert request.url.path == "/repos/ggml-org/llama.cpp/releases/latest"
        return httpx.Response(200, json=payload)

    src = SourceConfig(
        id="llamacpp_releases",
        name="llama.cpp Releases",
        type="github_releases",
        url="https://api.github.com/repos/ggml-org/llama.cpp/releases/latest",
        filter={"include_title_regex": r"^v\d+\.\d+"},
    )
    first = ADAPTERS["github_releases"].fetch(src, SourceState(source_id=src.id), make_ctx(handler))
    assert first.errors == []
    assert len(first.items) == 1
    assert first.items[0].external_id == "v1.2.0"
    assert first.items[0].published_at.year == 2026

    second = ADAPTERS["github_releases"].fetch(src, first.state, make_ctx(handler))
    assert second.items == []


def test_rss_adapter_extracts_images_from_media_and_content():
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel><title>AI Feed</title>
  <item>
    <title>LLM Benchmark deep dive</title>
    <link>https://example.com/news/benchmark</link>
    <guid>bench-1</guid>
    <pubDate>Mon, 14 Dec 2026 18:00:00 GMT</pubDate>
    <description>Short summary</description>
    <media:content url="https://cdn.example.com/media-chart.jpg" type="image/jpeg" />
    <media:thumbnail url="https://cdn.example.com/thumb.png" />
    <content:encoded><![CDATA[<p>Model evaluation results</p><img src="/inline/benchmark.png" alt="benchmark"><img src="https://example.com/logo.png">]]></content:encoded>
  </item>
</channel></rss>"""

    def handler(request):
        return httpx.Response(200, content=feed.encode("utf-8"))

    src = SourceConfig(id="aifeed", name="AI Feed", type="rss", url="https://example.com/feed.xml")
    result = RssAdapter().fetch(src, SourceState(source_id="aifeed"), make_ctx(handler))
    assert result.errors == []
    assert result.items[0].images == [
        "https://cdn.example.com/media-chart.jpg",
        "https://cdn.example.com/thumb.png",
        "https://example.com/inline/benchmark.png",
    ]

    filtered_src = SourceConfig(
        id="aifeed",
        name="AI Feed",
        type="rss",
        url="https://example.com/feed.xml",
        filter={"exclude_image_regex": "thumb"},
    )
    filtered = RssAdapter().fetch(filtered_src, SourceState(source_id="aifeed"), make_ctx(handler))
    assert filtered.items[0].images == [
        "https://cdn.example.com/media-chart.jpg",
        "https://example.com/inline/benchmark.png",
    ]

    no_images_src = SourceConfig(
        id="aifeed",
        name="AI Feed",
        type="rss",
        url="https://example.com/feed.xml",
        options={"extract_images": False},
    )
    no_images = RssAdapter().fetch(no_images_src, SourceState(source_id="aifeed"), make_ctx(handler))
    assert no_images.items[0].images == []


def test_html_adapter_extracts_relevant_eval_images_and_skips_cover():
    html = """<html><head>
      <meta property="og:image" content="https://cdn.example.com/cover.jpg">
      <meta property="og:title" content="LLM Benchmark Report">
    </head><body>
      <h1>LLM Benchmark Report</h1>
      <article><p>Evaluation results across models.</p>
        <img src="https://cdn.example.com/score-chart.png" alt="Model benchmark scores">
        <img src="https://cdn.example.com/office.png" alt="team photo">
        <img src="https://cdn.example.com/avatar.jpg">
      </article>
    </body></html>"""
    src = SourceConfig(
        id="blog",
        name="Blog",
        type="html",
        url="https://example.com/news",
        parser=HtmlParserConfig(base_url="https://example.com", content_selector="article"),
    )
    item = ADAPTERS["html"]._extract_detail(
        src, src.parser, "https://example.com/news/benchmark", html, False
    )
    assert item is not None
    assert item.images == ["https://cdn.example.com/score-chart.png"]


def test_json_api_adapter_seen_ids_and_images():
    payload = {
        "data": {
            "list": [
                {
                    "id": 1,
                    "ttl": "LLM Benchmark post",
                    "cont": '<p>Model evaluation result</p><img src="/chart.png">',
                    "img": "https://cdn.example.com/cover.webp",
                    "date": "20261216",
                }
            ]
        }
    }
    src = SourceConfig(
        id="api",
        name="API",
        type="json_api",
        url="https://example.com/api/list",
        options={
            "items_path": "data.list",
            "title_path": "ttl",
            "content_path": "cont",
            "date_path": "date",
            "id_path": "id",
            "image_path": "img",
            "url_template": "https://example.com/post/{id}",
        },
    )
    ctx = make_ctx(lambda r: httpx.Response(200, json=payload))
    first = ADAPTERS["json_api"].fetch(src, SourceState(source_id="api"), ctx)
    assert len(first.items) == 1
    assert first.items[0].images == [
        "https://cdn.example.com/cover.webp",
        "https://example.com/chart.png",
    ]
    second = ADAPTERS["json_api"].fetch(src, first.state, ctx)
    assert second.items == []


def test_parse_datetime_day_month_year():
    from pipeline.adapters.base import parse_datetime

    dt = parse_datetime("8 December 2026")
    assert dt is not None and (dt.year, dt.month, dt.day) == (2026, 12, 8)


def test_rss_adapter_resolves_relative_links():
    feed = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
    <item><title>Post A</title><link>/post-a/</link><guid>/post-a/</guid>
    <pubDate>Tue, 15 Dec 2026 00:00:00 GMT</pubDate><description>hello</description></item>
    </channel></rss>"""

    def handler(request):
        return httpx.Response(200, text=feed, headers={"content-type": "application/rss+xml"})

    src = SourceConfig(id="s", name="S", type="rss", url="https://example.com/feed.xml")
    res = ADAPTERS["rss"].fetch(src, SourceState(source_id="s"), make_ctx(handler))
    assert len(res.items) == 1
    assert res.items[0].url == "https://example.com/post-a/"


def test_html_adapter_jsonld_date():
    html = """<html><head><script type="application/ld+json">
    {"@context":"https://schema.org","@type":"BlogPosting","datePublished":"2026-12-15T08:00:00Z"}
    </script></head><body><main><script type="application/ld+json">{"x":1}</script>
    <article><h1>Hello</h1><p>Body text long enough for extraction.</p></article></main></body></html>"""

    def handler(request):
        return httpx.Response(200, text=html)

    src = SourceConfig(
        id="cohere",
        name="Cohere",
        type="html",
        url="https://example.com/blog",
        parser=HtmlParserConfig(
            base_url="https://example.com",
            list_selector="a[href^='/blog/']",
            content_selector="article",
        ),
    )
    res = ADAPTERS["html"].fetch(src, SourceState(source_id="cohere"), make_ctx(handler))
    # 列表页无链接；直接验证详情提取函数
    item = ADAPTERS["html"]._extract_detail(src, src.parser, "https://example.com/blog/x", html, False)
    assert item is not None
    assert item.published_at is not None and item.published_at.year == 2026
    assert "Hello" in item.title


def test_html_adapter_keep_noscript():
    html = """<html><head><meta property="og:title" content="Title · Site"></head><body>
    <noscript><article><h1>Real Title</h1><time datetime="2026-12-21">2026-12-21</time>
    <p>本文正文位于 noscript 静态兜底页中，包含足够长的内容用于验证标题、日期与正文抽取是否正常。</p></article></noscript>
    </body></html>"""

    def parser(**kw):
        return HtmlParserConfig(
            base_url="https://example.com",
            title_selector="h1",
            content_selector="article",
            **kw,
        )

    src = SourceConfig(id="ob", name="OB", type="html", url="https://example.com/news", parser=parser(keep_noscript=True))
    item = ADAPTERS["html"]._extract_detail(src, src.parser, "https://example.com/blog/x", html, False)
    assert item is not None
    assert item.title == "Real Title"
    assert item.published_at is not None and item.published_at.month == 12
    assert "noscript 静态兜底页" in item.content_text

    src_default = SourceConfig(id="ob2", name="OB2", type="html", url="https://example.com/news", parser=parser())
    item2 = ADAPTERS["html"]._extract_detail(src_default, src_default.parser, "https://example.com/blog/x", html, False)
    assert item2 is not None and "noscript 静态兜底页" not in item2.content_text


def test_html_adapter_item_section_mode():
    html = """<div class="mdx-content-body">
    <h2 class="mdx-h2" id="a">2026-09-22 MiMo-V2.6 系列发布</h2>
    <ul><li><p>mimo-v2.6-pro：旗舰模型</p></li></ul>
    <h2 class="mdx-h2" id="b">2026-06-02 mimo-v2.5-asr 发布</h2>
    <p>语音模型更新</p>
    </div>"""

    def handler(request):
        return httpx.Response(200, text=html)

    src = SourceConfig(
        id="mimo",
        name="MiMo",
        type="html",
        url="https://example.com/docs/updates",
        parser=HtmlParserConfig(
            base_url="https://example.com",
            item_selector="h2.mdx-h2",
            item_section_mode=True,
            max_detail_fetches=5,
        ),
    )
    res = ADAPTERS["html"].fetch(src, SourceState(source_id="mimo"), make_ctx(handler))
    assert [it.title for it in res.items] == ["MiMo-V2.6 系列发布", "mimo-v2.5-asr 发布"]
    assert res.items[0].published_at is not None and res.items[0].published_at.month == 9
    assert "mimo-v2.6-pro" in res.items[0].content_text
    assert "语音模型更新" in res.items[1].content_text
    assert "mimo-v2.6-pro" not in res.items[1].content_text


def test_json_api_adapter_get_nested_ms_timestamp():
    payload = {
        "sub_article_list": [
            {
                "ArticleMeta": {"PublishDate": 1797177600000},
                "ArticleSubContentZh": {"Title": "Seed 新模型", "Abstract": "摘要内容", "TitleKey": "seed-new"},
            }
        ]
    }

    def handler(request):
        assert request.method == "GET"
        assert request.url.params.get("article_type") == "2"
        return httpx.Response(200, json=payload)

    src = SourceConfig(
        id="seed",
        name="Seed",
        type="json_api",
        url="https://example.com/api/list",
        options={
            "params": {"article_type": 2, "count": 20},
            "items_path": "sub_article_list",
            "title_path": ["ArticleSubContentZh.Title"],
            "content_path": ["ArticleSubContentZh.Abstract"],
            "date_path": "ArticleMeta.PublishDate",
            "url_template": "https://example.com/zh/blog/{ArticleSubContentZh.TitleKey}",
        },
    )
    res = ADAPTERS["json_api"].fetch(src, SourceState(source_id="seed"), make_ctx(handler))
    assert len(res.items) == 1
    it = res.items[0]
    assert it.title == "Seed 新模型"
    assert it.content_text == "摘要内容"
    assert it.url == "https://example.com/zh/blog/seed-new"
    assert it.published_at is not None and it.published_at.year == 2026


def test_json_api_adapter_post_and_dates(tmp_path=None):
    payload = {"data": {"list": [{"id": 7, "ttl": "CAD Agent", "cont": "<p>Hello <b>world</b></p>", "rgstYmd": "20261216"}]}}
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["body"] = request.content
        seen["today"] = request.url.params.get("schExpsYmd")
        return httpx.Response(200, json=payload)

    src = SourceConfig(
        id="lg",
        name="LG",
        type="json_api",
        url="https://example.com/api/list",
        options={
            "params": {"pg": 1, "schExpsYmd": "{today_seoul}"},
            "items_path": "data.list",
            "title_path": "ttl",
            "content_path": "cont",
            "date_path": "rgstYmd",
            "url_template": "https://example.com/view?seq={id}",
        },
    )
    res = ADAPTERS["json_api"].fetch(src, SourceState(source_id="lg"), make_ctx(handler))
    assert seen["method"] == "GET"
    assert len(seen["today"]) == 8 and seen["today"].startswith("20")
    assert res.items[0].content_text == "Hello world"
    assert (res.items[0].published_at.year, res.items[0].published_at.month, res.items[0].published_at.day) == (2026, 12, 16)

    posted = {"data": {"list": [{"title": "Hy", "content": "abc", "displayPublishTime": 1794758400, "customUrl": "hy"}]}}

    def post_handler(request):
        seen["post_method"] = request.method
        return httpx.Response(200, json=posted)

    src2 = SourceConfig(
        id="hy",
        name="Hy",
        type="json_api",
        url="https://example.com/api/blog",
        options={
            "method": "POST",
            "body": {},
            "items_path": "data.list",
            "title_path": "title",
            "content_path": "content",
            "date_path": "displayPublishTime",
            "url_template": "https://example.com/research/{customUrl}",
        },
    )
    res2 = ADAPTERS["json_api"].fetch(src2, SourceState(source_id="hy"), make_ctx(post_handler))
    assert seen["post_method"] == "POST"
    assert res2.items[0].url == "https://example.com/research/hy"
    assert res2.items[0].published_at is not None


def test_stepfun_parse_and_adapter():
    js = (
        'const c5=[{slug:"step-5",date:"2026-12-01",dateLabel:"2026年12月1日",title:"Step 5 发布",'
        'blocks:[{t:"p",md:"第一段 **内容**"},{t:"ul",items:["要点 A","要点 B"]}],'
        'excerpt:"这是摘要"},{slug:"step-4",date:"2026-11-01",dateLabel:"x",title:"旧版",'
        'blocks:[{t:"p",md:"旧内容"}],excerpt:"旧摘要"}];'
    )
    from pipeline.adapters.stepfun import parse_stepfun_news

    parsed = parse_stepfun_news(js)
    assert len(parsed) == 2
    assert parsed[0]["title"] == "Step 5 发布"
    assert "第一段" in parsed[0]["content"] and "要点 B" in parsed[0]["content"]

    html = '<html><body><script type="module" src="/assets/index-abc123.js"></script></body></html>'

    def handler(request):
        if request.url.path.endswith("index-abc123.js"):
            return httpx.Response(200, text=js)
        return httpx.Response(200, text=html)

    src = SourceConfig(id="stepfun", name="StepFun", type="stepfun", url="https://example.com/news")
    res = ADAPTERS["stepfun"].fetch(src, SourceState(source_id="stepfun"), make_ctx(handler))
    assert len(res.items) == 2
    assert res.items[0].url == "https://example.com/news/step-5"
    assert res.items[0].published_at is not None and res.items[0].published_at.month == 12
