from __future__ import annotations

from datetime import timedelta

import feedparser

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow


class RssAdapter(BaseAdapter):
    type_name = "rss"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        errors: list[str] = []
        headers = {}
        if state.etag:
            headers["If-None-Match"] = state.etag
        if state.last_modified:
            headers["If-Modified-Since"] = state.last_modified
        try:
            resp = request_with_retry(ctx, source.url or "", headers=headers, timeout=source.timeout_sec)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"请求失败: {type(exc).__name__}: {exc}"])
        if resp.status_code == 304:
            return FetchResult(state=state)
        if resp.status_code >= 400:
            return FetchResult(state=state, errors=[f"HTTP {resp.status_code}"])

        parsed = feedparser.parse(resp.content)
        if parsed.bozo and not parsed.entries:
            return FetchResult(state=state, errors=[f"RSS 解析失败: {parsed.bozo_exception}"])

        feed_title = (parsed.feed.get("title") or "").strip() or None
        first_run = state.last_published_at is None
        cutoff = (state.last_published_at - timedelta(minutes=10)) if state.last_published_at else None

        items: list[RawItem] = []
        for entry in parsed.entries:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            if not link or not title:
                continue
            published = parse_datetime(
                entry.get("published")
                or entry.get("updated")
                or entry.get("published_parsed")
                or entry.get("updated_parsed")
            )
            if cutoff and published and published < cutoff:
                continue
            if entry.get("content"):
                raw_content = entry["content"][0].get("value", "")
            else:
                raw_content = entry.get("summary", "") or entry.get("description", "")
            external_id = str(entry.get("id") or link)
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=external_id,
                    url=link,
                    title=title,
                    author=entry.get("author") or feed_title,
                    published_at=published,
                    fetched_at=utcnow(),
                    content_text=raw_content,
                    is_backfill=first_run,
                    extra={"feed_title": feed_title},
                )
            )

        # 新到旧排序，限制单轮条数
        items.sort(key=lambda it: it.published_at.timestamp() if it.published_at else 0, reverse=True)
        items = items[: source.max_items_per_run]

        new_state = state.model_copy(deep=True)
        new_state.etag = resp.headers.get("etag") or state.etag
        new_state.last_modified = resp.headers.get("last-modified") or state.last_modified
        if items:
            newest = items[0]
            new_state.last_external_id = newest.external_id
            published_times = [it.published_at for it in items if it.published_at]
            if published_times:
                newest_dt = max(published_times)
                if new_state.last_published_at is None or newest_dt > new_state.last_published_at:
                    new_state.last_published_at = newest_dt
        if not errors:
            errors = []
        return FetchResult(items=items, state=new_state, errors=errors)
