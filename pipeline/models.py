from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SourceState(BaseModel):
    """单个信源的增量游标 / 条件请求状态（M0 仅内存态，M2 落 D1 source_state）。"""

    source_id: str
    etag: str | None = None
    last_modified: str | None = None
    last_external_id: str | None = None
    last_published_at: datetime | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class RawItem(BaseModel):
    """采集层产出的统一条目（清洗前）。"""

    raw_id: str = ""
    source_id: str
    source_type: str
    external_id: str
    url: str
    canonical_url: str = ""
    title: str
    author: str | None = None
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=utcnow)
    language: str | None = None
    content_text: str = ""
    images: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    tags_hint: list[str] = Field(default_factory=list)
    is_backfill: bool = False
    time_estimated: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class FetchResult(BaseModel):
    items: list[RawItem] = Field(default_factory=list)
    state: SourceState
    errors: list[str] = Field(default_factory=list)


class RelatedLink(BaseModel):
    source_id: str
    source_name: str
    source_url: str
    title: str = ""
    published_at: datetime | None = None


class SummaryResult(BaseModel):
    is_ai_related: bool = True
    title_zh: str
    summary_zh: str = ""          # 卡片摘要（多句、100-160 字符目标）
    detail_zh: str = ""           # 话题正文（详情页，160-220 字符目标，硬上限 240）
    tag: str = ""
    importance: int = 3
    entities: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list)  # 详情页正文高亮关键词
    confidence: float = 0.0
    status: str = "ok"  # ok | fallback
    flags: list[str] = Field(default_factory=list)


class Event(BaseModel):
    """去重聚合后的一个事件（主来源 + 关联来源）。"""

    primary: RawItem
    related: list[RelatedLink] = Field(default_factory=list)
    source_name: str = ""
    tier: int = 2
    score: float = 0.0
    simhash: str | None = None
    ai_related: bool = True
    drop_reason: str | None = None
    summary: SummaryResult | None = None
