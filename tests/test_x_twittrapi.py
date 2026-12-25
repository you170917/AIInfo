from datetime import datetime, timedelta, timezone

import httpx

from pipeline.adapters.base import RunContext
from pipeline.config import PipelineConfig, SourceConfig, XProviderConfig
from pipeline.x_providers.twittrapi import TwittrApiProvider

NOW = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)


def make_ctx(handler, x_cfg=None) -> RunContext:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return RunContext(
        client=client,
        config=PipelineConfig(),
        now=NOW,
        x_provider_config=x_cfg or XProviderConfig(type="twittrapi", count_per_user=20, min_request_interval_sec=0.0, max_requests_per_run=3),
    )


def make_sources():
    return [
        SourceConfig(id="x_openai", name="OpenAI", type="x_account", handle="OpenAI", tier=0, options={"user_id": "111"}),
        SourceConfig(id="x_anthropic", name="Anthropic", type="x_account", handle="AnthropicAI", tier=0, options={"user_id": "222"}),
    ]


def tweet(tid, author_id, username, text, ts, **extra):
    data = {
        "id": tid,
        "url": f"https://x.com/{username}/status/{tid}",
        "text": text,
        "createdAt": ts.isoformat().replace("+00:00", "Z"),
        "author": {"id": author_id, "username": username, "name": username},
        "counts": {"likes": 10, "retweets": 2, "replies": 1},
        "urls": [],
        "replyTo": None,
        "retweetOf": None,
        "isPinned": False,
    }
    data.update(extra)
    return data


def test_twittrapi_batch_filters_and_maps(monkeypatch):
    monkeypatch.setenv("TWITTRAPI_API_KEY", "test-key")
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers.get("X-API-KEY") == "test-key"
        assert request.url.path == "/user/tweets/for/users"
        assert "111" in request.url.params.get("userIds", "")
        return httpx.Response(
            200,
            json={
                "data": [
                    tweet(
                        "1",
                        "111",
                        "OpenAI",
                        "New model released",
                        NOW - timedelta(minutes=5),
                        urls=["https://openai.com/blog"],
                        media=[
                            {"type": "photo", "url": "https://pbs.twimg.com/media/bench.png", "previewUrl": "https://pbs.twimg.com/media/bench.png"},
                            {"type": "video", "url": "https://video.twimg.com/x.mp4", "previewUrl": "https://pbs.twimg.com/media/poster.jpg"},
                        ],
                    ),
                    tweet("2", "222", "AnthropicAI", "Old tweet", NOW - timedelta(hours=30)),
                    tweet("3", "111", "OpenAI", "Reply tweet", NOW - timedelta(minutes=4), replyTo={"id": "99"}),
                    tweet("4", "111", "OpenAI", "RT @someone", NOW - timedelta(minutes=3), retweetOf={"id": "88"}),
                ]
            },
        )

    provider = TwittrApiProvider()
    items, errors = provider.fetch_many(make_sources(), int((NOW - timedelta(hours=24)).timestamp()), make_ctx(handler))
    assert errors == []
    assert len(calls) == 1
    assert len(items) == 1
    it = items[0]
    assert it.source_id == "x_openai"
    assert it.external_id == "1"
    assert it.url == "https://x.com/OpenAI/status/1"
    assert it.author == "@OpenAI"
    assert it.content_text == "New model released"
    assert it.metrics == {"likes": 10, "retweets": 2, "replies": 1}
    assert it.images == ["https://pbs.twimg.com/media/bench.png", "https://pbs.twimg.com/media/poster.jpg"]
    assert it.extra["expanded_urls"] == ["https://openai.com/blog"]


def test_twittrapi_missing_key(monkeypatch):
    monkeypatch.delenv("TWITTRAPI_API_KEY", raising=False)
    items, errors = TwittrApiProvider().fetch_many(make_sources(), 0, make_ctx(lambda r: httpx.Response(200, json={"data": []})))
    assert items == []
    assert any("TWITTRAPI_API_KEY" in e for e in errors)


def test_twittrapi_402_and_429_messages(monkeypatch):
    monkeypatch.setenv("TWITTRAPI_API_KEY", "test-key")
    items, errors = TwittrApiProvider().fetch_many(
        make_sources(), 0, make_ctx(lambda r: httpx.Response(402, json={"error": "No balance left"}))
    )
    assert items == []
    assert any("402" in e for e in errors)
