from datetime import datetime, timedelta, timezone

import httpx

from pipeline.adapters.base import RunContext
from pipeline.config import PipelineConfig, SourceConfig, XProviderConfig
from pipeline.x_providers.xfeedapi import XFeedApiProvider

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def make_ctx(handler, x_cfg=None) -> RunContext:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return RunContext(
        client=client,
        config=PipelineConfig(),
        now=NOW,
        x_provider_config=x_cfg
        or XProviderConfig(type="xfeedapi", min_request_interval_sec=0.0, max_requests_per_run=32, max_tweets_per_run=200),
    )


def make_sources():
    return [
        SourceConfig(id="x_openai", name="OpenAI", type="x_account", handle="OpenAI", tier=0, options={"user_id": "111"}),
        SourceConfig(id="x_anthropic", name="Anthropic", type="x_account", handle="AnthropicAI", tier=0, options={"user_id": "222"}),
    ]


def tweet(tid, username, text, ts, **extra):
    data = {
        "type": "tweet",
        "id": tid,
        "url": f"https://x.com/{username}/status/{tid}",
        "text": text,
        "createdAt": ts.isoformat().replace("+00:00", ".000Z"),
        "author": {"id": "111", "userName": username, "name": username},
        "postType": "original",
        "isReply": False,
        "isQuote": False,
        "isRetweet": False,
        "likeCount": 10,
        "retweetCount": 2,
        "replyCount": 1,
        "urls": [],
        "media": [],
        "quoted_tweet": None,
        "retweeted_tweet": None,
        "isPinned": False,
    }
    data.update(extra)
    return data


def test_xfeedapi_maps_filters_and_uses_per_source_since(monkeypatch):
    monkeypatch.setenv("XFEEDAPI_API_KEY", "xf_test")
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers.get("X-API-Key") == "xf_test"
        assert request.url.path == "/twitter/user/tweets"
        uid = request.url.params.get("userId")
        assert request.url.params.get("includeReplies") == "false"
        if uid == "111":
            return httpx.Response(
                200,
                headers={"X-Credits-Used": "66", "X-Credits-Remaining": "900"},
                json={
                    "status": "success",
                    "msg": "success",
                    "tweets": [
                        tweet(
                            "1",
                            "OpenAI",
                            "New model released",
                            NOW - timedelta(minutes=5),
                            urls=[{"expandedUrl": "https://openai.com/blog", "url": "https://t.co/x"}],
                            media=[
                                {"type": "photo", "url": "https://pbs.twimg.com/media/bench.png", "altText": "bench"},
                                {"type": "video", "url": "https://pbs.twimg.com/amplify_video_thumb/poster.jpg"},
                            ],
                            quoted_tweet={
                                "text": "quoted",
                                "media": [{"type": "photo", "url": "https://pbs.twimg.com/media/quoted.png"}],
                            },
                        ),
                        tweet("2", "OpenAI", "Reply tweet", NOW - timedelta(minutes=4), isReply=True, postType="reply"),
                        tweet("3", "OpenAI", "RT @someone hi", NOW - timedelta(minutes=3), isRetweet=True),
                        tweet("4", "OpenAI", "Old tweet", NOW - timedelta(hours=2)),
                    ],
                },
            )
        assert uid == "222"
        assert request.url.params.get("sinceTime") == "2000"
        return httpx.Response(
            200,
            headers={"X-Credits-Used": "0", "X-Credits-Remaining": "900"},
            json={"status": "success", "msg": "success", "tweets": []},
        )

    ctx = make_ctx(handler)
    provider = XFeedApiProvider()
    items, errors = provider.fetch_many(
        make_sources(),
        {"x_openai": NOW.timestamp() - 1800, "x_anthropic": 2000},
        ctx,
    )
    # 第一条 since 映射用 1000 校验不方便，这里仅确认第二条和请求数
    assert errors == []
    assert len(calls) == 2
    assert len(items) == 1
    assert calls[0].url.params.get("sinceTime") == str(int(NOW.timestamp() - 1800))
    assert calls[1].url.params.get("sinceTime") == "2000"
    it = items[0]
    assert it.source_id == "x_openai"
    assert it.external_id == "1"
    assert it.url == "https://x.com/OpenAI/status/1"
    assert it.author == "@OpenAI"
    assert it.content_text == "New model released"
    assert it.metrics == {"likes": 10, "retweets": 2, "replies": 1}
    assert it.images == [
        "https://pbs.twimg.com/media/bench.png",
        "https://pbs.twimg.com/amplify_video_thumb/poster.jpg",
        "https://pbs.twimg.com/media/quoted.png",
    ]
    assert it.extra["expanded_urls"] == ["https://openai.com/blog"]
    assert ctx.fetch_stats["xfeedapi_requests"] == 2
    assert ctx.fetch_stats["xfeedapi_credits_used"] == 66
    assert ctx.fetch_stats["xfeedapi_credits_remaining"] == 900


