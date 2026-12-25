from pipeline.images import (
    extract_image_candidates_from_html,
    extract_images_from_html,
    extract_markdown_images,
    filter_relevant_images,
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


def test_filter_relevant_images_keeps_eval_release_and_ai_diagrams():
    candidates = [
        ("https://cdn.example.com/benchmark-chart.png", ""),
        ("https://cdn.example.com/chart.png", "Figure 1: benchmark and leaderboard comparison across models"),
        ("https://cdn.example.com/release.png", "Introducing Qwen 4, our new open model"),
        ("https://cdn.example.com/arch.png", "Model architecture diagram for the agent pipeline"),
        ("https://cdn.example.com/cover.jpg", ""),
        ("https://cdn.example.com/office.png", "Our team photo in the office"),
        ("https://cdn.example.com/logo.png", "Model benchmark logo"),
    ]
    out = filter_relevant_images(candidates, item_text="Qwen 4 LLM release with benchmark evaluation")
    assert out == [
        "https://cdn.example.com/benchmark-chart.png",
        "https://cdn.example.com/chart.png",
        "https://cdn.example.com/release.png",
        "https://cdn.example.com/arch.png",
    ]


def test_filter_relevant_images_x_tweet_promo_is_dropped_but_model_scores_kept():
    promo_text = (
        "everyone is doing intro posts so i am trying to announce our handle change to @AIE "
        "current tracks: outcome engines, Evals, System One models, Sovereign AI"
    )
    promo = [("https://pbs.twimg.com/media/promo.jpg", promo_text)]
    assert (
        filter_relevant_images(
            promo, item_text=promo_text, policy="ai", allow_visual=False
        )
        == []
    )
    score_text = "Alibaba's Qwen Audio 3.1 Realtime Flash scores 84.7 on the Speech leaderboard"
    score = [("https://pbs.twimg.com/media/chart.jpg", score_text)]
    assert filter_relevant_images(
        score, item_text=score_text, policy="ai", allow_visual=False
    ) == ["https://pbs.twimg.com/media/chart.jpg"]
    release_text = "Introducing Qwen 4, our new open model"
    release = [("https://pbs.twimg.com/media/release.jpg", release_text)]
    assert filter_relevant_images(
        release, item_text=release_text, policy="ai", allow_visual=False
    ) == ["https://pbs.twimg.com/media/release.jpg"]
    # 非官方账号关闭 release 分支后，普通产品功能里的 launch 不应保留图片
    feature_text = "Available on Claude Pro plans. Each project keeps its own repositories. Website launch project."
    feature = [("https://pbs.twimg.com/media/feature.jpg", feature_text)]
    assert (
        filter_relevant_images(
            feature,
            item_text=feature_text,
            policy="ai",
            allow_visual=False,
            allow_release=False,
        )
        == []
    )


def test_filter_relevant_images_policy_always_and_off():
    candidates = [
        ("https://cdn.example.com/chart-1.png", "Qwen 4 benchmark scores"),
        ("https://cdn.example.com/chart-2.png", ""),
    ]
    assert filter_relevant_images(candidates, item_text="DeepSeek V4 evaluation", policy="always") == [
        "https://cdn.example.com/chart-1.png",
        "https://cdn.example.com/chart-2.png",
    ]
    assert filter_relevant_images(candidates, item_text="DeepSeek V4 evaluation", policy="off") == []


def test_html_context_extraction_and_relevance_filter():
    html = """<html><body><article>
      <p>新模型 Qwen 4 发布，下面是评分对比。</p>
      <figure><img src="/img/compare.png" alt="模型评分对比"><figcaption>Qwen 4 vs GPT-5 benchmark scores</figcaption></figure>
      <p>发布会现场照片</p><img src="/img/event.png" alt="发布会现场">
    </article></body></html>"""
    candidates = extract_image_candidates_from_html(html, base_url="https://example.com/news/qwen4")
    assert candidates[0][0] == "https://example.com/img/compare.png"
    assert "benchmark scores" in candidates[0][1]
    out = filter_relevant_images(candidates, item_text="Qwen 4 大模型发布与评测")
    assert out == ["https://example.com/img/compare.png"]
