from pipeline.images import (
    extract_images_from_html,
    extract_markdown_images,
    normalize_images,
)


def test_normalize_images_filters_noise_and_upgrades_https():
    urls = [
        "http://cdn.example.com/benchmark-chart.png?w=1200#frag",
        "https://cdn.example.com/benchmark-chart.png?w=1200",
        "https://cdn.example.com/benchmark-chart-800x450.png",
        "https://example.com/favicon.ico",
        "https://example.com/static/logo.png",
        "https://images.example.com/SA-web-logo-300x58.png",
        "https://s3.example.com/cube365-prod/related-content/abc.png",
        "https://images.example.com/ad_banner_with-date.png",
        "https://example.com/files/databricks-default.png",
        "https://tldr.tech/tldr-share.jpg",
        "https://shields.io/badge/license-MIT-blue.svg",
        "https://cdn.example.com/diagram.svg",
        "https://pbs.twimg.com/profile_images/123/avatar.jpg",
        "data:image/png;base64,AAAA",
        "//cdn.example.com/lead.webp",
    ]
    out = normalize_images(urls, base_url="https://example.com/post")
    assert out == [
        "https://cdn.example.com/benchmark-chart.png?w=1200",
        "https://cdn.example.com/lead.webp",
    ]


def test_normalize_images_resolves_relative_and_limits():
    urls = [f"img/{i}.png" for i in range(12)]
    out = normalize_images(urls, base_url="https://example.com/news/post/", limit=8)
    assert len(out) == 8
    assert out[0] == "https://example.com/news/post/img/0.png"


def test_extract_images_from_html_meta_and_inline():
    html = """<html><head>
      <meta property="og:image" content="/og/cover.jpg">
      <meta name="twitter:image" content="https://cdn.example.com/twitter.png">
    </head><body><article>
      <img src="/img/chart.png" alt="chart">
      <img src="data:image/gif;base64,AAAA" data-src="https://cdn.example.com/lazy.webp">
      <img srcset="https://cdn.example.com/small.png 480w, https://cdn.example.com/large.png 1200w">
      <img src="https://example.com/icons/icon-192.png">
    </article></body></html>"""
    images = extract_images_from_html(html, base_url="https://example.com/news/post")
    assert images == [
        "https://example.com/og/cover.jpg",
        "https://cdn.example.com/twitter.png",
        "https://example.com/img/chart.png",
        "https://cdn.example.com/lazy.webp",
        "https://cdn.example.com/large.png",
    ]


def test_extract_markdown_images_skips_badges():
    md = """# Project
    ![benchmark](docs/bench.png)
    ![build](https://img.shields.io/github/actions/workflow/status/acme/x/ci.svg)
    <p align="center"><img src="https://cdn.example.com/demo.gif" width="600"></p>
    """
    images = extract_markdown_images(md, base_url="https://github.com/acme/x/raw/HEAD/")
    assert images == [
        "https://github.com/acme/x/raw/HEAD/docs/bench.png",
        "https://cdn.example.com/demo.gif",
    ]
