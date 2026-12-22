"""跨轮次去重：与本轮之前已经写入 D1 的条目做 URL / SimHash 比对，避免重复调用 LLM 与重复卡片。

说明：跨语言（如中文官方源 vs 英文媒体）的跨轮次同事件判定成本较高，这里只做保守的
URL 精确匹配与同语言 SimHash + 标题 token 近似匹配；轮内仍由本地聚类 + LLM 同事件判定负责。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from pipeline.adapters.base import parse_datetime
from pipeline.clean import canonicalize_url
from pipeline.dedup.cluster import Cluster
from pipeline.dedup.simhash import hamming_hex, jaccard, title_tokens

CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _has_cjk(text: str | None) -> bool:
    return bool(text and CJK_RE.search(text))


def _norm_url(url: str | None) -> str:
    if not url:
        return ""
    try:
        return canonicalize_url(url)
    except Exception:
        return url


def cluster_urls(cluster: Cluster) -> set[str]:
    urls: set[str] = set()
    for m in [cluster.primary, *cluster.members]:
        for u in (m.canonical_url, m.url):
            if u:
                urls.add(_norm_url(u))
        for u in m.extra.get("expanded_urls") or []:
            if isinstance(u, str) and u.startswith(("http://", "https://")):
                urls.add(_norm_url(u))
    for r in cluster.related:
        if r.source_url:
            urls.add(_norm_url(r.source_url))
    urls.discard("")
    return urls


def _existing_urls(existing_items: list[dict]) -> set[str]:
    urls: set[str] = set()
    for it in existing_items:
        for key in ("source_url",):
            u = _norm_url(it.get(key))
            if u:
                urls.add(u)
        for u in it.get("link_urls") or []:
            nu = _norm_url(u)
            if nu:
                urls.add(nu)
    return urls


def _existing_docs(existing_items: list[dict]) -> list[dict]:
    docs: list[dict] = []
    for it in existing_items:
        title = (it.get("raw_title") or it.get("title_zh") or "").strip()
        sh = it.get("simhash") or ""
        if not title or not sh:
            continue
        docs.append(
            {
                "simhash": sh,
                "title": title,
                "tokens": title_tokens(title),
                "published_at": parse_datetime(it.get("published_at")),
                "event_key": it.get("event_key") or "",
            }
        )
    return docs


def filter_existing_clusters(
    clusters: list[Cluster],
    existing_items: list[dict],
    *,
    time_window_hours: float = 48.0,
) -> tuple[list[Cluster], dict[str, int]]:
    """过滤掉已存在于 D1 的重复事件；返回 (保留的 clusters, 丢弃计数)。"""
    dropped = {"existing_url": 0, "existing_simhash": 0}
    if not existing_items or not clusters:
        return clusters, dropped
    known_urls = _existing_urls(existing_items)
    docs = _existing_docs(existing_items)
    kept: list[Cluster] = []
    for c in clusters:
        if cluster_urls(c) & known_urls:
            dropped["existing_url"] += 1
            continue
        c_title = c.primary.title or ""
        c_tokens = title_tokens(c_title)
        c_cjk = _has_cjk(c_title)
        c_time = c.primary.published_at
        dup = False
        for d in docs:
            if _has_cjk(d["title"]) != c_cjk:
                continue
            d_time = d["published_at"]
            if c_time and d_time:
                if c_time.tzinfo is None:
                    c_time = c_time.replace(tzinfo=timezone.utc)
                if d_time.tzinfo is None:
                    d_time = d_time.replace(tzinfo=timezone.utc)
                if abs((c_time - d_time).total_seconds()) > time_window_hours * 3600:
                    continue
            dist = hamming_hex(c.simhash, d["simhash"])
            jac = jaccard(c_tokens, d["tokens"])
            threshold = 4 if c_cjk else 3
            if (dist <= threshold and jac >= 0.15) or jac >= 0.6:
                dup = True
                break
        if dup:
            dropped["existing_simhash"] += 1
            continue
        kept.append(c)
    return kept, dropped
