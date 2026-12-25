"""配图抽取与 URL 清洗（详情页图片展示）。

统一处理 RSS enclosure / media、HTML og:image 与正文 <img>、JSON API 字段、X 推文 media、
Markdown/README 图片，以及正文补全时抓到的原文图片。只保留可公开访问的 http(s) 图片地址，
过滤 favicon、头像、logo、badge、统计像素等噪音，并限制每条的图片数量。
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import urljoin, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

MAX_IMAGES = 8

_BAD_HOST_RE = re.compile(
    r"(?:^|\.)(?:"
    r"shields\.io|badgen\.net|badge\.fury\.io|star-history\.com|gravatar\.com|"
    r"doubleclick\.net|googletagmanager\.com|google-analytics\.com|scorecard\.dev|"
    r"codecov\.io|coveralls\.io|travis-ci\.(?:org|com)|circleci\.com|"
    r"img\.shields\.io|visitor-badge\.loli|hits\.seeyoufarm\.com"
    r")$",
    re.I,
)
_BAD_PATH_RE = re.compile(
    r"(?:"
    r"favicon|sprite|profile_images|profile_banner|emoji|wp-emoji|"
    r"related[-_]?content|cube365-prod|ad[-_]?banner|advert|sponsor|promo|"
    r"spacer|pixel|tracking|1x1|blank\.(?:gif|png)|"
    r"/(?:ads?|adserver)/|\.svg(?:$|\?)"
    r")",
    re.I,
)
_BAD_BASENAME_RE = re.compile(
    r"(?:"
    r"logo|favicon|sprite|avatar|badge|emoji|default|"
    r"icon(?:[-_.]|$)|(?:^|[-_.])share(?:[-_.]|$)|"
    r"spacer|pixel|tracking|1x1|blank\."
    r")",
    re.I,
)
_WP_SIZE_RE = re.compile(r"-\d+x\d+(?=\.[a-z0-9]+$)", re.I)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^)]*[\"'])?\s*\)")
_SRCSET_RE = re.compile(r",(?=\s*(?:https?:|//|/))")
_DESCRIPTOR_RE = re.compile(r"^(\d+(?:\.\d+)?)(w|x)$", re.I)


def _pick_srcset(srcset: str) -> str:
    """从 srcset 里取分辨率最高的一个 URL。"""
    candidates: list[tuple[float, str]] = []
    for part in _SRCSET_RE.split(srcset or ""):
        bits = part.strip().split()
        if not bits:
            continue
        url = bits[0].strip()
        score = 0.0
        if len(bits) > 1:
            m = _DESCRIPTOR_RE.match(bits[1])
            if m:
                val = float(m.group(1))
                score = val * (1000.0 if m.group(2).lower() == "x" else 1.0)
        candidates.append((score, url))
    if not candidates:
        return ""
    return max(candidates, key=lambda pair: pair[0])[1]


def normalize_image_url(url: str | None, base_url: str = "") -> str:
    raw = unescape(str(url or "")).strip().strip("\"'").strip()
    if not raw or raw.startswith(("data:", "blob:", "javascript:", "mailto:", "#")):
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        absolute = urljoin(base_url, raw) if base_url else raw
        parts = urlsplit(absolute)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    if len(absolute) > 2000:
        return ""
    host = parts.netloc.lower()
    path = (parts.path or "").lower()
    basename = path.rsplit("/", 1)[-1]
    if _BAD_HOST_RE.search(host) or _BAD_PATH_RE.search(path) or _BAD_BASENAME_RE.search(basename):
        return ""
    # 详情页是 HTTPS，统一升级为 HTTPS，避免混合内容被浏览器拦截
    return urlunsplit(("https", parts.netloc, parts.path or "/", parts.query, ""))


def _dedupe_key(url: str) -> str:
    """同一图片的不同尺寸变体（WordPress -800x450、-scaled）视为同一张。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    path = parts.path.lower()
    path = _WP_SIZE_RE.sub("", path)
    path = re.sub(r"-scaled(?=\.[a-z0-9]+$)", "", path)
    return f"{parts.netloc.lower()}{path}"


def normalize_images(urls, base_url: str = "", limit: int = MAX_IMAGES) -> list[str]:
    if not urls:
        return []
    if isinstance(urls, str):
        urls = [urls]
    out: list[str] = []
    seen: set[str] = set()
    for item in urls:
        if isinstance(item, (list, tuple, set)):
            nested = normalize_images(item, base_url, limit)
            for u in nested:
                key = _dedupe_key(u)
                if key not in seen:
                    seen.add(key)
                    out.append(u)
            continue
        u = normalize_image_url(item, base_url)
        if not u:
            continue
        key = _dedupe_key(u)
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
        if len(out) >= limit:
            break
    return out[:limit]


