from __future__ import annotations

import os

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.adapters.rss import _passes_filter
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow


class GithubReleasesAdapter(BaseAdapter):
    """GitHub 最新正式 Release（/repos/{owner}/{repo}/releases/latest）。

    适用于 Releases Atom feed 被每日构建/预发布版本淹没的仓库（如 llama.cpp 的 b####、
    PyTorch 的 trunk 构建）：GitHub latest 接口只返回最新非 prerelease、非 draft 版本。
    每个仓库每轮最多返回 1 条，按 tag 去重。
    """

    type_name = "github_releases"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        url = source.url or ""
        if not url:
            return FetchResult(state=state, errors=["缺少 url（GitHub release latest API 地址）"])
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            resp = request_with_retry(ctx, url, headers=headers, timeout=source.timeout_sec, retries=1)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"请求失败: {type(exc).__name__}: {exc}"])
        if resp.status_code == 404:
            return FetchResult(state=state)
        if resp.status_code >= 400:
            return FetchResult(state=state, errors=[f"HTTP {resp.status_code}"])
        try:
            data = resp.json()
        except ValueError:
            return FetchResult(state=state, errors=["返回非 JSON"])

        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            return FetchResult(state=state)

        seen_ids: list[str] = list(state.extra.get("seen_ids") or [])
        if tag in seen_ids or tag == state.last_external_id:
            return FetchResult(state=state)

        title = str(data.get("name") or tag).strip() or tag
        body = str(data.get("body") or "").strip()
        link = str(data.get("html_url") or url)
        new_state = state.model_copy(deep=True)
        new_state.last_external_id = tag
        new_state.extra["seen_ids"] = (seen_ids + [tag])[-100:]

        if not _passes_filter(source, title, body, link):
            return FetchResult(state=new_state)

        published = parse_datetime(data.get("published_at"))
        author = data.get("author") or {}
        item = RawItem(
            source_id=source.id,
            source_type=source.type,
            external_id=tag,
            url=link,
            title=title,
            author=author.get("login") if isinstance(author, dict) else None,
            published_at=published,
            fetched_at=utcnow(),
            content_text=body or title,
        )
        if published and (new_state.last_published_at is None or published > new_state.last_published_at):
            new_state.last_published_at = published
        return FetchResult(items=[item], state=new_state)
