from __future__ import annotations

import random
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from pipeline import fetcher
from pipeline.config import PipelineConfig, SourceConfig, XProviderConfig
from pipeline.models import FetchResult, SourceState


@dataclass
class RunContext:
    client: httpx.Client
    config: PipelineConfig
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    env: dict[str, str] = field(default_factory=dict)
    x_provider_config: XProviderConfig = field(default_factory=XProviderConfig)
    fetch_stats: dict[str, int] = field(default_factory=dict)


class BaseAdapter(ABC):
    type_name: str = ""

    @abstractmethod
    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        """返回本次新增的 RawItem 列表和新状态。单源失败用 errors 返回，不要拖垮整轮。"""


def parse_datetime(value: Any) -> datetime | None:
    """宽松解析各种时间表示，统一成带时区的 UTC datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, time.struct_time):
        return datetime(*value[:6], tzinfo=timezone.utc)
    if isinstance(value, (tuple, list)) and len(value) >= 6:
        try:
            return datetime(*[int(x) for x in value[:6]], tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    # ISO8601（兼容 Z 后缀与毫秒）
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    # RFC 2822（RSS 常见）
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    # 纯日期 YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD / YYYY年M月D日
    m = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            return None
    # 英文日期（部分博客页面正文，如 "November 16, 2026" / "Dec 7, 2026" / "8 December 2026"）
    months = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    m = re.match(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", text)
    if m:
        month = months.get(m.group(1)[:3].lower())
        if month:
            try:
                return datetime(int(m.group(3)), month, int(m.group(2)), tzinfo=timezone.utc)
            except ValueError:
                return None
    m = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text)
    if m:
        month = months.get(m.group(2)[:3].lower())
        if month:
            try:
                return datetime(int(m.group(3)), month, int(m.group(1)), tzinfo=timezone.utc)
            except ValueError:
                return None
    return None


def build_keyword_matcher(keywords: list[str]):
    """英文关键词做词边界匹配（"ai" 不会命中 "email"），中文关键词直接子串匹配。"""
    patterns = []
    for kw in keywords:
        kw = (kw or "").strip()
        if not kw:
            continue
        escaped = re.escape(kw.lower())
        if re.fullmatch(r"[a-z0-9][a-z0-9 .\-+]*", kw.lower()):
            patterns.append(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])")
        else:
            patterns.append(escaped)
    if not patterns:
        return lambda _text: False
    regex = re.compile("|".join(patterns), re.IGNORECASE)

    def match(text: str | None) -> bool:
        return bool(text and regex.search(text))

    match.regex = regex  # type: ignore[attr-defined]
    return match


def request_with_retry(
    ctx: RunContext,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    retries: int = 2,
    allow_browser: bool = False,
    method: str = "GET",
    json_body: dict[str, Any] | None = None,
) -> httpx.Response:
    """GET + 反爬回退 + 指数退避重试。

    - 随机浏览器请求头（可配置关闭）；
    - 遇到 403/429/503/Cloudflare 验证页时：curl_cffi TLS 指纹回退 → （HTML 请求）无头浏览器渲染回退；
    - 网络错误 / 429 / 5xx 指数退避 + 抖动重试。
    """
    last_exc: Exception | None = None
    last_resp: httpx.Response | None = None
    timeout = timeout or float(ctx.config.http.timeout_sec)
    http_cfg = ctx.config.http
    use_random = bool(getattr(http_cfg, "random_headers", True))
    allow_curl = bool(getattr(http_cfg, "curl_fallback", True)) and method.upper() == "GET"
    allow_browser = bool(allow_browser) and bool(getattr(http_cfg, "browser_fallback", True)) and method.upper() == "GET"
    browser_timeout = float(getattr(http_cfg, "browser_timeout_sec", 30) or 30)
    # 测试使用 MockTransport 时不触发外部 curl/浏览器回退
    is_mock = isinstance(getattr(ctx.client, "_transport", None), httpx.MockTransport)
    if is_mock:
        allow_curl = False
        allow_browser = False

    merged_headers = fetcher.build_headers(headers, enabled=use_random)
    has_auth = fetcher._has_auth(merged_headers)
    if use_random:
        fetcher.bump(ctx.fetch_stats, "random_headers")
    curl_tried = False
    browser_tried = False

    for attempt in range(retries + 1):
        try:
            if method.upper() == "GET":
                resp = ctx.client.get(url, params=params, headers=merged_headers, timeout=timeout)
            else:
                resp = ctx.client.request(
                    method.upper(), url, params=params, headers=merged_headers, timeout=timeout, json=json_body
                )
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * (2**attempt) + random.uniform(0, 0.5))
                continue
            raise

        last_resp = resp
        blocked = fetcher.is_blocked_response(resp)
        if blocked and not has_auth:
            # 1) curl_cffi 浏览器 TLS 指纹回退
            if allow_curl and not curl_tried:
                curl_tried = True
                alt = fetcher.curl_get(url, params=params, headers=headers, timeout=timeout)
                if alt is not None:
                    fetcher.bump(ctx.fetch_stats, "curl_cffi")
                    if not fetcher.is_blocked_response(alt):
                        return alt
                    last_resp = alt
            # 2) 无头浏览器渲染回退（仅 HTML 类请求）
            if allow_browser and not browser_tried:
                browser_tried = True
                alt = fetcher.browser_get(
                    url,
                    headers=fetcher.build_headers(headers, enabled=True),
                    timeout=timeout,
                    browser_timeout=browser_timeout,
                )
                if alt is not None:
                    fetcher.bump(ctx.fetch_stats, "browser")
                    if not fetcher.is_blocked_response(alt):
                        return alt
                    last_resp = alt

        retryable = resp.status_code == 429 or resp.status_code >= 500 or (blocked and not has_auth)
        if retryable and attempt < retries:
            retry_after = resp.headers.get("Retry-After")
            try:
                base_delay = float(retry_after) if retry_after and retry_after.isdigit() else 2 * (2**attempt)
            except ValueError:
                base_delay = 2 * (2**attempt)
            time.sleep(min(base_delay, 10) + random.uniform(0, 0.5))
            if use_random:
                # 下次重试换一套浏览器画像
                merged_headers = fetcher.build_headers(headers, enabled=True)
            continue
        return last_resp if last_resp is not None else resp

    if last_resp is not None:
        return last_resp
    if last_exc:
        raise last_exc
    raise RuntimeError("unreachable")
