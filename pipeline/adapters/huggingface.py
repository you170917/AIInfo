from __future__ import annotations

import os

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow

DEFAULT_BASE = "https://huggingface.co"


class HuggingfaceAdapter(BaseAdapter):
    type_name = "huggingface"

    def _base(self, source: SourceConfig) -> str:
        opts = source.options or {}
        return str(opts.get("base_url") or os.environ.get("HF_ENDPOINT") or DEFAULT_BASE).rstrip("/")

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        opts = source.options or {}
        endpoint = opts.get("endpoint", "models")
        limit = int(opts.get("limit", 20))
        errors: list[str] = []
        base = self._base(source)
        first_run = state.last_published_at is None
        seen_ids: list[str] = list(state.extra.get("seen_ids") or [])
        seen_set = set(seen_ids)
        items: list[RawItem] = []

        try:
            if endpoint == "daily_papers":
                resp = request_with_retry(
                    ctx, f"{base}/api/daily_papers", params={"limit": limit}, timeout=source.timeout_sec
                )
                if resp.status_code >= 400:
                    return FetchResult(state=state, errors=[f"HTTP {resp.status_code}"])
                for row in resp.json():
                    paper = row.get("paper") or {}
                    pid = str(paper.get("id") or "")
                    title = (paper.get("title") or "").strip()
                    if not pid or not title or pid in seen_set:
                        continue
                    authors = [a.get("name", "") for a in (paper.get("authors") or []) if isinstance(a, dict)]
                    summary = paper.get("summary") or row.get("summary") or ""
                    content = f"{title}\nAuthors: {', '.join(authors[:6])}\nAbstract: {summary}"
                    items.append(
                        RawItem(
                            source_id=source.id,
                            source_type=source.type,
                            external_id=pid,
                            url=f"https://huggingface.co/papers/{pid}",
                            title=title,
                            author=", ".join(authors[:3]) or None,
                            published_at=parse_datetime(paper.get("publishedAt") or row.get("publishedAt")),
                            fetched_at=utcnow(),
                            content_text=content,
                            metrics={"upvotes": int(paper.get("upvotes") or row.get("upvotes") or 0)},
                            is_backfill=first_run,
                        )
                    )
                    seen_ids.append(pid)
                    seen_set.add(pid)
            else:
                resp = request_with_retry(
                    ctx,
                    f"{base}/api/models",
                    params={"sort": "trendingScore", "direction": -1, "limit": limit},
                    timeout=source.timeout_sec,
                )
                if resp.status_code >= 400:
                    return FetchResult(state=state, errors=[f"HTTP {resp.status_code}"])
                min_trending = int(opts.get("min_trending_score", 10))
                min_likes = int(opts.get("min_likes", 50))
                exclude_keywords = [str(k).lower() for k in (opts.get("exclude_keywords") or [])]
                rows = resp.json() if isinstance(resp.json(), list) else []
                for row in rows:
                    mid = str(row.get("id") or "")
                    if not mid or mid in seen_set:
                        continue
                    if exclude_keywords and any(k in mid.lower() for k in exclude_keywords):
                        continue
                    trending = float(row.get("trendingScore") or 0)
                    likes = int(row.get("likes") or 0)
                    if trending < min_trending and likes < min_likes:
                        continue
                    downloads = int(row.get("downloads") or 0)
                    tags = [t for t in (row.get("tags") or []) if isinstance(t, str) and ":" not in t][:10]
                    pipeline_tag = row.get("pipeline_tag") or ""
                    content = (
                        f"Model: {mid}. Task: {pipeline_tag or 'unknown'}. "
                        f"Likes: {likes}, downloads: {downloads}, trending score: {int(trending)}. "
                        f"Tags: {', '.join(tags[:8])}."
                    )
                    items.append(
                        RawItem(
                            source_id=source.id,
                            source_type=source.type,
                            external_id=mid,
                            url=f"https://huggingface.co/{mid}",
                            title=mid,
                            author=mid.split("/")[0] if "/" in mid else None,
                            published_at=None,
                            fetched_at=utcnow(),
                            content_text=content,
                            metrics={"likes": likes, "downloads": downloads, "trending_score": trending},
                            tags_hint=tags,
                            is_backfill=first_run,
                        )
                    )
                    seen_ids.append(mid)
                    seen_set.add(mid)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"HF 请求失败: {type(exc).__name__}: {exc}"])

        items = items[: source.max_items_per_run]
        new_state = state.model_copy(deep=True)
        new_state.extra["seen_ids"] = seen_ids[-2000:]
        if items:
            new_state.last_external_id = items[0].external_id
            new_state.last_published_at = utcnow()
        return FetchResult(items=items, state=new_state, errors=errors)
