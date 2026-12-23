import httpx
import pytest

from pipeline import fetcher
from pipeline.adapters.base import RunContext, request_with_retry
from pipeline.config import PipelineConfig, XProviderConfig


class FakeClient:
    """非 MockTransport 的假客户端，用于验证 curl/browser 回退逻辑。"""

    _transport = object()

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        item = self.responses.pop(0) if self.responses else httpx.Response(200, text="ok")
        if isinstance(item, Exception):
            raise item
        return item


def _resp(status=200, text="", headers=None, url="https://example.com/x"):
    return httpx.Response(status, text=text, headers=headers or {}, request=httpx.Request("GET", url))


def _ctx(client, **http_kw) -> RunContext:
    cfg = PipelineConfig()
    if http_kw:
        cfg.http = cfg.http.model_copy(update=http_kw)
    return RunContext(client=client, config=cfg, x_provider_config=XProviderConfig())


def test_build_headers_random_browser_profile_and_override():
    h = fetcher.build_headers({"If-None-Match": '"abc"'}, enabled=True, referer="https://example.com/list")
    assert "Chrome" in h["User-Agent"] or "Firefox" in h["User-Agent"] or "Safari" in h["User-Agent"]
    assert "AIDailyBot" not in h["User-Agent"]
    assert h["If-None-Match"] == '"abc"'
    assert h["Referer"] == "https://example.com/list"
    assert h["Accept-Language"]
    assert h["Sec-Fetch-Dest"] == "document"
    disabled = fetcher.build_headers({"X-Test": "1"}, enabled=False)
    assert disabled == {"X-Test": "1"}


def test_is_blocked_response_variants():
    assert fetcher.is_blocked_response(_resp(403, "Forbidden"))
    assert fetcher.is_blocked_response(_resp(429, "slow down"))
    assert fetcher.is_blocked_response(_resp(200, "<html><title>Just a moment...</title>cloudflare</html>"))
    assert not fetcher.is_blocked_response(_resp(404, "not found"))
    assert not fetcher.is_blocked_response(_resp(200, "<html><body>Normal article about AI models</body></html>"))


def test_curl_fallback_on_blocked(monkeypatch):
    client = FakeClient([_resp(403, "<html>Just a moment...</html>")])
    ctx = _ctx(client, curl_fallback=True, browser_fallback=True)
    monkeypatch.setattr(fetcher, "curl_get", lambda *a, **k: _resp(200, "<html>ok</html>"))

    resp = request_with_retry(ctx, "https://example.com/x", retries=0)
    assert resp.status_code == 200
    assert "ok" in resp.text
    assert ctx.fetch_stats.get("curl_cffi") == 1
    assert "browser" not in ctx.fetch_stats


def test_browser_fallback_used_when_allowed_and_curl_fails(monkeypatch):
    client = FakeClient([_resp(503, "<html>Checking your browser...</html>")])
    ctx = _ctx(client, curl_fallback=True, browser_fallback=True)
    monkeypatch.setattr(fetcher, "curl_get", lambda *a, **k: None)
    monkeypatch.setattr(fetcher, "browser_get", lambda *a, **k: _resp(200, "<html>rendered</html>"))

    resp = request_with_retry(ctx, "https://example.com/x", retries=0, allow_browser=True)
    assert resp.status_code == 200
    assert "rendered" in resp.text
    assert ctx.fetch_stats.get("browser") == 1


def test_browser_fallback_skipped_for_non_html_requests(monkeypatch):
    client = FakeClient([_resp(403, "Forbidden")])
    ctx = _ctx(client, curl_fallback=False, browser_fallback=True)
    monkeypatch.setattr(fetcher, "browser_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")))

    resp = request_with_retry(ctx, "https://example.com/feed.xml", retries=0)
    assert resp.status_code == 403
    assert "browser" not in ctx.fetch_stats


def test_auth_requests_do_not_use_curl_or_browser_fallback(monkeypatch):
    client = FakeClient([_resp(403, "Forbidden")])
    ctx = _ctx(client, curl_fallback=True, browser_fallback=True)
    monkeypatch.setattr(fetcher, "curl_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no curl with auth")))
    monkeypatch.setattr(fetcher, "browser_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no browser with auth")))

    resp = request_with_retry(
        ctx, "https://api.example.com/x", headers={"Authorization": "Bearer x"}, retries=0, allow_browser=True
    )
    assert resp.status_code == 403
    assert "curl_cffi" not in ctx.fetch_stats
    assert "browser" not in ctx.fetch_stats


def test_retry_with_new_profile_on_429(monkeypatch):
    client = FakeClient([_resp(429, "slow down", headers={"Retry-After": "0"}), _resp(200, "ok")])
    ctx = _ctx(client, curl_fallback=False, browser_fallback=False)
    sleeps = []
    monkeypatch.setattr("pipeline.adapters.base.time.sleep", lambda s: sleeps.append(s))
    resp = request_with_retry(ctx, "https://example.com/x", retries=1)
    assert resp.status_code == 200
    assert client.calls == 2
    assert sleeps
