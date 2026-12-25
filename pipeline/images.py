"""配图抽取、URL 清洗与相关性筛选（详情页图片展示）。

优先保留与大模型能力评测、评分对比、榜单排名、性能/成本对比相关的图片（例如新模型发布时
官方配的 benchmark 对比图），以及 AI 相关的架构/流程图；过滤站标、头像、广告、badge、
统计像素、正文推荐缩略图和与主题无关的装饰图。

统一处理 RSS enclosure / media、HTML og:image 与正文 <img>、JSON API 字段、X 推文 media、
Markdown/README 图片，以及正文补全时抓到的原文图片。
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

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
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^)]*[\"'])?\s*\)")
_SRCSET_RE = re.compile(r",(?=\s*(?:https?:|//|/))")
_DESCRIPTOR_RE = re.compile(r"^(\d+(?:\.\d+)?)(w|x)$", re.I)

# 评测 / 评分 / 对比 / 性能指标类线索（必须出现在图片局部上下文或图片文件名中）
_EVAL_RE = re.compile(
    r"(?:\b(?:"
    r"benchmark(?:s|ing)?|evaluation(?:s)?|evals? (?:chart|plot|graph|result|results|score|benchmark)|leaderboard(?:s)?|ranking(?:s)?|ranked?|ranks?|"
    r"score(?:s|d|card|cards)?|scoring|compare[ds]?|comparison(?:s)?|metrics?|"
    r"mmlu(?:-pro)?|gpqa(?:-diamond)?|swe[-_ ]?bench(?:\s*verified)?|humaneval(?:\s*plus)?|"
    r"livecodebench|aider(?:\s*polyglot)?|arc[-_ ]?agi|terminal[-_ ]?bench|hle|"
    r"win[-_ ]?rate|elo|arena|pass@\d+|accuracy|latency|throughput|"
    r"tokens?\s*/\s*s|tokens per second|cost per|price per|sota|"
    r"benchmark results|evaluation results|scorecard"
    r")\b|评测|测评|评分|得分|分数|榜单|排行|排名|对比|比较|基准|准确率|通过率|胜率|"
    r"测试结果|能力测试|延迟|吞吐|性价比|成本对比)",
    re.I,
)

# 新模型版本发布线索：官方发布帖通常会附多张评分对比图
_RELEASE_RE = re.compile(
    r"(?:\b(?:"
    r"introduc(?:e|es|ing)|launch(?:es|ed|ing)?|releas(?:e|es|ed|ing)|"
    r"roll(?:s|ed)? out|now available|new model|model (?:v?\d|update)|next[- ]gen(?:eration)?|"
    r"general availability|preview"
    r")\b|发布(?!会)|上线|推出|开源|新一代|新版|新模型|正式版)",
    re.I,
)

_AI_RE = re.compile(
    r"(?:\b(?:"
    r"ai|llm|llms|models?|gpt|openai|anthropic|claude|gemini|deepseek|qwen|llama|mistral|grok|"
    r"kimi|minimax|glm|zhipu|hunyuan|doubao|ernie|sonnet|opus|haiku|gemma|nemotron|molmo|"
    r"minicpm|transformer|agent|agents|agentic|reasoning|multimodal|vision|speech|asr|tts|"
    r"inference|tokens?|rag|mcp|coding|vlm|sota|foundation model"
    r")\b|大模型|模型|人工智能|智能体|多模态|推理|训练|微调|语音|视觉)",
    re.I,
)

# AI 技术图表线索（架构图、流程图、曲线图等），需同时命中 AI 线索
_VISUAL_RE = re.compile(
    r"(?:\b(?:"
    r"architecture|pipeline|workflow|framework|diagram|flowchart|chart|charts|plot|plots|graph|graphs|"
    r"curve|figure|table|system design"
    r")\b|架构图|架构|流程图|流程|框架|图表|曲线|对比图|示意图|结果图)",
    re.I,
)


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


def _url_words(url: str) -> str:
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        path = url
    return re.sub(r"[-_./]+", " ", path).strip()


def filter_relevant_images(
    candidates,
    item_text: str = "",
    policy: str = "ai",
    limit: int = MAX_IMAGES,
    *,
    allow_visual: bool = True,
    allow_release: bool = True,
) -> list[str]:
    """按内容相关性筛选图片。

    policy:
      - "off"：不保留图片
      - "always"：只要通过 URL 清洗即保留（用于纯评测/榜单账号，如 Artificial Analysis）
      - "ai"（默认）：图片局部上下文或文件名命中 评测/评分/对比/榜单 线索，或命中模型发布线索，
        或命中 AI 技术图表线索且整体与 AI 相关；其余视为噪音图片丢弃。
    allow_visual=False 用于 X 推文：推文正文常提及 chart 等词，避免把泛泛提及当作配图依据。
    allow_release=False 用于非官方 X 账号：避免把普通产品发布/项目名里的 launch 当成模型发布。
    """
    policy = str(policy or "ai").lower()
    if policy in ("off", "none", "false", "0"):
        return []
    item_text = item_text or ""
    item_ai = bool(_AI_RE.search(item_text))
    out: list[str] = []
    seen: set[str] = set()
    for cand in candidates or []:
        if isinstance(cand, (tuple, list)):
            url = cand[0] if cand else ""
            context = cand[1] if len(cand) > 1 else ""
        else:
            url, context = cand, ""
        u = normalize_image_url(url)
        if not u:
            continue
        key = _dedupe_key(u)
        if key in seen:
            continue
        if policy == "always":
            seen.add(key)
            out.append(u)
            if len(out) >= limit:
                break
            continue
        local = f"{context or ''} {_url_words(u)}"
        local_ai = bool(_AI_RE.search(local))
        ai_related = item_ai or local_ai
        keep = False
        if _EVAL_RE.search(local):
            keep = ai_related
        elif allow_release and _RELEASE_RE.search(local) and local_ai:
            keep = True
        elif allow_visual and _VISUAL_RE.search(local) and ai_related:
            keep = True
        if not keep:
            continue
        seen.add(key)
        out.append(u)
        if len(out) >= limit:
            break
    return out


def _add_candidate(out: list[tuple[str, str]], url: str | None, context: str, base_url: str = "") -> None:
    u = normalize_image_url(url, base_url)
    if not u:
        return
    ctx = re.sub(r"\s+", " ", context or "").strip()[:500]
    key = _dedupe_key(u)
    for i, (existing_url, existing_ctx) in enumerate(out):
        if _dedupe_key(existing_url) == key:
            if not existing_ctx and ctx:
                out[i] = (existing_url, ctx)
            return
    out.append((u, ctx))


def _local_img_context(img) -> str:
    attrs = img.attributes or {}
    parts: list[str] = []
    for key in ("alt", "title", "aria-label"):
        val = (attrs.get(key) or "").strip()
        if val:
            parts.append(val)
    parent = img.parent
    depth = 0
    cur = parent
    while cur is not None and depth < 4:
        tag = (getattr(cur, "tag", "") or "").lower()
        if tag == "figure":
            cap = cur.css_first("figcaption")
            if cap:
                parts.append(cap.text(separator=" ", strip=True))
            break
        cur = cur.parent
        depth += 1
    if parent is not None:
        parent_tag = (getattr(parent, "tag", "") or "").lower()
        if parent_tag in ("article", "main", "body", "section"):
            for sib in (img.prev, img.next):
                if sib is None:
                    continue
                try:
                    stext = sib.text(separator=" ", strip=True)
                except Exception:
                    stext = ""
                if 0 < len(stext) <= 260:
                    parts.append(stext)
        else:
            try:
                ptext = parent.text(separator=" ", strip=True)
            except Exception:
                ptext = ""
            if 0 < len(ptext) <= 320:
                parts.append(ptext)
            else:
                for sib in (img.prev, img.next):
                    if sib is None:
                        continue
                    try:
                        stext = sib.text(separator=" ", strip=True)
                    except Exception:
                        stext = ""
                    if 0 < len(stext) <= 220:
                        parts.append(stext)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()[:400]


def extract_image_candidates_from_html(
    html: str | None,
    base_url: str = "",
    limit: int = 24,
    *,
    include_meta: bool = True,
    include_inline: bool = True,
) -> list[tuple[str, str]]:
    """返回 [(图片 URL, 局部上下文文本)]；局部上下文来自 alt/figcaption/相邻文字。"""
    if not html or "<" not in html:
        return []
    try:
        tree = LexborHTMLParser(html)
    except Exception:
        return []
    out: list[tuple[str, str]] = []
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
                    _add_candidate(out, content, "", base_url)
                    if len(out) >= limit:
                        return out
        link = tree.css_first('link[rel="image_src"]')
        if link and link.attributes.get("href"):
            _add_candidate(out, link.attributes["href"], "", base_url)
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
                _add_candidate(out, chosen, _local_img_context(img), base_url)
                if len(out) >= limit:
                    return out
        for source in tree.css("picture source[srcset]"):
            srcset = (source.attributes.get("srcset") or "").strip()
            if srcset:
                chosen = _pick_srcset(srcset)
                if chosen:
                    _add_candidate(out, chosen, "", base_url)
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
    """兼容旧调用：只返回 URL 列表（不做相关性筛选）。"""
    cands = extract_image_candidates_from_html(
        html, base_url, limit=limit, include_meta=include_meta, include_inline=include_inline
    )
    return [u for u, _ in cands][:limit]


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


def extract_image_candidates_from_entry(
    entry, base_url: str = "", limit: int = 24
) -> list[tuple[str, str]]:
    """从 feedparser entry 的 media/enclosure 与正文 HTML 中抽取图片候选。"""
    out: list[tuple[str, str]] = []
    link = str(entry.get("link") or "").strip() or base_url
    try:
        title = str(entry.get("title") or "").strip()
        media_content = entry.get("media_content") or []
        media_thumb = entry.get("media_thumbnail") or []
        enclosures = entry.get("enclosures") or []
        links = entry.get("links") or []
    except Exception:
        title = ""
        media_content = media_thumb = enclosures = links = []

    def media_ctx(item) -> str:
        if isinstance(item, dict):
            bits = [str(item.get(k) or "") for k in ("title", "description", "alt", "altText")]
            bits.append(title)
            return " ".join(b for b in bits if b)
        return title

    for item in media_content or []:
        url = _media_entry_url(item)
        if _is_image_media(item, url):
            _add_candidate(out, url, media_ctx(item), link)
    for item in media_thumb or []:
        url = _media_entry_url(item)
        if url:
            _add_candidate(out, url, media_ctx(item), link)
    for item in enclosures or []:
        url = _media_entry_url(item)
        if _is_image_media(item, url):
            _add_candidate(out, url, media_ctx(item), link)
    for item in links or []:
        if (
            isinstance(item, dict)
            and "enclosure" in str(item.get("rel") or "")
            and _is_image_media(item, _media_entry_url(item))
        ):
            _add_candidate(out, _media_entry_url(item), media_ctx(item), link)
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
        for url, ctx in extract_image_candidates_from_html(
            raw_html, base_url=link, limit=limit, include_meta=False
        ):
            _add_candidate(out, url, ctx, link)
            if len(out) >= limit:
                break
    return out[:limit]


def extract_images_from_entry(entry, base_url: str = "", limit: int = MAX_IMAGES) -> list[str]:
    """兼容旧调用：只返回 URL 列表（不做相关性筛选）。"""
    return [u for u, _ in extract_image_candidates_from_entry(entry, base_url, limit=limit)][:limit]


def extract_image_candidates_from_markdown(
    md: str | None, base_url: str = "", limit: int = 24
) -> list[tuple[str, str]]:
    if not md:
        return []
    out: list[tuple[str, str]] = []
    for m in _MD_IMAGE_RE.finditer(md):
        alt, url = m.group(1), m.group(2)
        line_start = md.rfind("\n", 0, m.start()) + 1
        line_end = md.find("\n", m.end())
        line = md[line_start : line_end if line_end != -1 else len(md)]
        _add_candidate(out, url, f"{alt} {line}", base_url)
        if len(out) >= limit:
            return out
    if "<img" in md.lower():
        for url, ctx in extract_image_candidates_from_html(
            md, base_url=base_url, limit=limit, include_meta=False
        ):
            _add_candidate(out, url, ctx, base_url)
            if len(out) >= limit:
                break
    return out[:limit]


def extract_markdown_images(md: str | None, base_url: str = "", limit: int = MAX_IMAGES) -> list[str]:
    """兼容旧调用：只返回 URL 列表（不做相关性筛选）。"""
    return [u for u, _ in extract_image_candidates_from_markdown(md, base_url, limit=limit)][:limit]