def filter_images_by_regex(
    images, include_regex: str | None = None, exclude_regex: str | None = None, limit: int = MAX_IMAGES
) -> list[str]:
    out: list[str] = []
    inc = re.compile(include_regex, re.I) if include_regex else None
    exc = re.compile(exclude_regex, re.I) if exclude_regex else None
    for u in images or []:
        if inc and not inc.search(u):
            continue
        if exc and exc.search(u):
            continue
        out.append(u)
        if len(out) >= limit:
            break
    return out


def merge_images(*groups, limit: int = MAX_IMAGES) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for u in normalize_images(group, limit=limit):
            key = _dedupe_key(u)
            if key not in seen:
                seen.add(key)
                out.append(u)
                if len(out) >= limit:
                    return out
    return out


def extract_images_from_html(
    html: str | None,
    base_url: str = "",
    limit: int = MAX_IMAGES,
    *,
    include_meta: bool = True,
    include_inline: bool = True,
) -> list[str]:
    if not html or "<" not in html:
        return []
    try:
        tree = LexborHTMLParser(html)
    except Exception:
        return []
    urls: list[str] = []
    if include_meta:
        for sel in (
            'meta[property="og:image"]',
            'meta[property="og:image:url"]',
            'meta[property="og:image:secure_url"]',
            'meta[name="og:image"]',
            'meta[name="twitter:image"]',
            'meta[name="twitter:image:src"]',
            'meta[property="twitter:image"]',
        ):
            for node in tree.css(sel):
                content = (node.attributes.get("content") or "").strip()
                if content:
                    urls.append(content)
        link = tree.css_first('link[rel="image_src"]')
        if link and link.attributes.get("href"):
            urls.append(link.attributes["href"])
    if include_inline:
        for img in tree.css("img"):
            attrs = img.attributes or {}
            chosen = ""
            for key in ("data-src", "data-original", "data-lazy-src", "data-actualsrc", "data-url"):
                val = (attrs.get(key) or "").strip()
                if val and not val.startswith("data:"):
                    chosen = val
                    break
            if not chosen:
                for key in ("srcset", "data-srcset"):
                    if attrs.get(key):
                        chosen = _pick_srcset(attrs[key])
                        if chosen:
                            break
            if not chosen:
                src = (attrs.get("src") or "").strip()
                if src and not src.startswith("data:"):
                    chosen = src
            if chosen:
                urls.append(chosen)
        for source in tree.css("picture source[srcset]"):
            srcset = (source.attributes.get("srcset") or "").strip()
            if srcset:
                chosen = _pick_srcset(srcset)
                if chosen:
                    urls.append(chosen)
    return normalize_images(urls, base_url=base_url, limit=limit)


def _media_entry_url(item) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return item.get("url") or item.get("href") or item.get("src")
    return None


def _is_image_media(item, url: str | None) -> bool:
    if not url:
        return False
    if isinstance(item, dict):
        mtype = str(item.get("type") or item.get("medium") or "").lower()
        if mtype:
            return mtype.startswith("image")
    path = urlsplit(url).path.lower()
    return path.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"))


def extract_images_from_entry(entry, base_url: str = "", limit: int = MAX_IMAGES) -> list[str]:
    """从 feedparser entry 的 media/enclosure 与正文 HTML 中抽取图片。"""
    urls: list[str] = []
    link = str(entry.get("link") or "").strip() or base_url
    try:
        media_content = entry.get("media_content") or []
        media_thumb = entry.get("media_thumbnail") or []
        enclosures = entry.get("enclosures") or []
        links = entry.get("links") or []
    except Exception:
        media_content = media_thumb = enclosures = links = []
    for item in media_content or []:
        url = _media_entry_url(item)
        if _is_image_media(item, url):
            urls.append(url)
    for item in media_thumb or []:
        url = _media_entry_url(item)
        if url:
            urls.append(url)
    for item in enclosures or []:
        url = _media_entry_url(item)
        if _is_image_media(item, url):
            urls.append(url)
    for item in links or []:
        if isinstance(item, dict) and "enclosure" in str(item.get("rel") or "") and _is_image_media(item, _media_entry_url(item)):
            urls.append(_media_entry_url(item))
    raw_html = ""
    try:
        content = entry.get("content") or []
        if content and isinstance(content, list) and isinstance(content[0], dict):
            raw_html = content[0].get("value") or ""
        if not raw_html:
            raw_html = entry.get("summary") or entry.get("description") or ""
    except Exception:
        raw_html = ""
    if raw_html:
        urls.extend(extract_images_from_html(raw_html, base_url=link, limit=limit, include_meta=False))
    return normalize_images(urls, base_url=link, limit=limit)


def extract_markdown_images(md: str | None, base_url: str = "", limit: int = MAX_IMAGES) -> list[str]:
    if not md:
        return []
    urls: list[str] = []
    for m in _MD_IMAGE_RE.finditer(md):
        urls.append(m.group(1))
    if "<img" in md.lower():
        urls.extend(extract_images_from_html(md, base_url=base_url, limit=limit, include_meta=False))
    return normalize_images(urls, base_url=base_url, limit=limit)
