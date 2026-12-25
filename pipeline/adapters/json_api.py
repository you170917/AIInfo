from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.clean import html_to_text
from pipeline.config import SourceConfig
from pipeline.images import (
    extract_image_candidates_from_html,
    filter_images_by_regex,
    filter_relevant_images,
    normalize_image_url,
)
from pipeline.models import FetchResult, RawItem, SourceState, utcnow


def _get_path(obj: Any, path: str) -> Any:
    """按 a.b.0.c 形式从 JSON 中取值，取不到返回 None。"""
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def _first_value(obj: Any, paths: Any) -> Any:
    if isinstance(paths, str):
        paths = [paths]
    for p in paths or []:
        val = _get_path(obj, p)
        if val not in (None, "", [], {}):
            return val
    return None


def _to_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return html_to_text(val).strip() if "<" in val and ">" in val else val.strip()
    if isinstance(val, (int, float)):
        return str(val)
    return str(val).strip()


def _parse_ts(val: Any):
    """解析时间：支持 unix 秒/毫秒、YYYYMMDD、ISO 字符串等。"""
    if val in (None, ""):
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        ts = float(val)
        if ts > 1e11:  # 毫秒时间戳
            ts /= 1000.0
        return parse_datetime(ts)
    if isinstance(val, str):
        s = val.strip()
        m = re.fullmatch(r"(20\d{2})(\d{2})(\d{2})", s)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            except ValueError:
                return None
        if s.isdigit():
            return _parse_ts(int(s))
    return parse_datetime(val)


