from __future__ import annotations

import json
import re
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.clean import canonicalize_url
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState, utcnow

# 降级前的新闻对象：{slug:"step-5",date:"2026-12-01",dateLabel:"...",title:"...",...,blocks:[...],excerpt:"..."}
_ITEM_RE = re.compile(
    r'\{slug:"([^"]+)",date:"(\d{4}-\d{2}-\d{2})",dateLabel:"[^"]*",title:"((?:[^"\\]|\\.)*)"'
)
_MD_RE = re.compile(r'md:"((?:[^"\\]|\\.)*)"')
_ITEMS_RE = re.compile(r'items:\[((?:[^\[\]]|"(?:[^"\\]|\\.)*")*)\]')
_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_EXCERPT_RE = re.compile(r'excerpt:"((?:[^"\\]|\\.)*)"')


def _js_str(raw: str) -> str:
    try:
        return json.loads('"' + raw + '"')
    except ValueError:
        return raw.replace('\\"', '"').replace("\\n", "\n")


def parse_stepfun_news(js_text: str, limit: int = 20) -> list[dict]:
    """从 StepFun 打包的 JS 中抽取新闻列表（官网为 SPA，新闻数据内联在 bundle 中）。"""
    matches = list(_ITEM_RE.finditer(js_text))
    results: list[dict] = []
    for idx, m in enumerate(matches):
        if len(results) >= limit:
            break
        slug, date_str, title_raw = m.group(1), m.group(2), m.group(3)
        end = matches[idx + 1].start() if idx + 1 < len(matches) else min(len(js_text), m.end() + 60000)
        segment = js_text[m.end() : end]
        parts: list[str] = []
        for md in _MD_RE.findall(segment):
            val = _js_str(md).strip()
            if val:
                parts.append(val)
        for block in _ITEMS_RE.findall(segment):
            for item in _STR_RE.findall(block):
                val = _js_str(item).strip()
                if val:
                    parts.append(val)
        excerpt_match = _EXCERPT_RE.search(segment)
        content = "\n".join(dict.fromkeys(parts))
        if excerpt_match:
            excerpt = _js_str(excerpt_match.group(1)).strip()
            if excerpt and excerpt not in content:
                content = f"{excerpt}\n{content}".strip()
        results.append(
            {
                "slug": slug,
                "date": date_str,
                "title": _js_str(title_raw).strip(),
                "content": content,
            }
        )
    return results


class StepfunAdapter(BaseAdapter):
    """阶跃星辰官网新闻（React SPA，新闻数据位于首页引用的 index-*.js bundle 中）。"""

    type_name = "stepfun"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        errors: list[str] = []
        if not source.url:
            return FetchResult(state=state, errors=["缺少 url"])
        try:
            page = request_with_retry(ctx, source.url, timeout=source.timeout_sec, allow_browser=True)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"列表页请求失败: {type(exc).__name__}: {exc}"])
        if page.status_code >= 400:
            return FetchResult(state=state, errors=[f"列表页 HTTP {page.status_code}"])
        tree = LexborHTMLParser(page.text)
        bundle_url = ""
        for script in tree.css("script[src]"):
            src = script.attributes.get("src") or ""
            if "/assets/index-" in src and src.endswith(".js"):
                bundle_url = urljoin(source.url, src)
                break
        if not bundle_url:
            return FetchResult(state=state, errors=["未找到前端 bundle（index-*.js）"])
        try:
            bundle = request_with_retry(ctx, bundle_url, timeout=source.timeout_sec)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"bundle 请求失败: {type(exc).__name__}: {exc}"])
        if bundle.status_code >= 400:
            return FetchResult(state=state, errors=[f"bundle HTTP {bundle.status_code}"])

        seen_urls: list[str] = list(state.extra.get("seen_urls") or [])
        seen_set = set(seen_urls)
        base_origin = "/".join(source.url.split("/")[:3])
        items: list[RawItem] = []
        first_run = state.last_published_at is None
        for entry in parse_stepfun_news(bundle.text, limit=max(50, source.max_items_per_run * 4)):
            url = canonicalize_url(f"{base_origin}/news/{entry['slug']}")
            if url in seen_set:
                continue
            seen_urls.append(url)
            seen_set.add(url)
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=url,
                    url=url,
                    title=entry["title"],
                    author=source.name,
                    published_at=parse_datetime(entry["date"]),
                    fetched_at=utcnow(),
                    content_text=entry["content"] or entry["title"],
                    is_backfill=first_run,
                )
            )
            if len(items) >= source.max_items_per_run:
                break

        new_state = state.model_copy(deep=True)
        new_state.extra["seen_urls"] = seen_urls[-500:]
        if items:
            new_state.last_external_id = items[0].external_id
            published = [it.published_at for it in items if it.published_at]
            if published:
                newest = max(published)
                if new_state.last_published_at is None or newest > new_state.last_published_at:
                    new_state.last_published_at = newest
        return FetchResult(items=items, state=new_state, errors=errors)
