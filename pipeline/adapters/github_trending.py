from __future__ import annotations

import os
import re
from datetime import timedelta

from selectolax.lexbor import LexborHTMLParser

from pipeline.adapters.base import (
    BaseAdapter,
    RunContext,
    build_keyword_matcher,
    parse_datetime,
    request_with_retry,
)
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow

NUM_RE = re.compile(r"([\d,]+)\s+stars?\s+(today|this week|this month)", re.IGNORECASE)
SEARCH_API = "https://api.github.com/search/repositories"


class GithubTrendingAdapter(BaseAdapter):
    type_name = "github_trending"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        opts = source.options or {}
        errors: list[str] = []
        items: list[RawItem] = []
        matcher = build_keyword_matcher(opts.get("ai_keywords") or [])
        first_run = state.last_published_at is None

        try:
            items = self._fetch_trending(source, state, ctx, matcher, first_run)
        except Exception as exc:
            errors.append(f"trending 页面失败，尝试 Search API 兜底: {type(exc).__name__}")
        if not items and source.url:
            # 页面失败或解析不到时走 GitHub Search API 兜底
            try:
                items = self._fetch_search_fallback(source, state, ctx, first_run)
            except Exception as exc:
                errors.append(f"Search API 兜底失败: {type(exc).__name__}: {exc}")

        items = items[: source.max_items_per_run]
        new_state = state.model_copy(deep=True)
        seen_repos: dict[str, str] = dict(state.extra.get("seen_repos") or {})
        now = utcnow()
        for it in items:
            seen_repos[it.external_id] = now.isoformat()
        # 只保留 7 天内的记录
        cutoff = now - timedelta(days=7)
        new_state.extra["seen_repos"] = {
            k: v for k, v in seen_repos.items() if parse_datetime(v) and parse_datetime(v) >= cutoff
        }
        if items:
            new_state.last_external_id = items[0].external_id
            new_state.last_published_at = now
        return FetchResult(items=items, state=new_state, errors=errors)

    def _fetch_trending(
        self,
        source: SourceConfig,
        state: SourceState,
        ctx: RunContext,
        matcher,
        first_run: bool,
    ) -> list[RawItem]:
        resp = request_with_retry(ctx, source.url or "https://github.com/trending?since=daily", timeout=source.timeout_sec, allow_browser=True)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        tree = LexborHTMLParser(resp.text)
        articles = tree.css("article.Box-row")
        if not articles:
            raise RuntimeError("未解析到 article.Box-row")

        seen_repos: dict[str, str] = dict(state.extra.get("seen_repos") or {})
        now = utcnow()
        items: list[RawItem] = []
        for art in articles:
            link = art.css_first("h2 a")
            if not link:
                continue
            href = (link.attributes.get("href") or "").strip().strip("/")
            if "/" not in href:
                continue
            full_name = href
            desc_node = art.css_first("p")
            desc = desc_node.text(strip=True) if desc_node else ""
            lang_node = art.css_first('span[itemprop="programmingLanguage"]')
            language = lang_node.text(strip=True) if lang_node else ""
            stars_node = art.css_first('a[href$="/stargazers"]')
            stars_total = _to_int(stars_node.text(strip=True) if stars_node else "")
            today_node = art.css_first('span[class*="float-sm-right"]')
            stars_today = 0
            if today_node:
                m = NUM_RE.search(today_node.text(strip=True))
                if m:
                    stars_today = _to_int(m.group(1))

            if full_name in seen_repos:
                last = parse_datetime(seen_repos[full_name])
                if last and (now - last) < timedelta(hours=24):
                    continue
            if not matcher(f"{full_name} {desc}"):
                continue

            content = (
                f"{full_name}: {desc}. Language: {language or 'unknown'}. "
                f"Total stars: {stars_total}. {stars_today} stars today."
            )
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=full_name,
                    url=f"https://github.com/{full_name}",
                    title=full_name,
                    author=full_name.split("/")[0],
                    published_at=now,
                    fetched_at=now,
                    content_text=content,
                    metrics={"stars_total": stars_total, "stars_today": stars_today},
                    tags_hint=[language] if language else [],
                    is_backfill=first_run,
                    time_estimated=True,
                )
            )
        return items

    def _fetch_search_fallback(
        self, source: SourceConfig, state: SourceState, ctx: RunContext, first_run: bool
    ) -> list[RawItem]:
        opts = source.options or {}
        days = int(opts.get("fallback_days", 7))
        min_stars = int(opts.get("fallback_min_stars", 200))
        keywords = opts.get("fallback_keywords") or ["llm", "ai agent", "machine learning"]
        since = (ctx.now - timedelta(days=days)).strftime("%Y-%m-%d")
        headers = {"Accept": "application/vnd.github+json"}
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        seen_repos: dict[str, str] = dict(state.extra.get("seen_repos") or {})
        now = utcnow()
        found: dict[str, dict] = {}
        for kw in keywords:
            resp = request_with_retry(
                ctx,
                SEARCH_API,
                params={"q": f"{kw} stars:>{min_stars} created:>{since}", "sort": "stars", "order": "desc", "per_page": 10},
                headers=headers,
                timeout=source.timeout_sec,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Search API HTTP {resp.status_code}")
            for repo in resp.json().get("items", []):
                found[repo["full_name"]] = repo

        items: list[RawItem] = []
        for full_name, repo in sorted(found.items(), key=lambda kv: kv[1].get("stargazers_count", 0), reverse=True):
            if full_name in seen_repos:
                continue
            desc = repo.get("description") or ""
            language = repo.get("language") or ""
            stars_total = int(repo.get("stargazers_count") or 0)
            content = (
                f"{full_name}: {desc}. Language: {language or 'unknown'}. "
                f"Total stars: {stars_total}. Created at {repo.get('created_at', '')[:10]}."
            )
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=full_name,
                    url=repo.get("html_url") or f"https://github.com/{full_name}",
                    title=full_name,
                    author=full_name.split("/")[0],
                    published_at=parse_datetime(repo.get("created_at")),
                    fetched_at=now,
                    content_text=content,
                    metrics={"stars_total": stars_total, "topics": repo.get("topics") or []},
                    is_backfill=first_run,
                )
            )
        return items


def _to_int(text: str) -> int:
    m = re.search(r"[\d,]+", text or "")
    return int(m.group(0).replace(",", "")) if m else 0