def _subst_params(params: Any, now: datetime | None = None) -> Any:
    """参数值中的 {today_seoul} / {today} 替换为 YYYYMMDD 日期。"""
    now = now or datetime.now(timezone.utc)
    seoul = (now.astimezone(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    utc_day = now.astimezone(timezone.utc).strftime("%Y%m%d")
    if isinstance(params, dict):
        return {k: _subst_params(v, now) for k, v in params.items()}
    if isinstance(params, list):
        return [_subst_params(v, now) for v in params]
    if isinstance(params, str):
        return params.replace("{today_seoul}", seoul).replace("{today}", utc_day)
    return params


class JsonApiAdapter(BaseAdapter):
    """通用 JSON API 适配器（options 配置）：
    - method: GET / POST（POST 时 body 作为 JSON 请求体）
    - params: GET 查询参数；body: POST JSON 请求体
    - items_path: 列表字段路径，如 data.list / sub_article_list
    - title_path / content_path(s) / date_path / author_path: 字段路径（a.b.c），可为字符串或候选列表
    - url_template: 详情页 URL 模板，占位符来自字段路径，如 https://example.com/blog/{customUrl}
    """

    type_name = "json_api"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        opts = source.options or {}
        errors: list[str] = []
        if not source.url:
            return FetchResult(state=state, errors=["缺少 url"])
        method = str(opts.get("method") or "GET").upper()
        params = _subst_params(opts.get("params"), ctx.now) if method == "GET" else None
        body = opts.get("body") if method != "GET" else None
        try:
            resp = request_with_retry(
                ctx,
                source.url,
                params=params,
                headers=opts.get("headers") or None,
                timeout=source.timeout_sec,
                method=method,
                json_body=body if isinstance(body, dict) else ({} if method != "GET" else None),
            )
        except Exception as exc:
            return FetchResult(state=state, errors=[f"请求失败: {type(exc).__name__}: {exc}"])
        if resp.status_code >= 400:
            return FetchResult(state=state, errors=[f"HTTP {resp.status_code}"])
        try:
            data = resp.json()
        except ValueError as exc:
            return FetchResult(state=state, errors=[f"JSON 解析失败: {exc}"])

        items_path = str(opts.get("items_path") or "")
        raw_items = _get_path(data, items_path) if items_path else data
        if not isinstance(raw_items, list):
            return FetchResult(state=state, errors=[f"items_path={items_path!r} 未返回列表"])

        title_paths = opts.get("title_path") or opts.get("title_paths")
        content_paths = opts.get("content_path") or opts.get("content_paths")
        date_paths = opts.get("date_path") or opts.get("date_paths")
        author_paths = opts.get("author_path")
        url_tpl = str(opts.get("url_template") or "")
        id_path = str(opts.get("id_path") or "")
        image_paths = opts.get("image_path") or opts.get("image_paths")

        first_run = state.last_published_at is None
        cutoff = (state.last_published_at - timedelta(minutes=10)) if state.last_published_at else None
        seen_ids: list[str] = list(state.extra.get("seen_ids") or [])
        seen_set = set(seen_ids)
        items: list[RawItem] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            title = _to_text(_first_value(raw, title_paths))
            if not title:
                continue
            content_val = _first_value(raw, content_paths)
            if isinstance(content_val, list):
                content = "\n".join(_to_text(v) for v in content_val if _to_text(v))
            else:
                content = _to_text(content_val)
            published = _parse_ts(_first_value(raw, date_paths))
            if cutoff and published and published < cutoff:
                continue
            url = source.url
            if url_tpl:
                def _rep(match):
                    key = match.group(1)
                    val = _first_value(raw, key)
                    return quote(_to_text(val), safe="") if val not in (None, "") else ""

                url = re.sub(r"\{([^{}]+)\}", _rep, url_tpl)
            external_id = _to_text(_first_value(raw, id_path)) if id_path else url
            if not url:
                url = f"{source.url}#{external_id or len(items)}"
            if (external_id or url) in seen_set or url in seen_set:
                continue
            if any(it.url == url for it in items):
                continue
            images: list[str] = []
            image_candidates: list[tuple[str, str]] = []
            if image_paths:
                paths = [image_paths] if isinstance(image_paths, str) else list(image_paths)
                direct: list[str] = []
                for p in paths:
                    val = _first_value(raw, p)
                    if isinstance(val, list):
                        direct.extend(str(v) for v in val if isinstance(v, (str, int, float)))
                    elif isinstance(val, str) and val.strip():
                        direct.append(val)
                for u in direct:
                    image_candidates.append((normalize_image_url(u, base_url=url), title))
            html_values = content_val if isinstance(content_val, list) else [content_val]
            for hv in html_values:
                if isinstance(hv, str) and "<img" in hv.lower():
                    image_candidates.extend(
                        extract_image_candidates_from_html(hv, base_url=url, include_meta=False)
                    )
            flt = source.filter or {}
            opts = source.options or {}
            if (opts.get("extract_images", True)):
                images = filter_relevant_images(
                    image_candidates,
                    item_text=f"{title}\n{content[:1200]}",
                    policy=str(opts.get("image_policy") or "ai"),
                )
            images = filter_images_by_regex(
                images,
                include_regex=flt.get("include_image_regex"),
                exclude_regex=flt.get("exclude_image_regex"),
            )
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=external_id or url,
                    url=url,
                    title=title,
                    author=_to_text(_first_value(raw, author_paths)) or source.name,
                    published_at=published,
                    fetched_at=utcnow(),
                    content_text=content or title,
                    images=images,
                    is_backfill=first_run,
                )
            )

        items.sort(key=lambda it: it.published_at.timestamp() if it.published_at else 0, reverse=True)
        items = items[: source.max_items_per_run]

        new_state = state.model_copy(deep=True)
        if items:
            new_state.extra["seen_ids"] = (seen_ids + [it.external_id for it in items])[-500:]
            new_state.last_external_id = items[0].external_id
            published_times = [it.published_at for it in items if it.published_at]
            if published_times:
                newest = max(published_times)
                if new_state.last_published_at is None or newest > new_state.last_published_at:
                    new_state.last_published_at = newest
        return FetchResult(items=items, state=new_state, errors=errors)
