from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import urljoin

import feedparser

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.clean import html_to_text
from pipeline.config import SourceConfig
from pipeline.images import extract_image_candidates_from_entry, filter_images_by_regex, filter_relevant_images
from pipeline.models import FetchResult, RawItem, SourceState, utcnow


def _regex_hit(patterns, text: str) -> bool:
    if not patterns:
        return False
    if isinstance(patterns, str):
        patterns = [patterns]
    for pat in patterns:
        try:
            if re.search(str(pat), text or "", re.I):
                return True
        except re.error:
            continue
    return False


def _passes_filter(source: SourceConfig, title: str, raw_content: str, link: str = "") -> bool:
    """可选的 entry 级过滤（source.filter）：min_content_chars / include|exclude_title_regex /
    include|exclude_content_regex / include|exclude_link_regex。"""
    flt = source.filter or {}
    if not flt:
        return True
    text = html_to_text(raw_content) if raw_content else ""
    min_chars = flt.get("min_content_chars")
    if min_chars is not None:
        try:
            if len(text.strip()) < int(min_chars):
                return False
        except (TypeError, ValueError):
            pass
    include_title = flt.get("include_title_regex")
    if include_title and not _regex_hit(include_title, title):
        return False
    exclude_title = flt.get("exclude_title_regex")
    if exclude_title and _regex_hit(exclude_title, title):
        return False
    exclude_content = flt.get("exclude_content_regex")
    if exclude_content and _regex_hit(exclude_content, text):
        return False
    include_content = flt.get("include_content_regex")
    if include_content and not _regex_hit(include_content, text):
        return False
    exclude_link = flt.get("exclude_link_regex")
    if exclude_link and _regex_hit(exclude_link, link):
        return False
    include_link = flt.get("include_link_regex")
    if include_link and not _regex_hit(include_link, link):
        return False
    return True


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
        seen_ids: list[str] = list(state.extra.get("seen_ids") or [])
        seen_set = set(seen_ids)
        for entry in parsed.entries:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            if not link or not title:
                continue
            if source.url and not link.startswith(("http://", "https://")):
                link = urljoin(source.url, link)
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
            if not _passes_filter(source, title, raw_content, link):
                continue
            external_id = str(entry.get("id") or link)
            # 部分 feed 不返回 ETag/304；只靠发布时间窗口会把最新一条重复抓取，按 entry ID 记忆已抓条目
            if external_id in seen_set:
                continue
            images: list[str] = []
            if (source.options or {}).get("extract_images", True):
                flt = source.filter or {}
                opts = source.options or {}
                candidates = extract_image_candidates_from_entry(entry, base_url=link)
                selected = filter_relevant_images(
                    candidates,
                    item_text=f"{title}\n{html_to_text(raw_content)[:1200]}",
                    policy=str(opts.get("image_policy") or "ai"),
                )
                images = filter_images_by_regex(
                    selected,
                    include_regex=flt.get("include_image_regex"),
                    exclude_regex=flt.get("exclude_image_regex"),
                )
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
                    images=images,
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
            new_state.extra["seen_ids"] = (seen_ids + [it.external_id for it in reversed(items)])[-300:]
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
