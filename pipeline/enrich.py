"""S2.5 正文补全：正文过短的条目抓取原文 / README，为长摘要与话题正文提供素材。

规则：
- 仅当 content_text 少于 enrichment.min_content_chars 时触发，每轮最多 max_fetches_per_run 条；
- github_trending → 优先抓 GitHub README（API raw）；huggingface 模型 → 抓模型卡 README.md；
- hn → 抓 Hacker News 帖子正文与讨论评论（Algolia items API）；
- 其他条目 → 抓原文页面并抽取 article/main 等正文容器；
- 任何失败都不影响主链路，保留原有素材（标记 fulltext_attempted）。
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

from pipeline.adapters.base import RunContext, request_with_retry
from pipeline.clean import detect_language, strip_embedded_html, truncate_content
from pipeline.config import PipelineConfig
from pipeline.images import (
    extract_image_candidates_from_html,
    extract_image_candidates_from_markdown,
    filter_relevant_images,
    merge_images,
)
from pipeline.models import RawItem

REMOVE_SELECTORS = "script, style, noscript, svg, iframe, nav, footer, header, aside, form"
CANDIDATE_SELECTORS = (
    "article",
    "main",
    "[role='main']",
    "[itemprop='articleBody']",
    "div[class*='post-content']",
    "div[class*='entry-content']",
    "div[class*='article-content']",
    "div[class*='article-body']",
    "div[class*='content-body']",
    "div[class*='post-body']",
    "div[class*='markdown']",
    "div[class*='prose']",
    "div[class*='rich-text']",
)


def _strip_html_text(html: str) -> str:
    if not html:
        return ""
    try:
        tree = LexborHTMLParser(html)
        text = tree.text(separator="\n", strip=True)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html)
    return _normalize(text)


def _hn_item_id(item: RawItem) -> str:
    ext = (item.external_id or "").strip()
    if ext.isdigit():
        return ext
    extra_id = str((item.extra or {}).get("hn_id") or "").strip()
    if extra_id.isdigit():
        return extra_id
    m = re.search(r"[?&]id=(\d+)", item.url or "")
    return m.group(1) if m else ""


def _collect_hn_comments(children: list, author_limit: int = 600, max_comments: int = 10) -> list[str]:
    """收集 HN 评论，优先保留内容较充实的评论，再按原顺序输出。"""
    candidates: list[tuple[int, str]] = []

    def walk(nodes: list) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            text = _strip_html_text(node.get("text") or "")
            if len(text) >= 40:
                author = str(node.get("author") or "").strip()
                prefix = f"[{author}] " if author else ""
                candidates.append((len(candidates), prefix + truncate_content(text, author_limit)))
            walk(node.get("children") or [])

    walk(children)
    picked = sorted(candidates, key=lambda pair: len(pair[1]), reverse=True)[:max_comments]
    picked.sort(key=lambda pair: pair[0])
    return [line for _, line in picked]


def _fetch_hn_discussion(item: RawItem, ctx: RunContext, timeout: float, max_chars: int) -> str:
    """抓取 HN 帖子正文与讨论评论，提炼观点时作为素材。"""
    hn_id = _hn_item_id(item)
    if not hn_id:
        return ""
    resp = request_with_retry(
        ctx,
        f"{DEFAULT_ALGOLIA}/items/{hn_id}",
        timeout=timeout,
        retries=1,
    )
    if resp.status_code >= 400:
        return ""
    data = resp.json()
    story_text = _strip_html_text(data.get("text") or "")
    comments = _collect_hn_comments(data.get("children") or [])
    parts: list[str] = [f"Hacker News 帖子：{item.title}"]
    if story_text:
        parts.append(f"帖子正文：\n{story_text}")
    if comments:
        parts.append("主要评论：\n" + "\n\n".join(comments))
    text = "\n\n".join(parts)
    if len(text) < 120:
        return ""
    return truncate_content(text, max_chars)


DEFAULT_ALGOLIA = "https://hn.algolia.com/api/v1"
SKIP_HOSTS = ("news.ycombinator.com", "youtube.com", "youtu.be", "x.com", "twitter.com")
WS_RE = re.compile(r"[ \t ]+")


def _normalize(text: str) -> str:
    lines = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = WS_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def extract_article_text(html: str, max_chars: int = 5000) -> str:
    """从网页 HTML 中抽取正文：优先 article/main/常见内容容器中文本最长的，兜底 body。"""
    if not html:
        return ""
    try:
        tree = LexborHTMLParser(html)
    except Exception:
        return ""
    for tag in tree.css(REMOVE_SELECTORS):
        tag.decompose()

    best = ""
    for sel in CANDIDATE_SELECTORS:
        for node in tree.css(sel):
            try:
                text = node.text(separator="\n", strip=True)
            except TypeError:
                text = node.text(strip=True)
            text = _normalize(text)
            if 200 <= len(text) <= 60000 and len(text) > len(best):
                best = text

    if len(best) < 200:
        body = tree.body or tree.root
        if body is not None:
            try:
                text = _normalize(body.text(separator="\n", strip=True))
            except TypeError:
                text = _normalize(body.text(strip=True))
            if len(text) > max(len(best), 350):
                best = text
    if len(best) < 200:
        return ""
    return truncate_content(best, max_chars)


def _strip_frontmatter(md: str) -> str:
    md = (md or "").strip()
    if md.startswith("---"):
        end = md.find("\n---", 3)
        if end != -1:
            md = md[end + 4 :].strip()
    return md


def _set_attempted(item: RawItem, fetched: bool = False, source_kind: str = "") -> RawItem:
    extra = dict(item.extra or {})
    extra["fulltext_attempted"] = True
    extra["fulltext_fetched"] = fetched
    if source_kind:
        extra["fulltext_source"] = source_kind
    return item.model_copy(update={"extra": extra})


def _accept(item: RawItem, text: str, kind: str, max_chars: int, images: list[str] | None = None) -> RawItem:
    text = truncate_content(_normalize_markdown(strip_embedded_html(text)), max_chars)
    if len(text) < 120:
        return _set_attempted(item, fetched=False)
    extra = dict(item.extra or {})
    extra.update({"fulltext_attempted": True, "fulltext_fetched": True, "fulltext_source": kind})
    return item.model_copy(
        update={
            "content_text": text,
            "images": merge_images(item.images, images or []),
            "language": detect_language(f"{item.title} {text}"),
            "extra": extra,
        }
    )


def _normalize_markdown(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _github_full_name(item: RawItem) -> str:
    if item.external_id and "/" in item.external_id and " " not in item.external_id:
        return item.external_id.strip("/")
    parts = [p for p in urlsplit(item.url).path.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return ""


def _fetch_github_readme(item: RawItem, ctx: RunContext, timeout: float, max_chars: int) -> str:
    full_name = _github_full_name(item)
    if not full_name:
        return ""
    headers = {"Accept": "application/vnd.github.raw"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = request_with_retry(
        ctx, f"https://api.github.com/repos/{full_name}/readme", headers=headers, timeout=timeout, retries=1
    )
    if resp.status_code >= 400:
        return ""
    text = _strip_frontmatter(resp.text)
    return f"Repository: {full_name}\nREADME:\n{text}" if text else ""


def _fetch_hf_readme(item: RawItem, ctx: RunContext, timeout: float, max_chars: int) -> str:
    mid = (item.external_id or "").strip().strip("/")
    if not mid or "/papers/" in (item.url or ""):
        return ""
    base = (os.environ.get("HF_ENDPOINT") or "https://huggingface.co").rstrip("/")
    for branch in ("main", "master"):
        resp = request_with_retry(ctx, f"{base}/{mid}/raw/{branch}/README.md", timeout=timeout, retries=0)
        if resp.status_code == 200 and len(resp.text) > 80:
            text = _strip_frontmatter(resp.text)
            return f"Model: {mid}\nModel card:\n{text}"
    return ""


def _fetch_generic(item: RawItem, ctx: RunContext, timeout: float, max_chars: int) -> tuple[str, list[tuple[str, str]]]:
    url = item.url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return "", []
    if any(parts.netloc.lower().endswith(h) for h in SKIP_HOSTS):
        return "", []
    if parts.path.lower().endswith((".pdf", ".zip", ".mp4", ".png", ".jpg", ".jpeg", ".webp")):
        return "", []
    headers = {"Accept": "text/html,application/xhtml+xml"}
    resp = request_with_retry(ctx, url, headers=headers, timeout=timeout, retries=1, allow_browser=True)
    if resp.status_code >= 400:
        return "", []
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
        return "", []
    if "text/plain" in ctype:
        return resp.text, extract_image_candidates_from_markdown(resp.text, base_url=url)
    return extract_article_text(resp.text, max_chars=max_chars), extract_image_candidates_from_html(
        resp.text, base_url=url
    )


def enrich_item(item: RawItem, ctx: RunContext, cfg: PipelineConfig) -> RawItem:
    e = cfg.enrichment
    if not e.enabled:
        return item
    if len(item.content_text or "") >= e.min_content_chars:
        return item
    if (item.extra or {}).get("fulltext_attempted"):
        return item

    timeout = float(e.timeout_sec)
    text = ""
    kind = ""
    image_candidates: list[tuple[str, str]] = []
    try:
        if item.source_type == "hn":
            text = _fetch_hn_discussion(item, ctx, timeout, e.max_chars)
            kind = "hn_discussion"
        elif item.source_type == "github_trending" and e.github_readme:
            text = _fetch_github_readme(item, ctx, timeout, e.max_chars)
            kind = "github_readme"
            full_name = _github_full_name(item)
            if text and full_name:
                image_candidates = extract_image_candidates_from_markdown(
                    text, base_url=f"https://github.com/{full_name}/raw/HEAD/"
                )
        elif (
            item.source_type == "huggingface"
            and e.hf_readme
            and "/papers/" not in (item.url or "")
        ):
            text = _fetch_hf_readme(item, ctx, timeout, e.max_chars)
            kind = "hf_readme"
            mid = (item.external_id or "").strip().strip("/")
            if text and mid:
                base = (os.environ.get("HF_ENDPOINT") or "https://huggingface.co").rstrip("/")
                image_candidates = extract_image_candidates_from_markdown(
                    text, base_url=f"{base}/{mid}/resolve/main/"
                )
        else:
            text, image_candidates = _fetch_generic(item, ctx, timeout, e.max_chars)
            kind = "article"
    except Exception:
        text = ""
        image_candidates = []

    if text and len(text) >= 120:
        images = filter_relevant_images(
            image_candidates,
            item_text=f"{item.title}\n{text[:1200]}",
            policy="ai",
        )
        return _accept(item, text, kind, e.max_chars, images=images)
    return _set_attempted(item, fetched=False)


def enrich_clusters(clusters: list, ctx: RunContext, cfg: PipelineConfig) -> int:
    """对需要补全正文的 cluster primary 并发抓取，返回成功补全的条数。"""
    e = cfg.enrichment
    if not e.enabled or not clusters:
        return 0
    targets = [
        c
        for c in clusters
        if len(c.primary.content_text or "") < e.min_content_chars
        and not (c.primary.extra or {}).get("fulltext_attempted")
    ][: e.max_fetches_per_run]
    if not targets:
        return 0

    enriched = 0
    with ThreadPoolExecutor(max_workers=max(1, e.max_workers)) as pool:
        futures = {pool.submit(enrich_item, c.primary, ctx, cfg): c for c in targets}
        for fut in as_completed(futures):
            cluster = futures[fut]
            try:
                new_item = fut.result()
            except Exception:
                continue
            old_primary = cluster.primary
            if new_item is old_primary:
                continue
            cluster.primary = new_item
            replaced = False
            for i, m in enumerate(cluster.members):
                if m.raw_id == new_item.raw_id:
                    cluster.members[i] = new_item
                    replaced = True
                    break
            if not replaced:
                cluster.members.insert(0, new_item)
            if (new_item.extra or {}).get("fulltext_fetched"):
                enriched += 1
    return enriched
