from __future__ import annotations

import hashlib
import re
from datetime import timedelta, timezone
from html import unescape as html_unescape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

from pipeline.images import normalize_images
from pipeline.models import RawItem, utcnow

# 信息发布时间统一按北京时间（UTC+8）入库与展示
BEIJING_TZ = timezone(timedelta(hours=8))


def to_beijing(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING_TZ)

TRACKING_PARAMS = {
    "ref",
    "fbclid",
    "gclid",
    "spm",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "_hsenc",
    "_hsmi",
    "yclid",
}
TRACKING_PREFIXES = ("utm_",)
CJK_RE = re.compile(r"[一-鿿]")
WS_RE = re.compile(r"[ \t ]+")
NL_RE = re.compile(r"\n{3,}")
TITLE_SUFFIX_RE = re.compile(r"\s+[|\-–—·]\s+([^|\-–—·]{1,30})$")
FUTURE_TOLERANCE = timedelta(minutes=5)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def canonicalize_url(url: str) -> str:
    """去跟踪参数、统一 https、去末尾斜杠/fragment（详案 4.4）。"""
    if not url:
        return ""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.scheme or not parts.netloc:
        return url
    scheme = "https" if parts.scheme in ("http", "https") else parts.scheme
    netloc = parts.netloc.lower()
    if netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif netloc.endswith(":443"):
        netloc = netloc[:-4]
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
    ]
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, urlencode(query, doseq=True), ""))


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    if "<" not in html:
        return WS_RE.sub(" ", html).strip()
    try:
        tree = LexborHTMLParser(html)
        for tag in tree.css("script, style, noscript, svg, iframe, nav, footer, header"):
            tag.decompose()
        body = tree.body or tree.root
        if body is None:
            return ""
        try:
            text = body.text(separator=" ", strip=True)
        except TypeError:  # 兼容不同版本 selectolax
            text = body.text(strip=True)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = WS_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n") if line.strip())
    return NL_RE.sub("\n\n", text).strip()


_HTML_BLOCK_RE = re.compile(r"<(script|style|svg)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_NAMES = (
    "a|abbr|article|aside|b|blockquote|body|button|caption|center|code|col|colgroup|dd|del|details|"
    "div|dl|dt|em|figcaption|figure|font|footer|form|h[1-6]|head|header|hr|html|i|iframe|img|input|"
    "ins|kbd|label|legend|li|link|main|mark|meta|nav|ol|p|picture|pre|q|s|section|small|source|span|"
    "strong|sub|summary|sup|table|tbody|td|tfoot|th|thead|title|tr|u|ul|video|wbr"
)
_HTML_BREAK_RE = re.compile(
    r"<br\s*/?>|</(?:p|div|h[1-6]|li|tr|blockquote|section|article|header|footer|details|summary)\s*>",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(
    rf"</?(?:{_HTML_TAG_NAMES})(?=\s|/?>)(?:\s[^<>]*?)?/?>",
    re.IGNORECASE,
)


def strip_embedded_html(text: str | None) -> str:
    """去除 Markdown/正文中内嵌的 HTML 标签，同时保留代码里的泛型等尖括号文本。

    仅匹配常见 HTML 标签名，避免把 `Map<string, number>`、`vector<int>` 之类的代码误删。
    """
    if not text:
        return ""
    out = _HTML_BLOCK_RE.sub("", text)
    out = _HTML_COMMENT_RE.sub("", out)
    out = _HTML_BREAK_RE.sub("\n", out)
    out = _HTML_TAG_RE.sub("", out)
    out = html_unescape(out)
    lines = [WS_RE.sub(" ", line).strip() for line in out.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return NL_RE.sub("\n\n", "\n".join(lines)).strip()


def truncate_content(text: str, limit: int = 2000) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head
    return text[:head] + "\n…\n" + text[-tail:]


def clean_title(title: str, site_name: str | None = None) -> str:
    t = WS_RE.sub(" ", (title or "")).strip()
    if site_name and t.endswith(" | " + site_name):
        t = t[: -(len(site_name) + 3)].strip()
    elif site_name and t.endswith(" - " + site_name):
        t = t[: -(len(site_name) + 3)].strip()
    # 常见站点后缀："... | OpenAI" / "... - MiniMax News | MiniMax"（仅当后缀是已知站点名时去除，可连续去多层）
    known_suffixes = {
        "openai",
        "anthropic",
        "minimax",
        "minimax news",
        "xai",
        "qwen",
        "deepseek",
        "deepseek api docs",
        "z.ai",
        "hugging face",
        "github",
        "cursor",
        "ollama",
        "ollama blog",
        "latent space",
        "techcrunch",
        "the verge",
    }
    for _ in range(3):
        m = TITLE_SUFFIX_RE.search(t)
        if not m or len(t) <= 20 or re.search(r"[.!?。！？]", m.group(1)):
            break
        if m.group(1).strip().lower() in known_suffixes:
            t = t[: m.start()].strip()
        else:
            break
    return t


def detect_language(text: str) -> str:
    sample = (text or "")[:800]
    if not sample:
        return "en"
    cjk = len(CJK_RE.findall(sample))
    ratio = cjk / max(1, len(sample))
    return "zh" if ratio >= 0.15 else "en"


def clean_item(item: RawItem) -> RawItem:
    """S2 清洗标准化：补全 canonical_url / raw_id / 语言 / 正文截断 / 时间兜底。"""
    fetched_at = item.fetched_at or utcnow()
    canonical = canonicalize_url(item.url)
    title = clean_title(item.title, item.extra.get("site_name") if item.extra else None)
    content = truncate_content(html_to_text(item.content_text)) if item.content_text else ""
    language = detect_language(title + " " + content)
    fetched_beijing = to_beijing(fetched_at)
    if item.published_at is None:
        published_at = fetched_beijing
        time_estimated = True
    else:
        raw_published = item.published_at
        if raw_published.tzinfo is None:
            raw_published = raw_published.replace(tzinfo=timezone.utc)
        fetched_utc = fetched_beijing.astimezone(timezone.utc)
        if raw_published > fetched_utc + FUTURE_TOLERANCE:
            # 预发布/源站时间错误会产生未来时间，按抓取时间兜底，避免长期置顶信息流
            published_at = fetched_beijing
            time_estimated = True
        else:
            published_at = to_beijing(raw_published)
            time_estimated = item.time_estimated
    raw_id = item.raw_id or sha1(f"{item.source_id}:{item.external_id or canonical or title}")
    images = normalize_images(item.images or [], base_url=item.url or canonical)
    return item.model_copy(
        update={
            "raw_id": raw_id,
            "canonical_url": canonical or item.url,
            "title": title,
            "content_text": content,
            "images": images,
            "language": language,
            "published_at": published_at,
            "fetched_at": fetched_at,
            "time_estimated": time_estimated,
        }
    )
