from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from pipeline.adapters.base import BaseAdapter, RunContext, parse_datetime, request_with_retry
from pipeline.clean import canonicalize_url, sha1
from pipeline.config import HtmlParserConfig, SourceConfig
from pipeline.images import (
    extract_image_candidates_from_html,
    filter_images_by_regex,
    filter_relevant_images,
)
from pipeline.models import FetchResult, RawItem, SourceState, utcnow


def _node_html(node) -> str:
    try:
        return node.html or ""
    except Exception:
        return ""


def _jsonld_date(tree: LexborHTMLParser):
    """从 JSON-LD（application/ld+json）中提取 datePublished 等发布时间。"""
    for node in tree.css('script[type="application/ld+json"]'):
        text = (node.text() or "").strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            obj = stack.pop(0)
            if isinstance(obj, dict):
                for key in ("datePublished", "dateCreated", "uploadDate"):
                    if obj.get(key):
                        dt = parse_datetime(obj[key])
                        if dt:
                            return dt
                stack.extend(obj.values())
            elif isinstance(obj, list):
                stack.extend(obj)
    return None


class HtmlAdapter(BaseAdapter):
    """通用 HTML 列表页 → 详情页抽取适配器（详见详案 4.3）。

    通过 source.parser 配置 CSS 选择器：
      list_selector      列表页链接选择器；为空时按单页模式处理（整页作为 1 条，内容哈希判重）
      link_regex         对链接 path 的正则过滤
      base_url           urljoin 基准
      title_selector     详情页标题选择器（缺省用 og:title / h1 / <title>）
      date_selector      详情页日期选择器（缺省用 meta / <time>）
      content_selector   详情页正文选择器（缺省 article / main / body）
      max_detail_fetches 单轮最多抓取的新详情页数
    """

    type_name = "html"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        parser = source.parser or HtmlParserConfig()
        errors: list[str] = []
        if not source.url:
            return FetchResult(state=state, errors=["缺少 url"])
        base_url = parser.base_url or source.url

        try:
            resp = request_with_retry(ctx, source.url, timeout=source.timeout_sec, allow_browser=True)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"列表页请求失败: {type(exc).__name__}: {exc}"])
        if resp.status_code >= 400:
            return FetchResult(state=state, errors=[f"列表页 HTTP {resp.status_code}"])

        if parser.item_selector:
            return self._fetch_page_items(source, state, parser, resp.text, base_url, errors)
        if not parser.list_selector:
            return self._fetch_single_page(source, state, ctx, resp.text, base_url, errors)

        tree = LexborHTMLParser(resp.text)
        list_url = canonicalize_url(source.url)
        list_path = urlsplit(list_url).path
        list_netloc = urlsplit(list_url).netloc
        link_re = re.compile(parser.link_regex) if parser.link_regex else None

        seen_urls: list[str] = list(state.extra.get("seen_urls") or [])
        seen_set = set(seen_urls)
        candidates: list[str] = []
        for a in tree.css(parser.list_selector):
            href = (a.attributes.get("href") or "").strip()
            if not href or href.startswith(("#", "mailto:", "javascript:")):
                continue
            url = canonicalize_url(urljoin(base_url, href))
            parts = urlsplit(url)
            if parts.netloc != list_netloc:
                continue
            if parts.path.rstrip("/") == list_path.rstrip("/"):
                continue
            if link_re and not link_re.search(parts.path):
                continue
            if url in seen_set or url in candidates:
                continue
            candidates.append(url)

        limit = min(parser.max_detail_fetches, source.max_items_per_run)
        first_run = state.last_published_at is None
        items: list[RawItem] = []
        consecutive_failures = 0
        for url in candidates[:limit]:
            try:
                detail = request_with_retry(ctx, url, headers={"Referer": source.url or base_url}, timeout=source.timeout_sec, allow_browser=True)
            except Exception as exc:
                errors.append(f"详情页失败 {url}: {type(exc).__name__}")
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    errors.append("连续 2 个详情页失败，提前中止该源")
                    break
                continue
            if detail.status_code >= 400:
                errors.append(f"详情页 HTTP {detail.status_code} {url}")
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    break
                continue
            consecutive_failures = 0
            item = self._extract_detail(source, parser, url, detail.text, first_run)
            if item:
                items.append(item)
                seen_urls.append(url)
                seen_set.add(url)

        new_state = state.model_copy(deep=True)
        new_state.extra["seen_urls"] = seen_urls[-500:]
        if items:
            new_state.last_external_id = items[0].url
            published = [it.published_at for it in items if it.published_at]
            if published:
                newest = max(published)
                if new_state.last_published_at is None or newest > new_state.last_published_at:
                    new_state.last_published_at = newest
        return FetchResult(items=items, state=new_state, errors=errors)

    def _fetch_page_items(
        self,
        source: SourceConfig,
        state: SourceState,
        parser: HtmlParserConfig,
        html: str,
        base_url: str,
        errors: list[str],
    ) -> FetchResult:
        """单页多条目模式：列表页节点本身即包含标题/正文/日期/链接（更新日志、Blog 卡片列表等）。"""
        tree = LexborHTMLParser(html)
        strip_sel = "script, style, svg, template" if parser.keep_noscript else "script, style, noscript, svg, template"
        for tag in tree.css(strip_sel):
            tag.decompose()
        list_url = canonicalize_url(source.url or base_url)
        list_parts = urlsplit(list_url)
        seen_urls: list[str] = list(state.extra.get("seen_urls") or [])
        seen_set = set(seen_urls)
        limit = max(1, min(int(parser.max_detail_fetches or source.max_items_per_run), source.max_items_per_run))
        items: list[RawItem] = []

        for node in tree.css(parser.item_selector or ""):
            if len(items) >= limit:
                break
            title = ""
            if parser.item_title_selector:
                tn = node.css_first(parser.item_title_selector)
                if tn:
                    title = tn.text(strip=True)
            if not title:
                for sel in ("h1", "h2", "h3"):
                    tn = node.css_first(sel)
                    if tn:
                        title = tn.text(strip=True)
                        break
            if not title:
                title = node.attributes.get("id", "").strip()
            if not title:
                continue

            content_node = None
            if parser.item_section_mode:
                # 标题分节模式：标题 + 后续兄弟节点直至下一个同级标题
                if parser.item_title_selector:
                    tn = node.css_first(parser.item_title_selector)
                    if tn:
                        title = tn.text(strip=True)
                title = re.sub(r"^20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s+", "", title).strip() or title
                parts: list[str] = []
                sib = node.next
                while sib is not None and sib.tag != node.tag:
                    parts.append(sib.text(separator="\n", strip=True))
                    sib = sib.next
                content = "\n".join(p for p in parts if p)
            else:
                content_node = node.css_first(parser.item_content_selector) if parser.item_content_selector else None
                content = (
                    content_node.text(separator="\n", strip=True)
                    if content_node is not None
                    else node.text(separator="\n", strip=True)
                )

            image_source = content_node if content_node is not None else node
            image_candidates = extract_image_candidates_from_html(
                _node_html(image_source), base_url=source.url or base_url, include_meta=False
            )
            flt = source.filter or {}
            opts = source.options or {}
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

            # 日期：节点属性（datetime/data-date/id，如 2026-08-26）或节点文本中的 ISO 日期
            published_at = None
            for attr in ("datetime", "data-date", "id"):
                val = node.attributes.get(attr)
                if val:
                    published_at = parse_datetime(val.strip())
                    if published_at:
                        break
            if published_at is None:
                tn = node.css_first("time[datetime]")
                if tn and tn.attributes.get("datetime"):
                    published_at = parse_datetime(tn.attributes["datetime"])
            if published_at is None:
                head = node.text(strip=True)[:300]
                m = re.search(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", head)
                if m:
                    published_at = parse_datetime(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")

            url = ""
            if parser.item_link_selector:
                a = node.css_first(parser.item_link_selector)
                href = (a.attributes.get("href") or "").strip() if a else ""
                if href and not href.startswith(("#", "mailto:", "javascript:")):
                    candidate = canonicalize_url(urljoin(base_url, href))
                    parts = urlsplit(candidate)
                    if parts.netloc == list_parts.netloc and parts.path.rstrip("/") != list_parts.path.rstrip("/"):
                        url = candidate
            if not url:
                # 没有独立详情链接的更新条目：用页面 URL + 稳定 query 生成唯一 canonical URL
                ident = (node.attributes.get("id") or "").strip()
                slug = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", title.lower()).strip("-")[:40]
                token_parts = [ident] if re.match(r"^\d{4}-\d{2}-\d{2}$", ident) else []
                if published_at:
                    token_parts.append(published_at.date().isoformat())
                if slug:
                    token_parts.append(slug)
                token = "-".join(dict.fromkeys(token_parts)) or sha1(f"{title}|{content}")[:12]
                sep = "&" if "?" in (source.url or "") else "?"
                url = canonicalize_url(f"{source.url or base_url}{sep}update={token}")

            if not url or url in seen_set:
                continue
            seen_urls.append(url)
            seen_set.add(url)
            items.append(
                RawItem(
                    source_id=source.id,
                    source_type=source.type,
                    external_id=url,
                    url=url,
                    title=title,
                    author=source.name,
                    published_at=published_at,
                    fetched_at=utcnow(),
                    content_text=content or title,
                    images=images,
                )
            )

        new_state = state.model_copy(deep=True)
        new_state.extra["seen_urls"] = seen_urls[-1000:]
        if items:
            new_state.last_external_id = items[0].external_id
            published = [it.published_at for it in items if it.published_at]
            if published:
                newest = max(published)
                if new_state.last_published_at is None or newest > new_state.last_published_at:
                    new_state.last_published_at = newest
        return FetchResult(items=items, state=new_state, errors=errors)

    def _fetch_single_page(
        self,
        source: SourceConfig,
        state: SourceState,
        ctx: RunContext,
        html: str,
        base_url: str,
        errors: list[str],
    ) -> FetchResult:
        parser = source.parser or HtmlParserConfig()
        item = self._extract_detail(source, parser, source.url or base_url, html, False)
        if not item:
            return FetchResult(state=state, errors=errors + ["页面未抽取到内容"])
        digest = sha1(item.content_text + "|" + item.title)
        new_state = state.model_copy(deep=True)
        if state.extra.get("page_hash") == digest:
            return FetchResult(items=[], state=new_state, errors=errors)
        new_state.extra["page_hash"] = digest
        new_state.last_published_at = item.published_at or utcnow()
        new_state.last_external_id = item.external_id
        return FetchResult(items=[item], state=new_state, errors=errors)

    def _extract_detail(
        self,
        source: SourceConfig,
        parser: HtmlParserConfig,
        url: str,
        html: str,
        is_backfill: bool,
    ) -> RawItem | None:
        tree = LexborHTMLParser(html)
        jsonld_dt = _jsonld_date(tree)
        # 去掉脚本/样式等非正文节点（部分站点把内联 CSS 嵌在 article 里，会污染正文与摘要）
        strip_sel = "script, style, svg, template" if parser.keep_noscript else "script, style, noscript, svg, template"
        for tag in tree.css(strip_sel):
            tag.decompose()
        title = ""
        if parser.title_selector:
            node = tree.css_first(parser.title_selector)
            if node:
                title = node.text(strip=True)
        if not title:
            for sel in ('meta[property="og:title"]', 'meta[name="twitter:title"]'):
                node = tree.css_first(sel)
                if node and node.attributes.get("content"):
                    title = node.attributes["content"].strip()
                    break
        if not title:
            h1 = tree.css_first("h1")
            if h1:
                title = h1.text(strip=True)
        if not title:
            t = tree.css_first("title")
            if t:
                title = t.text(strip=True)
        title = title.strip()
        if not title:
            return None

        site_name = None
        og_site = tree.css_first('meta[property="og:site_name"]')
        if og_site:
            site_name = (og_site.attributes.get("content") or "").strip() or None

        published_at = None
        if parser.date_selector:
            node = tree.css_first(parser.date_selector)
            if node:
                published_at = parse_datetime(
                    node.attributes.get("datetime") or node.attributes.get("content") or node.text(strip=True)
                )
        if published_at is None:
            for sel in (
                'meta[property="article:published_time"]',
                'meta[name="article:published_time"]',
                'meta[name="date"]',
                'meta[name="pubdate"]',
                'meta[property="og:published_time"]',
                'meta[itemprop="datePublished"]',
                'meta[itemprop="dateModified"]',
            ):
                node = tree.css_first(sel)
                if node and node.attributes.get("content"):
                    published_at = parse_datetime(node.attributes["content"])
                    if published_at:
                        break
        if published_at is None:
            node = tree.css_first("time[datetime]")
            if node:
                published_at = parse_datetime(node.attributes.get("datetime"))
        if published_at is None:
            published_at = jsonld_dt

        content_text = ""
        inline_candidates: list[tuple[str, str]] = []
        if parser.content_selector:
            node = tree.css_first(parser.content_selector)
            if node:
                content_text = node.text(separator="\n", strip=True)
                inline_candidates.extend(
                    extract_image_candidates_from_html(_node_html(node), base_url=url, include_meta=False)
                )
        if not content_text:
            for sel in ("article", "main"):
                node = tree.css_first(sel)
                if node and len(node.text(strip=True)) > 80:
                    content_text = node.text(separator="\n", strip=True)
                    inline_candidates.extend(
                        extract_image_candidates_from_html(_node_html(node), base_url=url, include_meta=False)
                    )
                    break
        if not content_text:
            for tag in tree.css("script, style, noscript, svg, nav, footer, header"):
                tag.decompose()
            body = tree.body or tree.root
            if body is not None:
                content_text = body.text(strip=True)
        if not content_text:
            desc = tree.css_first('meta[name="description"]') or tree.css_first('meta[property="og:description"]')
            if desc:
                content_text = (desc.attributes.get("content") or "").strip()

        # 日期兜底：从正文/标题开头找常见日期（如 DeepSeek 文档 "发布 2026/12/14"、MiniMax "2026.1.23"）
        if published_at is None:
            head = content_text[:300]
            if not head.strip() or len(head.strip()) < 6:
                head = title[:120]
            m = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", head)
            if m:
                published_at = parse_datetime(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
            else:
                # 英文月份日期，如 "November 16, 2026" / "Dec 7, 2026"
                m2 = re.search(
                    r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2})\b",
                    head,
                    re.I,
                )
                if m2:
                    published_at = parse_datetime(m2.group(1))

        meta_candidates = extract_image_candidates_from_html(
            html, base_url=url, include_meta=True, include_inline=False
        )
        flt = source.filter or {}
        opts = source.options or {}
        images = filter_relevant_images(
            meta_candidates + inline_candidates,
            item_text=f"{title}\n{content_text[:1200]}",
            policy=str(opts.get("image_policy") or "ai"),
        )
        images = filter_images_by_regex(
            images,
            include_regex=flt.get("include_image_regex"),
            exclude_regex=flt.get("exclude_image_regex"),
        )
        return RawItem(
            source_id=source.id,
            source_type=source.type,
            external_id=canonicalize_url(url),
            url=url,
            title=title,
            author=site_name or source.name,
            published_at=published_at,
            fetched_at=utcnow(),
            content_text=content_text or title,
            images=images,
            is_backfill=is_backfill,
            extra={"site_name": site_name},
        )
