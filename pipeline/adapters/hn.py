from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pipeline.adapters.base import (
    BaseAdapter,
    RunContext,
    build_keyword_matcher,
    parse_datetime,
    request_with_retry,
)
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow

DEFAULT_ALGOLIA = "https://hn.algolia.com/api/v1"


class HnAdapter(BaseAdapter):
    type_name = "hn"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        opts = source.options or {}
        mode = opts.get("mode", "front_page")
        errors: list[str] = []
        try:
            if mode == "ai_search":
                hits, errors = self._search_hits(source, state, ctx, errors)
            else:
                hits, errors = self._front_page_hits(source, ctx, errors)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"HN 请求失败: {type(exc).__name__}: {exc}"])

        keywords = opts.get("ai_keywords") or []
        matcher = build_keyword_matcher(keywords)
        require_ai = opts.get("require_ai_keywords", mode == "ai_search")
        min_points = int(opts.get("min_points", 0))
        seen_ids: list[str] = list(state.extra.get("seen_ids") or [])
        seen_set = set(seen_ids)
        first_run = state.last_published_at is None

        items: list[RawItem] = []
        max_created = int(state.extra.get("last_created_at_i") or 0)
        for hit in hits:
            object_id = str(hit.get("objectID") or hit.get("story_id") or "")
            title = (hit.get("title") or "").strip()
            if not object_id or not title or object_id in seen_set:
                continue
            points = int(hit.get("points") or 0)
            if points < min_points:
                continue
            if require_ai and not matcher(title):
                continue
            created_ts = int(hit.get("created_at_i") or 0)
            hn_url = f"https://news.ycombinator.com/item?id={object_id}"
            target_url = (hit.get("url") or "").strip() or hn_url
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=object_id,
                    url=target_url,
                    title=title,
                    author=hit.get("author"),
                    published_at=parse_datetime(created_ts) if created_ts else None,
                    fetched_at=utcnow(),
                    content_text=title,
                    metrics={"points": points, "comments": int(hit.get("num_comments") or 0)},
                    is_backfill=first_run,
                    extra={"hn_url": hn_url, "hn_id": object_id},
                )
            )
            seen_ids.append(object_id)
            seen_set.add(object_id)
            max_created = max(max_created, created_ts)
            if len(items) >= source.max_items_per_run:
                break

        new_state = state.model_copy(deep=True)
        new_state.extra["seen_ids"] = seen_ids[-1000:]
        if max_created:
            new_state.extra["last_created_at_i"] = max_created
        published = [it.published_at for it in items if it.published_at]
        if published:
            newest = max(published)
            if new_state.last_published_at is None or newest > new_state.last_published_at:
                new_state.last_published_at = newest
        if items:
            new_state.last_external_id = items[0].external_id
        return FetchResult(items=items, state=new_state, errors=errors)

    def _front_page_hits(
        self, source: SourceConfig, ctx: RunContext, errors: list[str]
    ) -> tuple[list[dict], list[str]]:
        base = (source.options or {}).get("api_base", DEFAULT_ALGOLIA).rstrip("/")
        resp = request_with_retry(
            ctx,
            f"{base}/search",
            params={"tags": "front_page", "hitsPerPage": 100},
            timeout=source.timeout_sec,
        )
        if resp.status_code >= 400:
            errors.append(f"Algolia HTTP {resp.status_code}")
            return [], errors
        return resp.json().get("hits", []), errors

    def _search_hits(
        self, source: SourceConfig, state: SourceState, ctx: RunContext, errors: list[str]
    ) -> tuple[list[dict], list[str]]:
        opts = source.options or {}
        base = str(opts.get("api_base", DEFAULT_ALGOLIA)).rstrip("/")
        now_ts = int(ctx.now.timestamp())
        last_ts = int(state.extra.get("last_created_at_i") or 0)
        if last_ts:
            since_ts = max(0, last_ts - 300)
        else:
            since_ts = now_ts - int(opts.get("lookback_hours_first_run", 12)) * 3600
        min_points = int(opts.get("min_points", 10))
        numeric = f"created_at_i>{since_ts},points>={min_points}"

        all_hits: dict[str, dict] = {}
        for kw in opts.get("ai_keywords") or []:
            resp = request_with_retry(
                ctx,
                f"{base}/search_by_date",
                params={"query": kw, "tags": "story", "numericFilters": numeric, "hitsPerPage": 30},
                timeout=source.timeout_sec,
            )
            if resp.status_code >= 400:
                errors.append(f"Algolia HTTP {resp.status_code} (query={kw})")
                continue
            for hit in resp.json().get("hits", []):
                oid = str(hit.get("objectID") or "")
                if oid:
                    all_hits[oid] = hit
        hits = sorted(all_hits.values(), key=lambda h: int(h.get("points") or 0), reverse=True)
        return hits, errors
