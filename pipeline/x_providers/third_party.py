from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import feedparser

from pipeline.adapters.base import parse_datetime, request_with_retry
from pipeline.models import RawItem, utcnow
from pipeline.x_providers import XProvider

if TYPE_CHECKING:
    from pipeline.adapters.base import RunContext
    from pipeline.config import SourceConfig


def _base_and_key() -> tuple[str, str]:
    base = os.environ.get("X_PROVIDER_BASE", "").strip().rstrip("/")
    key = os.environ.get("X_PROVIDER_KEY", "").strip()
    if not base:
        raise RuntimeError("缺少环境变量 X_PROVIDER_BASE")
    return base, key


class ThirdPartyXProvider(XProvider):
    """通用的第三方 X 只读 API 适配器（选定服务商后按其文档微调本文件即可）。

    默认约定（可用环境变量 X_PROVIDER_PATH 覆盖路径模板）：
      GET {X_PROVIDER_BASE}{path}?handle={handle}&since_id={since_id}
      Header: Authorization: Bearer {X_PROVIDER_KEY}
      响应: JSON 数组或 {"data": [...]} / {"tweets": [...]}
      每条推文字段: id | id_str, text | full_text, created_at, url(可选),
                    public_metrics | metrics {like_count, retweet_count, reply_count, impression_count}

    RSSHub 路线见 RssHubXProvider（GET {X_PROVIDER_BASE}/twitter/user/{handle}）。
    """

    def fetch_account(
        self, source: "SourceConfig", since_id: str | None, ctx: "RunContext"
    ) -> tuple[list[RawItem], str | None]:
        base, key = _base_and_key()
        path_tpl = os.environ.get("X_PROVIDER_PATH", "/users/{handle}/tweets").strip()
        path = path_tpl.replace("{handle}", source.handle or "")
        params: dict[str, Any] = {"max_results": source.max_items_per_run}
        if since_id:
            params["since_id"] = since_id
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        resp = request_with_retry(ctx, base + path, params=params, headers=headers, timeout=source.timeout_sec)
        if resp.status_code >= 400:
            raise RuntimeError(f"X provider HTTP {resp.status_code}: {resp.text[:120]}")
        payload = resp.json()
        if isinstance(payload, dict):
            rows = payload.get("data") or payload.get("tweets") or payload.get("results") or []
        elif isinstance(payload, list):
            rows = payload
        else:
            rows = []

        items: list[RawItem] = []
        newest_id = since_id
        for row in rows:
            tweet_id = str(row.get("id") or row.get("id_str") or "")
            text = (row.get("text") or row.get("full_text") or "").strip()
            if not tweet_id or not text:
                continue
            metrics_src = row.get("public_metrics") or row.get("metrics") or row
            metrics = {
                "likes": int(metrics_src.get("like_count") or metrics_src.get("likes") or 0),
                "retweets": int(metrics_src.get("retweet_count") or metrics_src.get("retweets") or 0),
                "replies": int(metrics_src.get("reply_count") or metrics_src.get("replies") or 0),
            }
            url = row.get("url") or f"https://x.com/{source.handle}/status/{tweet_id}"
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=tweet_id,
                    url=url,
                    title=text.splitlines()[0][:140],
                    author=row.get("author") or f"@{source.handle}",
                    published_at=parse_datetime(row.get("created_at")),
                    fetched_at=utcnow(),
                    content_text=text,
                    metrics=metrics,
                )
            )
            if newest_id is None or int(tweet_id) > int(newest_id):
                newest_id = tweet_id
        items.sort(key=lambda it: it.published_at.timestamp() if it.published_at else 0, reverse=True)
        return items[: source.max_items_per_run], newest_id


class RssHubXProvider(XProvider):
    """RSSHub 路线（本地试验用，需要自建实例与 X cookie，不建议作为生产主方案）。"""

    def fetch_account(
        self, source: "SourceConfig", since_id: str | None, ctx: "RunContext"
    ) -> tuple[list[RawItem], str | None]:
        base, key = _base_and_key()
        params: dict[str, Any] = {}
        if key:
            params["key"] = key
        url = f"{base}/twitter/user/{source.handle}"
        resp = request_with_retry(ctx, url, params=params, timeout=source.timeout_sec)
        if resp.status_code >= 400:
            raise RuntimeError(f"RSSHub HTTP {resp.status_code}")
        parsed = feedparser.parse(resp.content)
        items: list[RawItem] = []
        newest_id = since_id
        for entry in parsed.entries[: source.max_items_per_run]:
            link = entry.get("link") or ""
            tweet_id = link.rstrip("/").split("/")[-1] if link else str(entry.get("id") or "")
            if not tweet_id or (since_id and tweet_id == since_id):
                continue
            text = (entry.get("title") or entry.get("summary") or "").strip()
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=str(tweet_id),
                    url=link or f"https://x.com/{source.handle}/status/{tweet_id}",
                    title=text[:140],
                    author=f"@{source.handle}",
                    published_at=parse_datetime(entry.get("published") or entry.get("updated")),
                    fetched_at=utcnow(),
                    content_text=text,
                )
            )
        return items, newest_id
