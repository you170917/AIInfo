from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from pipeline.config import SourceConfig
from pipeline.dedup.simhash import (
    hamming_hex,
    jaccard,
    normalize_title_for_key,
    simhash_hex,
    title_tokens,
)
from pipeline.models import Event, RawItem, RelatedLink


@dataclass
class Cluster:
    primary: RawItem
    members: list[RawItem] = field(default_factory=list)
    related: list[RelatedLink] = field(default_factory=list)
    simhash: str = ""
    title_tokens: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.primary not in self.members:
            self.members.insert(0, self.primary)
        if not self.simhash:
            self.simhash = simhash_hex(self._simhash_text(self.primary))
        if not self.title_tokens:
            self.title_tokens = title_tokens(self.primary.title)

    @staticmethod
    def _simhash_text(item: RawItem) -> str:
        return f"{item.title} {item.content_text[:300]}"


def tier_of(item: RawItem, sources: dict[str, SourceConfig]) -> int:
    src = sources.get(item.source_id)
    return src.tier if src else 2


def priority_key(item: RawItem, sources: dict[str, SourceConfig]):
    """主来源优先级：层级低优先 → 发布早优先 → 互动高优先。"""
    tier = tier_of(item, sources)
    ts = item.published_at.timestamp() if item.published_at else float("inf")
    m = item.metrics or {}
    engagement = float(
        max(
            m.get("points") or 0,
            m.get("likes") or 0,
            m.get("stars_today") or 0,
            m.get("upvotes") or 0,
        )
    )
    return (tier, ts, -engagement)


def _time_diff_hours(a: RawItem, b: RawItem) -> float:
    if not a.published_at or not b.published_at:
        return 0.0
    return abs((a.published_at - b.published_at).total_seconds()) / 3600.0


def _source_name(item: RawItem, sources: dict[str, SourceConfig]) -> str:
    src = sources.get(item.source_id)
    return src.name if src else item.source_id


def _exact_keys(item: RawItem) -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    if item.canonical_url:
        keys.append(("url", item.canonical_url))
    if item.raw_id:
        keys.append(("raw", item.raw_id))
    day = item.published_at.strftime("%Y-%m-%d") if item.published_at else ""
    nt = normalize_title_for_key(item.title)
    if nt and day:
        keys.append(("title_day", nt + "|" + day))
    return keys


def _build_cluster(members: list[RawItem], sources: dict[str, SourceConfig]) -> Cluster:
    members = sorted(members, key=lambda it: priority_key(it, sources))
    primary = members[0]
    related: list[RelatedLink] = []
    seen_keys = {(primary.source_id, primary.canonical_url)}
    for m in members[1:]:
        key = (m.source_id, m.canonical_url)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        # HN 条目优先挂讨论页链接（其 url 往往与官方原文相同）
        link_url = m.url
        if m.source_id.startswith("hn") and m.extra.get("hn_url"):
            link_url = m.extra["hn_url"]
        related.append(
            RelatedLink(
                source_id=m.source_id,
                source_name=_source_name(m, sources),
                source_url=link_url,
                title=m.title,
                published_at=m.published_at,
            )
        )
    return Cluster(primary=primary, members=members, related=related)


def local_cluster(items: list[RawItem], sources: dict[str, SourceConfig]) -> list[Cluster]:
    """第一层（精确）+ 第二层（SimHash 近似）去重聚合（详案 4.5）。"""
    ordered = sorted(items, key=lambda it: priority_key(it, sources))
    clusters: list[Cluster] = []
    exact_index: dict[tuple[str, str], int] = {}

    for item in ordered:
        matched_idx: int | None = None
        for key in _exact_keys(item):
            if key in exact_index:
                matched_idx = exact_index[key]
                break

        if matched_idx is None:
            h = simhash_hex(Cluster._simhash_text(item))
            tt = title_tokens(item.title)
            for idx, c in enumerate(clusters):
                if _time_diff_hours(item, c.primary) > 48:
                    continue
                dist = hamming_hex(h, c.simhash)
                jac = jaccard(tt, c.title_tokens)
                is_cjk = ("zh" in (item.language or "")) or ("zh" in (c.primary.language or ""))
                near = (dist <= (4 if is_cjk else 3) and jac >= 0.15) or jac >= 0.6
                if near:
                    matched_idx = idx
                    break

        if matched_idx is not None:
            clusters[matched_idx].members.append(item)
            for key in _exact_keys(item):
                exact_index[key] = matched_idx
        else:
            c = Cluster(primary=item)
            clusters.append(c)
            idx = len(clusters) - 1
            for key in _exact_keys(item):
                exact_index[key] = idx

    return [_build_cluster(c.members, sources) for c in clusters]


def candidate_pairs(clusters: list[Cluster], max_pairs: int = 20, time_window_hours: float = 48) -> list[tuple[int, int]]:
    """生成跨语言/跨事件 LLM 同事件判定候选对（限量）。"""
    scored: list[tuple[float, int, int]] = []
    n = len(clusters)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = clusters[i], clusters[j]
            if _time_diff_hours(a.primary, b.primary) > time_window_hours:
                continue
            shared = a.title_tokens & b.title_tokens
            # 至少共享一个有意义 token（英文词/模型名/数字串，排除纯中文 2-gram 噪声）
            meaningful = {
                t
                for t in shared
                if (t.isascii() and len(t) >= 3) or any(ch.isdigit() for ch in t)
            }
            if not meaningful:
                continue
            # 稀有 token：带数字的型号名（v4.1 / 1214 / gpt-6.3）或较长的专有词
            rare = {t for t in meaningful if any(ch.isdigit() for ch in t) or len(t) >= 7}
            jac = jaccard(a.title_tokens, b.title_tokens)
            dist = hamming_hex(a.simhash, b.simhash)
            # 仅共享泛词（如公司名）时，需要文本本身足够近；共享型号名则直接进候选
            if not rare and dist > 12 and jac < 0.3:
                continue
            score = jac * 2 + len(meaningful) * 0.3 + len(rare) * 1.5 - dist / 64.0
            scored.append((score, i, j))
    scored.sort(reverse=True)
    return [(i, j) for _, i, j in scored[:max_pairs]]


def apply_merges(clusters: list[Cluster], merge_pairs: list[tuple[int, int]], sources: dict[str, SourceConfig]) -> list[Cluster]:
    """按 union-find 合并需要合并的 cluster 下标，返回重建后的 clusters。"""
    n = len(clusters)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i, j in merge_pairs:
        if 0 <= i < n and 0 <= j < n:
            union(i, j)

    groups: dict[int, list[RawItem]] = {}
    order: list[int] = []
    for idx, c in enumerate(clusters):
        root = find(idx)
        if root not in groups:
            groups[root] = []
            order.append(root)
        groups[root].extend(c.members)
    return [_build_cluster(groups[root], sources) for root in order]


def cluster_to_event(cluster: Cluster, sources: dict[str, SourceConfig]) -> Event:
    src = sources.get(cluster.primary.source_id)
    return Event(
        primary=cluster.primary,
        related=cluster.related,
        source_name=src.name if src else cluster.primary.source_id,
        tier=src.tier if src else 2,
        simhash=cluster.simhash,
    )