def test_xfeedapi_missing_key(monkeypatch):
    monkeypatch.delenv("XFEEDAPI_API_KEY", raising=False)
    items, errors = XFeedApiProvider().fetch_many(
        make_sources(), 0, make_ctx(lambda r: httpx.Response(200, json={"tweets": []}))
    )
    assert items == []
    assert any("XFEEDAPI_API_KEY" in e for e in errors)


def test_xfeedapi_401_stops_requests(monkeypatch):
    monkeypatch.setenv("XFEEDAPI_API_KEY", "xf_bad")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(401, json={"msg": "invalid key"})

    items, errors = XFeedApiProvider().fetch_many(make_sources(), 0, make_ctx(handler))
    assert items == []
    assert len(calls) == 1
    assert any("401" in e for e in errors)


def test_xfeedapi_429_retries_then_reports(monkeypatch):
    monkeypatch.setenv("XFEEDAPI_API_KEY", "xf_test")
    monkeypatch.setattr("pipeline.x_providers.xfeedapi.time.sleep", lambda s: None)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "0"}, json={"msg": "rate limited"})

    items, errors = XFeedApiProvider().fetch_many(make_sources()[:1], 0, make_ctx(handler))
    assert items == []
    assert len(calls) == 4  # 1 + 3 次重试
    assert any("429" in e for e in errors)


def test_xfeedapi_404_continues_to_next_account(monkeypatch):
    monkeypatch.setenv("XFEEDAPI_API_KEY", "xf_test")

    def handler(request):
        if request.url.params.get("userId") == "111":
            return httpx.Response(404, json={"msg": "user not found"})
        return httpx.Response(200, json={"tweets": [tweet("9", "AnthropicAI", "Hello", NOW - timedelta(minutes=1))]})

    provider = XFeedApiProvider()
    items, errors = provider.fetch_many(make_sources(), 0, make_ctx(handler))
    assert errors == []  # 单账号错误不放进全局 errors
    assert len(items) == 1
    assert items[0].source_id == "x_anthropic"
    assert any("404" in e for e in provider.errors_by_source["x_openai"])
    assert "x_anthropic" not in provider.errors_by_source


def test_fetch_x_batch_xfeedapi_per_source_since_and_errors(monkeypatch):
    monkeypatch.setenv("XFEEDAPI_API_KEY", "xf_test")
    from pipeline.models import SourceState
    from pipeline.run import RuntimeSource, _fetch_x_batch

    sources = make_sources()
    states = [
        SourceState(source_id="x_openai", last_published_at=NOW - timedelta(hours=1)),
        SourceState(source_id="x_anthropic", last_published_at=NOW - timedelta(days=30)),
    ]
    group = [RuntimeSource(config=s, state=st) for s, st in zip(sources, states)]
    seen_params = {}

    def handler(request):
        uid = request.url.params.get("userId")
        seen_params[uid] = int(request.url.params.get("sinceTime"))
        if uid == "111":
            return httpx.Response(
                200,
                headers={"X-Credits-Used": "30", "X-Credits-Remaining": "5000"},
                json={"tweets": [tweet("77", "OpenAI", "Fresh", NOW - timedelta(minutes=10))]},
            )
        return httpx.Response(404, json={"msg": "not found"})

    ctx = make_ctx(handler)
    out = _fetch_x_batch(group, ctx, NOW, ctx.x_provider_config)
    assert seen_params["111"] == int((NOW - timedelta(hours=1)).timestamp()) - 300
    # 长期未发推的账号被截断到 7 天前，避免把 sinceTime 拉得太早
    assert seen_params["222"] == int((NOW - timedelta(days=7)).timestamp()) - 300
    items, state, errors = out["x_openai"]
    assert [it.external_id for it in items] == ["77"]
    assert errors == []
    assert state.last_published_at == NOW - timedelta(minutes=10)
    items2, _state2, errors2 = out["x_anthropic"]
    assert items2 == []
    assert any("404" in e for e in errors2)
    assert ctx.fetch_stats["xfeedapi_credits_used"] == 30
    assert ctx.fetch_stats["xfeedapi_credits_remaining"] == 5000
